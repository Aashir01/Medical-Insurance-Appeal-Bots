"""Retrieval over the policy / statute corpus (Agent 2's knowledge source)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PolicyDocument
from app.rag.embedding import cosine, embed


@dataclass
class RetrievedChunk:
    id: str
    title: str
    citation: str
    body: str
    score: float
    jurisdiction: str | None = None
    payer: str | None = None
    source_url: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "citation": self.citation,
            "score": round(self.score, 4),
            "jurisdiction": self.jurisdiction,
            "payer": self.payer,
            "source_url": self.source_url,
        }


def add_document(
    db: Session,
    *,
    title: str,
    citation: str,
    body: str,
    clinic_id: str | None = None,
    jurisdiction: str | None = None,
    payer: str | None = None,
    source_url: str | None = None,
) -> PolicyDocument:
    doc = PolicyDocument(
        clinic_id=clinic_id,
        title=title,
        citation=citation,
        body=body,
        jurisdiction=jurisdiction,
        payer=payer,
        source_url=source_url,
        embedding=embed(f"{title}\n{citation}\n{body}"),
    )
    db.add(doc)
    return doc


def build_query(extraction: dict) -> str:
    """Turn an extraction into a retrieval query.

    Only non-identifying clinical/administrative attributes are used -- payer,
    denial category, codes. Patient identifiers are deliberately excluded: they
    would not improve retrieval and would spread PHI into the query path.
    """
    parts: list[str] = []
    if extraction.get("denial_category"):
        parts.append(str(extraction["denial_category"]).replace("_", " "))
    if extraction.get("payer_name"):
        parts.append(str(extraction["payer_name"]))
    if extraction.get("plan_type"):
        parts.append(str(extraction["plan_type"]).replace("_", " "))
    if extraction.get("denial_reason_verbatim"):
        parts.append(str(extraction["denial_reason_verbatim"])[:400])
    for code in (extraction.get("denial_codes") or [])[:5]:
        parts.append(str(code))
    parts.append("appeal rights external review adverse benefit determination")
    return " ".join(parts)


def search(
    db: Session,
    query: str,
    *,
    clinic_id: str | None = None,
    limit: int = 5,
    min_score: float = 0.02,
) -> list[RetrievedChunk]:
    """Cosine search over the shared corpus plus this tenant's private corpus.

    A clinic can only ever retrieve its own uploaded policies plus the shared
    (clinic_id IS NULL) library -- never another tenant's.
    """
    stmt = select(PolicyDocument).where(
        (PolicyDocument.clinic_id.is_(None))
        | (PolicyDocument.clinic_id == clinic_id)
    )
    candidates = db.execute(stmt).scalars().all()
    query_vector = embed(query)

    scored: list[RetrievedChunk] = []
    for doc in candidates:
        score = cosine(query_vector, doc.embedding or [])
        if score < min_score:
            continue
        scored.append(
            RetrievedChunk(
                id=doc.id,
                title=doc.title,
                citation=doc.citation,
                body=doc.body,
                score=score,
                jurisdiction=doc.jurisdiction,
                payer=doc.payer,
                source_url=doc.source_url,
            )
        )

    scored.sort(key=lambda c: c.score, reverse=True)
    return scored[:limit]


def format_context(chunks: list[RetrievedChunk], *, max_chars: int = 12_000) -> str:
    """Render retrieved chunks for the draft prompt.

    The citation string is placed on its own bracketed line so the drafting
    prompt's "quote citations verbatim" rule has an unambiguous target.
    """
    if not chunks:
        return "No policy or statutory excerpts were retrieved for this denial."

    sections: list[str] = []
    budget = max_chars
    for chunk in chunks:
        body = chunk.body.strip()
        if len(body) > budget:
            body = body[: max(0, budget)] + "..."
        section = f"[{chunk.citation}] {chunk.title}\n{body}"
        sections.append(section)
        budget -= len(section)
        if budget <= 0:
            break
    return "\n\n---\n\n".join(sections)
