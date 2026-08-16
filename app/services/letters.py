"""Render an authorized appeal letter as a PDF on practice letterhead.

A billing office cannot fax a .txt file. This produces a filing-ready document:
practice letterhead block, the letter body with its formatting preserved, and a
footer carrying the appeal reference and page numbers so a payer can match pages
that arrive out of order on a fax.

reportlab is pure Python with no system dependencies, which keeps the container
slim and keeps the PHI in-process -- no external rendering service.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone

from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    PageTemplate,
    Paragraph,
    Preformatted,
    Spacer,
)

from app.models import Appeal, Clinic


def _styles():
    sheet = getSampleStyleSheet()
    return {
        "practice": ParagraphStyle(
            "practice",
            parent=sheet["Normal"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=16,
            alignment=TA_LEFT,
        ),
        "practice_detail": ParagraphStyle(
            "practice_detail",
            parent=sheet["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=12,
            textColor="#444444",
        ),
        # The letter body is preformatted: the drafting agent produces a
        # business letter whose line breaks and RE: block alignment are
        # meaningful, so reflowing it as paragraphs would damage it.
        "body": ParagraphStyle(
            "body",
            parent=sheet["Normal"],
            fontName="Times-Roman",
            fontSize=10.5,
            leading=14.5,
        ),
    }


def render_pdf(appeal: Appeal, clinic: Clinic, *, letter_text: str | None = None) -> bytes:
    """Return the appeal letter as PDF bytes.

    Defaults to the *authorized* text. Callers that want to print an unreviewed
    draft must pass it explicitly, and the caller is responsible for stamping it
    as a draft -- see `app/routers/appeals.py`.
    """
    body = letter_text if letter_text is not None else (appeal.authorized_letter or "")
    styles = _styles()
    buffer = io.BytesIO()

    reference = f"MIA-{appeal.id[:8].upper()}"
    footer_note = (
        f"Appeal reference {reference}"
        + (f"  |  Claim {appeal.extraction.get('claim_number')}" if appeal.extraction and appeal.extraction.get("claim_number") else "")
    )

    def draw_footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor("#666666")
        canvas.drawString(0.9 * inch, 0.6 * inch, footer_note)
        canvas.drawRightString(
            LETTER[0] - 0.9 * inch, 0.6 * inch, f"Page {canvas.getPageNumber()}"
        )
        canvas.restoreState()

    doc = BaseDocTemplate(
        buffer,
        pagesize=LETTER,
        leftMargin=0.9 * inch,
        rightMargin=0.9 * inch,
        topMargin=0.85 * inch,
        bottomMargin=0.95 * inch,
        title=f"Appeal {reference}",
        author=clinic.name,
        # Keep PHI out of document metadata: it survives in ways users forget.
        subject="Insurance appeal",
    )
    frame = Frame(
        doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="body"
    )
    doc.addPageTemplates([PageTemplate(id="letter", frames=[frame], onPage=draw_footer)])

    story = []

    # --- letterhead ---
    story.append(Paragraph(_escape(clinic.name), styles["practice"]))
    detail_bits = [clinic.address, clinic.phone and f"Phone: {clinic.phone}",
                   clinic.fax and f"Fax: {clinic.fax}", clinic.npi and f"NPI: {clinic.npi}"]
    detail = "<br/>".join(_escape(b) for b in detail_bits if b)
    if detail:
        story.append(Paragraph(detail, styles["practice_detail"]))
    story.append(Spacer(1, 0.28 * inch))

    # --- body ---
    story.append(Preformatted(body, styles["body"], maxLineLength=95))

    doc.build(story)
    return buffer.getvalue()


def render_draft_pdf(appeal: Appeal, clinic: Clinic, letter_text: str) -> bytes:
    """A draft PDF, watermarked so it cannot be mistaken for a filed letter."""
    banner = (
        "*" * 78
        + "\nDRAFT — NOT AUTHORIZED FOR SUBMISSION\n"
        + "This letter has not been reviewed or authorized by a licensed clinician.\n"
        + f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}\n"
        + "*" * 78
        + "\n\n"
    )
    return render_pdf(appeal, clinic, letter_text=banner + letter_text)


def _escape(value: str | None) -> str:
    if not value:
        return ""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", "<br/>")
    )
