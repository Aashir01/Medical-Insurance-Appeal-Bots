"""Document text extraction (the front of Agent 1).

Order of preference:
  1. Plain text / uploaded transcript -- no processing needed.
  2. Digital PDF -- pypdf, local, no third party sees the PHI.
  3. Scanned PDF or image -- needs a real OCR engine. If Tesseract is installed
     locally we use it; otherwise we surface a clear, actionable error and the
     appeal is parked in `needs_review` rather than silently producing an empty
     extraction.

A hosted OCR service (LlamaParse, Azure Document Intelligence) is the usual
production choice for fax-quality scans -- but only under a BAA. See
docs/HIPAA.md before enabling one.
"""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

logger = logging.getLogger(__name__)

TEXT_TYPES = {"text/plain", "text/markdown", "application/json"}
PDF_TYPES = {"application/pdf"}
IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/tiff", "image/webp"}
SUPPORTED_TYPES = TEXT_TYPES | PDF_TYPES | IMAGE_TYPES

# Below this, a "successful" PDF parse is really a scanned page with no text layer.
_MIN_USEFUL_CHARS = 120


class ExtractionError(RuntimeError):
    pass


@dataclass
class ExtractedDocument:
    text: str
    method: str
    warning: str | None = None


def extract_text(data: bytes, content_type: str, filename: str = "") -> ExtractedDocument:
    content_type = (content_type or "").split(";")[0].strip().lower()

    if content_type in TEXT_TYPES:
        return ExtractedDocument(text=data.decode("utf-8", errors="replace"), method="plaintext")

    if content_type in PDF_TYPES:
        return _from_pdf(data)

    if content_type in IMAGE_TYPES:
        return _from_image(data, content_type)

    raise ExtractionError(
        f"Unsupported content type '{content_type}'. Supported: "
        f"{', '.join(sorted(SUPPORTED_TYPES))}."
    )


def _from_pdf(data: bytes) -> ExtractedDocument:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:  # noqa: BLE001 - pypdf raises a wide variety
        raise ExtractionError(f"Could not read PDF: {exc}") from exc

    text = "\n\n".join(p.strip() for p in pages if p.strip()).strip()

    if len(text) >= _MIN_USEFUL_CHARS:
        return ExtractedDocument(text=text, method="pypdf")

    # No usable text layer -- this is a scan. Try OCR on the rendered pages.
    ocr = _try_tesseract_pdf(data)
    if ocr is not None:
        return ocr

    raise ExtractionError(
        "This PDF has no extractable text layer, which means it is a scan or a fax. "
        "Install an OCR engine (tesseract-ocr + poppler-utils) or configure a "
        "BAA-covered document-intelligence provider, then re-upload."
    )


def _from_image(data: bytes, content_type: str) -> ExtractedDocument:
    if not shutil.which("tesseract"):
        raise ExtractionError(
            "Image uploads require OCR. Install tesseract-ocr in the runtime image, "
            "or upload a text-layer PDF instead."
        )
    suffix = "." + (content_type.split("/")[-1] or "png")
    text = _run_tesseract(data, suffix)
    if len(text) < _MIN_USEFUL_CHARS:
        return ExtractedDocument(
            text=text,
            method="tesseract",
            warning="OCR produced very little text; the scan may be too low-quality to appeal from.",
        )
    return ExtractedDocument(text=text, method="tesseract")


def _try_tesseract_pdf(data: bytes) -> ExtractedDocument | None:
    if not (shutil.which("tesseract") and shutil.which("pdftoppm")):
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = f"{tmp}/in.pdf"
            with open(pdf_path, "wb") as fh:
                fh.write(data)
            # Cap at 10 pages: denial letters are short, and this bounds the work.
            subprocess.run(
                ["pdftoppm", "-r", "300", "-png", "-l", "10", pdf_path, f"{tmp}/page"],
                check=True,
                capture_output=True,
                timeout=180,
            )
            import glob

            chunks = []
            for page in sorted(glob.glob(f"{tmp}/page*.png")):
                with open(page, "rb") as fh:
                    chunks.append(_run_tesseract(fh.read(), ".png"))
            text = "\n\n".join(c for c in chunks if c.strip()).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("OCR of scanned PDF failed: %s", exc)
        return None

    if len(text) < _MIN_USEFUL_CHARS:
        return None
    return ExtractedDocument(
        text=text,
        method="tesseract-pdf",
        warning="Text recovered by OCR from a scanned document; verify all codes and identifiers.",
    )


def _run_tesseract(image_bytes: bytes, suffix: str) -> str:
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(image_bytes)
        tmp.flush()
        try:
            result = subprocess.run(
                ["tesseract", tmp.name, "stdout"],
                check=True,
                capture_output=True,
                timeout=120,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise ExtractionError(f"OCR failed: {exc}") from exc
    return result.stdout.decode("utf-8", errors="replace").strip()
