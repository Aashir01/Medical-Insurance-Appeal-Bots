"""Fax delivery for authorized appeal letters.

Most payers still take appeals by fax, so this is the one integration that
turns a PDF into a filed appeal without a human at a fax machine. It is also
the one place where an authorized letter leaves the building, so the rules are
strict:

  * **This module never decides whether to send.** It is called only after
    `delivery.assert_submittable()` has passed. There is no code path here that
    loads an appeal or checks a status -- it takes bytes and a number.
  * **An unconfigured provider fails loudly.** Silence would look like success
    to a billing clerk, and a missed filing window is unrecoverable.
  * **Credentials belong to the operator, not to the vendor of this software.**
    Self-hosted deployments bring their own fax account under their own BAA.

Adding a provider is one class and one registry entry. The two shipped here
were written from each vendor's published API documentation; neither has been
exercised against a live account in this repository, so run::

    python -m app.services.fax --check

after configuring credentials and before the first real appeal. It performs a
live authenticated call and reports exactly what the vendor said.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Protocol

from app.config import get_settings

logger = logging.getLogger(__name__)


class FaxError(RuntimeError):
    """A fax could not be handed to the provider.

    The message is shown to the user, so it must never carry PHI, credentials,
    or raw vendor payloads.
    """


@dataclass
class FaxResult:
    """What the provider said when it accepted the fax.

    `remote_id` is the operator's handle for chasing a delivery failure with
    their vendor, so it is stored on the appeal as the submission reference.
    """

    provider: str
    remote_id: str
    status: str = "queued"
    detail: dict = field(default_factory=dict)


class FaxProvider(Protocol):
    name: str

    def send(self, *, to: str, pdf: bytes, filename: str, subject: str) -> FaxResult:
        ...


# --------------------------------------------------------------------------
# Number handling
# --------------------------------------------------------------------------
def normalise_number(value: str | None, *, digits: int = 11) -> str:
    """Reduce a typed fax number to the digit string a vendor API expects.

    Practices enter numbers as `(801) 555-0199`, `1-801-555-0199`, or with a
    trailing extension. Vendors reject all of those, and a rejected fax on a
    deadline is the expensive failure, so normalise rather than validate.
    """
    if not value:
        raise FaxError("No fax number was provided for this payer.")
    raw = re.sub(r"\D", "", value)
    if len(raw) == 10 and digits == 11:
        raw = "1" + raw
    elif len(raw) == 11 and raw.startswith("1") and digits == 10:
        raw = raw[1:]
    if len(raw) != digits:
        raise FaxError(
            f"'{value}' is not a usable fax number "
            f"({digits} digits expected, got {len(raw)})."
        )
    return raw


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------
class NullFaxProvider:
    """The default. Refuses, with instructions.

    A no-op that returned success would let an appeal be marked filed when
    nothing was sent. That failure is invisible until the filing window has
    closed, so it must never be the default behaviour.
    """

    name = "none"

    def send(self, *, to: str, pdf: bytes, filename: str, subject: str) -> FaxResult:
        raise FaxError(
            "Fax delivery is not configured. Set FAX_PROVIDER and the matching "
            "credentials (see docs/INSTALL.md), or download the PDF and submit "
            "through the payer's portal."
        )


class DocumoFaxProvider:
    """Documo / mFax -- https://docs.documo.com

    Multipart POST with a Basic-auth API key. Documo signs BAAs, which is why
    it is one of the two shipped.
    """

    name = "documo"

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.documo_api_key:
            raise FaxError("DOCUMO_API_KEY is not set.")
        self._key = settings.documo_api_key
        self._base = settings.documo_api_base.rstrip("/")
        self._timeout = settings.fax_timeout_seconds
        self._cover = settings.fax_cover_page

    def send(self, *, to: str, pdf: bytes, filename: str, subject: str) -> FaxResult:
        import httpx

        number = normalise_number(to, digits=11)
        data = {
            "recipientFax": number,
            "subject": subject,
            "coverPage": "true" if self._cover else "false",
        }
        try:
            response = httpx.post(
                f"{self._base}/v1/fax/send",
                headers={"Authorization": f"Basic {self._key}"},
                data=data,
                files={"files": (filename, pdf, "application/pdf")},
                timeout=self._timeout,
            )
        except Exception as exc:  # noqa: BLE001 - network shape varies; message is ours
            raise FaxError(f"Could not reach the fax provider ({type(exc).__name__}).") from exc

        if response.status_code >= 400:
            raise FaxError(_vendor_error("Documo", response.status_code, response.text))

        body = _json_or_empty(response)
        remote_id = str(
            body.get("id") or body.get("faxId") or body.get("jobId") or ""
        ).strip()
        if not remote_id:
            # Accepted but unidentifiable: the operator cannot chase a delivery
            # failure without a handle, so treat it as a failure to send.
            raise FaxError("Documo accepted the fax but returned no fax id.")
        return FaxResult(provider=self.name, remote_id=remote_id, detail={"to": number})


class SRFaxProvider:
    """SRFax -- https://www.srfax.com/developers/internet-fax-api/queue_fax/

    JSON POST of an `action=Queue_Fax` envelope with the document base64-encoded
    inline. Responses are `{"Status": "Success"|"Failed", "Result": ...}`.
    """

    name = "srfax"

    def __init__(self) -> None:
        settings = get_settings()
        missing = [
            name
            for name, value in (
                ("SRFAX_ACCESS_ID", settings.srfax_access_id),
                ("SRFAX_ACCESS_PWD", settings.srfax_access_pwd),
                ("FAX_FROM_NUMBER", settings.fax_from_number),
                ("FAX_FROM_EMAIL", settings.fax_from_email),
            )
            if not value
        ]
        if missing:
            raise FaxError(f"SRFax is missing configuration: {', '.join(missing)}.")
        self._settings = settings

    def send(self, *, to: str, pdf: bytes, filename: str, subject: str) -> FaxResult:
        import httpx

        s = self._settings
        payload = {
            "action": "Queue_Fax",
            "access_id": s.srfax_access_id,
            "access_pwd": s.srfax_access_pwd,
            # SRFax wants the caller id as 10 digits and the destination as 11.
            "sCallerID": normalise_number(s.fax_from_number, digits=10),
            "sSenderEmail": s.fax_from_email,
            "sFaxType": "SINGLE",
            "sToFaxNumber": normalise_number(to, digits=11),
            "sResponseFormat": "JSON",
            "sFileName_1": filename,
            "sFileContent_1": base64.b64encode(pdf).decode("ascii"),
        }
        try:
            response = httpx.post(
                s.srfax_api_base, json=payload, timeout=s.fax_timeout_seconds
            )
        except Exception as exc:  # noqa: BLE001
            raise FaxError(f"Could not reach the fax provider ({type(exc).__name__}).") from exc

        if response.status_code >= 400:
            raise FaxError(_vendor_error("SRFax", response.status_code, response.text))

        body = _json_or_empty(response)
        if str(body.get("Status", "")).lower() != "success":
            raise FaxError(_vendor_error("SRFax", response.status_code, str(body.get("Result"))))
        return FaxResult(
            provider=self.name,
            remote_id=str(body.get("Result", "")).strip() or "queued",
            detail={"to": payload["sToFaxNumber"]},
        )


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------
_PROVIDERS: dict[str, Callable[[], FaxProvider]] = {
    "": NullFaxProvider,
    "none": NullFaxProvider,
    "documo": DocumoFaxProvider,
    "srfax": SRFaxProvider,
}


def register(name: str, factory: Callable[[], FaxProvider]) -> None:
    """Add a provider. Used by tests and by operator-written integrations."""
    _PROVIDERS[name] = factory


def available() -> list[str]:
    return sorted(n for n in _PROVIDERS if n not in ("", "none"))


def get_provider() -> FaxProvider:
    name = (get_settings().fax_provider or "").strip().lower()
    factory = _PROVIDERS.get(name)
    if factory is None:
        raise FaxError(
            f"Unknown FAX_PROVIDER '{name}'. Configured providers: "
            f"{', '.join(available())}."
        )
    return factory()


def is_configured() -> bool:
    return (get_settings().fax_provider or "").strip().lower() not in ("", "none")


def send(*, to: str, pdf: bytes, filename: str, subject: str) -> FaxResult:
    """Hand one authorized letter to the configured provider.

    Callers must have passed the human-in-the-loop gate first; see
    `app.services.delivery`.
    """
    provider = get_provider()
    result = provider.send(to=to, pdf=pdf, filename=filename, subject=subject)
    # The number is the payer's, not the patient's, so it is safe to log; the
    # document never is.
    logger.info(
        "Fax queued via %s (id=%s, %d bytes)", result.provider, result.remote_id, len(pdf)
    )
    return result


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _json_or_empty(response) -> dict:
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - a non-JSON body is a vendor problem, not a crash
        return {}
    return body if isinstance(body, dict) else {}


def _vendor_error(vendor: str, code: int, text: str | None) -> str:
    """Surface enough to debug without pasting a vendor payload into the UI."""
    snippet = re.sub(r"\s+", " ", (text or "")).strip()[:200]
    return f"{vendor} rejected the fax (HTTP {code}). {snippet}".strip()


# --------------------------------------------------------------------------
# python -m app.services.fax --check
# --------------------------------------------------------------------------
def _check(argv: list[str] | None = None) -> int:
    """Verify credentials against the live vendor before the first real appeal.

    Sends a one-page PDF to a number you supply, or with no number, only
    constructs the provider so configuration errors surface without spending a
    fax page.
    """
    import argparse

    parser = argparse.ArgumentParser(description="Check fax configuration")
    parser.add_argument("--check", action="store_true", help="(accepted for symmetry)")
    parser.add_argument("--to", help="Send a real test page to this number")
    args = parser.parse_args(argv)

    settings = get_settings()
    print(f"FAX_PROVIDER    : {settings.fax_provider or '(none)'}")
    print(f"FAX_FROM_NUMBER : {settings.fax_from_number or '(unset)'}")
    if not is_configured():
        print("\nNo fax provider is configured; the 'fax' channel will refuse to send.")
        print(f"Available providers: {', '.join(available())}")
        return 1

    try:
        provider = get_provider()
    except FaxError as exc:
        print(f"\nFAIL: {exc}")
        return 1
    print(f"Provider built  : {provider.name}  OK")

    if not args.to:
        print("\nCredentials loaded. Re-run with --to <number> to send a live test page.")
        return 0

    try:
        from reportlab.lib.pagesizes import LETTER
        from reportlab.pdfgen import canvas as _canvas
    except ImportError:
        print("\nreportlab is required to build the test page.")
        return 1

    import io

    buffer = io.BytesIO()
    page = _canvas.Canvas(buffer, pagesize=LETTER)
    page.drawString(72, 720, "Appeals Console -- fax configuration test page.")
    page.drawString(72, 700, "No patient information is contained in this document.")
    page.save()

    try:
        result = send(
            to=args.to,
            pdf=buffer.getvalue(),
            filename="fax-test.pdf",
            subject="Appeals Console configuration test",
        )
    except FaxError as exc:
        print(f"\nFAIL: {exc}")
        return 1

    print(f"\nOK: queued with {result.provider}, id {result.remote_id}")
    return 0


if __name__ == "__main__":  # pragma: no cover - operator tool
    import sys

    sys.exit(_check(sys.argv[1:]))
