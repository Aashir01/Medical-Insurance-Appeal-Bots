"""The appeal pipeline as a LangGraph state machine.

    extract ──▶ review ──┬──▶ retrieve ──▶ draft ──▶ END
                         │
                         └──▶ END  (blocking gaps: park for human triage)

Node names deliberately differ from state keys ("review" vs the ``audit`` key) --
LangGraph rejects a node whose name shadows a state key.

Halting early on a blocking gap is deliberate. A confident-looking letter built
on a missing claim number or an expired filing window wastes a reviewer's time
and can burn the one appeal the practice gets. Better to hand back a short list
of what to fix.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy.orm import Session

from app.agents import prompts
from app.agents.llm import LLMError, LLMProvider, sanitize
from app.agents.schemas import AppealAudit, DenialExtraction
from app.config import get_settings
from app.rag import store as rag_store
from app.services import playbook as playbook_service

logger = logging.getLogger(__name__)


def _merge_usage(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Reducer: accumulate per-node token usage across the run."""
    merged = dict(left)
    for stage, usage in right.items():
        merged[stage] = usage
    return merged


class AppealState(TypedDict, total=False):
    # --- inputs ---
    document_text: str
    clinic_block: str
    clinical_summary: str | None
    clinic_id: str

    # --- agent outputs ---
    extraction: dict[str, Any]
    audit: dict[str, Any]
    citations: list[dict[str, Any]]
    retrieved_context: str
    draft_letter: str
    draft_model: str

    # --- control ---
    usage: Annotated[dict[str, Any], _merge_usage]
    halted_reason: str | None
    error: str | None


class PipelineDependencies:
    """Everything the nodes need that is not part of the state."""

    def __init__(self, provider: LLMProvider, db: Session) -> None:
        self.provider = provider
        self.db = db


# --------------------------------------------------------------------------
# Nodes
# --------------------------------------------------------------------------
def _node_extract(state: AppealState, deps: PipelineDependencies) -> dict[str, Any]:
    """Agent 1 -- OCR'd text in, structured claim data out."""
    text = sanitize(state["document_text"])
    if not text:
        return {"error": "The document contained no readable text."}

    settings = get_settings()
    try:
        result = deps.provider.structured(
            system=prompts.EXTRACTION_SYSTEM,
            prompt=prompts.extraction_prompt(text),
            schema=DenialExtraction,
            # Structured extraction is not a deep-reasoning task; routing it to a
            # cheaper model is the single largest cost lever in the pipeline.
            model=settings.extract_model,
            effort=settings.anthropic_effort_extract,
        )
    except LLMError as exc:
        return {"error": f"Extraction failed: {exc}"}

    extraction: DenialExtraction = result.value
    if not extraction.is_denial_letter:
        return {
            "extraction": extraction.model_dump(),
            "usage": {"extract": result.usage},
            "halted_reason": (
                "This document does not appear to be an insurance denial. "
                "Upload the adverse determination letter or the remittance advice "
                "showing the denial."
            ),
        }

    return {"extraction": extraction.model_dump(), "usage": {"extract": result.usage}}


def _node_audit(state: AppealState, deps: PipelineDependencies) -> dict[str, Any]:
    """Agent 2 -- is this appeal actually filable as extracted?"""
    extraction = state.get("extraction") or {}
    excerpt = sanitize(state["document_text"], limit=8000)

    settings = get_settings()
    try:
        result = deps.provider.structured(
            system=prompts.AUDIT_SYSTEM,
            prompt=prompts.audit_prompt(json.dumps(extraction, indent=2, default=str), excerpt),
            schema=AppealAudit,
            model=settings.extract_model,
            effort=settings.anthropic_effort_extract,
        )
    except LLMError as exc:
        return {"error": f"Appeal review failed: {exc}"}

    audit: AppealAudit = result.value
    update: dict[str, Any] = {"audit": audit.model_dump(), "usage": {"audit": result.usage}}

    if not audit.ready_to_draft:
        blocking = [m.field for m in audit.missing_items if m.severity == "blocking"]
        update["halted_reason"] = (
            "Missing information required before an appeal can be drafted: "
            + (", ".join(blocking) if blocking else "see the review findings below.")
        )
    return update


def _node_retrieve(state: AppealState, deps: PipelineDependencies) -> dict[str, Any]:
    """Agent 2b -- pull the policy and statutory authority for this denial."""
    extraction = state.get("extraction") or {}
    query = rag_store.build_query(extraction)
    try:
        chunks = rag_store.search(deps.db, query, clinic_id=state.get("clinic_id"), limit=5)
    except Exception:  # noqa: BLE001 - retrieval must never break the run
        # A letter with no citations is still worth reviewing; a failed appeal
        # run is not. Degrade instead of halting.
        logger.exception("Policy retrieval failed; drafting without citations")
        return {
            "citations": [],
            "retrieved_context": "Policy retrieval was unavailable for this appeal.",
        }

    return {
        "citations": [c.to_dict() for c in chunks],
        "retrieved_context": rag_store.format_context(chunks),
    }


def _node_draft(state: AppealState, deps: PipelineDependencies) -> dict[str, Any]:
    """Agent 3 -- write the letter for a clinician to review and sign."""
    extraction = state.get("extraction") or {}
    settings = get_settings()

    # What has actually worked against this payer for this denial type. Empty
    # until the practice has recorded a few outcomes -- the loop has to close
    # before it can teach anything.
    try:
        entry = playbook_service.lookup(
            deps.db,
            state.get("clinic_id", ""),
            extraction.get("payer_name"),
            extraction.get("denial_category"),
        )
        playbook_text = playbook_service.format_for_prompt(entry)
    except Exception:  # noqa: BLE001 - history is an enhancement, never a blocker
        logger.exception("Playbook lookup failed; drafting without outcome history")
        playbook_text = playbook_service.format_for_prompt(None)

    try:
        result = deps.provider.text(
            system=prompts.DRAFT_SYSTEM,
            prompt=prompts.draft_prompt(
                extraction_json=json.dumps(extraction, indent=2, default=str),
                audit_json=json.dumps(state.get("audit") or {}, indent=2, default=str),
                retrieved_context=state.get("retrieved_context", ""),
                clinic_block=state.get("clinic_block", ""),
                clinical_summary=state.get("clinical_summary"),
                playbook=playbook_text,
            ),
            model=settings.draft_model,
        )
    except LLMError as exc:
        return {"error": f"Drafting failed: {exc}"}

    return {
        "draft_letter": result.value,
        "draft_model": result.model,
        "usage": {"draft": result.usage},
    }


# --------------------------------------------------------------------------
# Edges
# --------------------------------------------------------------------------
def _after_extract(state: AppealState) -> str:
    if state.get("error") or state.get("halted_reason"):
        return END
    return "review"


def _after_audit(state: AppealState) -> str:
    if state.get("error") or state.get("halted_reason"):
        return END
    return "retrieve"


def build_graph(deps: PipelineDependencies):
    """Compile the pipeline. Nodes are bound to `deps` via closures."""
    graph = StateGraph(AppealState)

    graph.add_node("extract", lambda s: _node_extract(s, deps))
    graph.add_node("review", lambda s: _node_audit(s, deps))
    graph.add_node("retrieve", lambda s: _node_retrieve(s, deps))
    graph.add_node("draft", lambda s: _node_draft(s, deps))

    graph.add_edge(START, "extract")
    graph.add_conditional_edges("extract", _after_extract, {"review": "review", END: END})
    graph.add_conditional_edges("review", _after_audit, {"retrieve": "retrieve", END: END})
    graph.add_edge("retrieve", "draft")
    graph.add_edge("draft", END)

    return graph.compile()


def run_pipeline(
    *,
    provider: LLMProvider,
    db: Session,
    document_text: str,
    clinic_block: str,
    clinic_id: str,
    clinical_summary: str | None = None,
) -> AppealState:
    app = build_graph(PipelineDependencies(provider, db))
    initial: AppealState = {
        "document_text": document_text,
        "clinic_block": clinic_block,
        "clinic_id": clinic_id,
        "clinical_summary": clinical_summary,
        "usage": {},
    }
    return app.invoke(initial)
