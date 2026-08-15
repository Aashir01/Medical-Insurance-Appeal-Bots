"""Embedding, retrieval, and the seeded policy corpus."""

from __future__ import annotations

import math

from app.rag.embedding import cosine, embed
from app.rag.store import build_query, format_context


def test_embeddings_are_normalised():
    vector = embed("medical necessity denial appeal under the plan's coverage criteria")
    assert len(vector) == 512
    assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-6)


def test_empty_text_embeds_to_zero_without_crashing():
    assert cosine(embed(""), embed("anything")) == 0.0


def test_related_text_scores_above_unrelated_text():
    query = embed("timely filing limit claim submitted after the deadline")
    related = embed("A claim must be filed within the filing limit or payment is denied.")
    unrelated = embed("The patient's blood pressure was well controlled at the visit.")
    assert cosine(query, related) > cosine(query, unrelated)


def test_build_query_excludes_patient_identifiers():
    """The retrieval query must not carry PHI into the search path."""
    query = build_query(
        {
            "denial_category": "medical_necessity",
            "payer_name": "UnitedHealthcare",
            "patient_name": "Marcus Ellery",
            "member_id": "UHC884120397",
            "denial_codes": ["50"],
            "denial_reason_verbatim": "not medically necessary",
        }
    )
    assert "medical necessity" in query
    assert "UnitedHealthcare" in query
    assert "Marcus Ellery" not in query
    assert "UHC884120397" not in query


def test_format_context_handles_no_results():
    assert "No policy" in format_context([])


def test_seed_corpus_loads_and_is_searchable(admin_client):
    documents = admin_client.get("/api/knowledge/documents").json()
    assert len(documents) >= 10
    assert all(d["is_shared"] for d in documents)
    assert any("2560.503-1" in d["citation"] for d in documents)


def test_search_surfaces_relevant_authority(admin_client):
    results = admin_client.get(
        "/api/knowledge/search", params={"q": "medical necessity denial appeal rights"}
    ).json()
    assert results
    assert results[0]["score"] > 0
    assert results == sorted(results, key=lambda r: r["score"], reverse=True)


def test_clinic_policies_rank_alongside_the_shared_corpus(admin_client):
    admin_client.post(
        "/api/knowledge/documents",
        json={
            "title": "UHC spinal injection coverage policy",
            "citation": "UHC-CS-2026-014",
            "payer": "UnitedHealthcare",
            "body": (
                "Transforaminal epidural steroid injection is considered medically necessary "
                "when the member has radicular pain with corroborating imaging and has failed "
                "at least six weeks of conservative therapy including physical therapy."
            ),
        },
    )
    results = admin_client.get(
        "/api/knowledge/search",
        params={"q": "transforaminal epidural steroid injection conservative therapy"},
    ).json()
    assert any(r["citation"] == "UHC-CS-2026-014" for r in results)


def test_drafted_letter_cites_only_retrieved_authority(admin_client):
    """Citations attached to the appeal must come from the corpus, not memory."""
    from tests.conftest import upload_denial

    appeal = upload_denial(admin_client)
    corpus = {d["citation"] for d in admin_client.get("/api/knowledge/documents").json()}
    for citation in appeal["citations"]:
        assert citation["citation"] in corpus


def test_empty_search_query_is_rejected(admin_client):
    assert admin_client.get("/api/knowledge/search", params={"q": "  "}).status_code == 400
