"""Local embedding function for the policy corpus.

Deliberately local (hashed character/word n-grams, TF-weighted, L2-normalised)
rather than a hosted embedding API. Two reasons:

  1. The retrieval query is built from denial attributes. Keeping embedding
     in-process means no additional vendor ever needs to be in the PHI path,
     and no additional BAA is required.
  2. The corpus is small (hundreds to low thousands of policy chunks per
     tenant). Exact cosine over that fits comfortably in memory and in the
     request budget; a dedicated vector database is not yet earning its keep.

If recall becomes the bottleneck, swap this module for a hosted embedding model
under BAA and add pgvector -- `app/rag/store.py` is the only caller.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter

DIMENSIONS = 512

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Domain-neutral English stopwords; dropping these sharpens matching noticeably
# on short policy chunks.
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "its", "of", "on", "or", "that", "the", "this", "to", "was",
    "were", "will", "with", "shall", "may", "must", "any", "all", "such",
}


def tokenize(text: str) -> list[str]:
    tokens = [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS and len(t) > 1]
    # Bigrams keep multi-word terms of art ("medical necessity", "timely filing")
    # from dissolving into their individual words.
    bigrams = [f"{a}_{b}" for a, b in zip(tokens, tokens[1:])]
    return tokens + bigrams


def _bucket(token: str) -> int:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") % DIMENSIONS


def embed(text: str) -> list[float]:
    """Sub-linear TF weighting into a fixed-width, L2-normalised vector."""
    vector = [0.0] * DIMENSIONS
    counts = Counter(tokenize(text))
    if not counts:
        return vector
    for token, count in counts.items():
        vector[_bucket(token)] += 1.0 + math.log(count)
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0:
        return vector
    return [v / norm for v in vector]


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    # Both operands are already L2-normalised, so the dot product is the cosine.
    return sum(x * y for x, y in zip(a, b))
