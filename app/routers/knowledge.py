"""Policy corpus management: the practice's own payer bulletins and policies."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.db import get_db
from app.deps import Principal, current_user, require_admin
from app.models import PolicyDocument
from app.rag import store as rag_store
from app.schemas import PolicyDocumentIn, PolicyDocumentOut, SearchResultOut

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


def _out(doc: PolicyDocument) -> PolicyDocumentOut:
    return PolicyDocumentOut(
        id=doc.id,
        title=doc.title,
        citation=doc.citation,
        jurisdiction=doc.jurisdiction,
        payer=doc.payer,
        source_url=doc.source_url,
        is_shared=doc.clinic_id is None,
        created_at=doc.created_at,
    )


@router.get("/documents", response_model=list[PolicyDocumentOut])
def list_documents(
    principal: Principal = Depends(current_user), db: Session = Depends(get_db)
) -> list[PolicyDocumentOut]:
    """The shared federal library plus this clinic's private policies."""
    docs = db.execute(
        select(PolicyDocument)
        .where(
            (PolicyDocument.clinic_id.is_(None))
            | (PolicyDocument.clinic_id == principal.clinic_id)
        )
        .order_by(PolicyDocument.created_at.desc())
    ).scalars().all()
    return [_out(d) for d in docs]


@router.post(
    "/documents", response_model=PolicyDocumentOut, status_code=status.HTTP_201_CREATED
)
def add_document(
    payload: PolicyDocumentIn,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PolicyDocumentOut:
    """Add a policy to this clinic's private corpus.

    This is where the practice's own payer medical-policy bulletins and provider
    manuals go -- the material most commercial denials actually turn on.
    Documents added here are visible only to this clinic.
    """
    doc = rag_store.add_document(
        db,
        clinic_id=principal.clinic_id,
        title=payload.title,
        citation=payload.citation,
        body=payload.body,
        jurisdiction=payload.jurisdiction,
        payer=payload.payer,
        source_url=payload.source_url,
    )
    db.flush()
    audit.record(
        db, action="knowledge.add", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="policy_document", resource_id=doc.id,
        request=request, detail={"citation": payload.citation},
    )
    db.commit()
    return _out(doc)


@router.delete("/documents/{doc_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document(
    doc_id: str,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Response:
    doc = db.get(PolicyDocument, doc_id)
    # A clinic may delete only its own documents, never the shared library.
    if doc is None or doc.clinic_id != principal.clinic_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Policy document not found.")
    db.delete(doc)
    audit.record(
        db, action="knowledge.delete", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="policy_document", resource_id=doc_id,
        request=request,
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/search", response_model=list[SearchResultOut])
def search(
    q: str,
    limit: int = 5,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> list[SearchResultOut]:
    """Preview what the drafting agent would retrieve for a given query."""
    if not q.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Query must not be empty.")
    chunks = rag_store.search(
        db, q, clinic_id=principal.clinic_id, limit=min(limit, 20)
    )
    return [
        SearchResultOut(
            id=c.id,
            title=c.title,
            citation=c.citation,
            score=round(c.score, 4),
            excerpt=c.body[:500] + ("..." if len(c.body) > 500 else ""),
            jurisdiction=c.jurisdiction,
            payer=c.payer,
        )
        for c in chunks
    ]
