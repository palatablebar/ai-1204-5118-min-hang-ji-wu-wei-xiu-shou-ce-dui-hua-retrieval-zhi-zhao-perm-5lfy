"""M4: Pre-filtered BM25 + semantic vector RRF hybrid manual retriever."""

from aviation_rag_guard.manual_hybrid_fetch.contracts import (
    HybridHit,
    HybridRetrievalResult,
    RetrievalCacheStats,
)
from aviation_rag_guard.manual_hybrid_fetch.service import ManualHybridFetchService

__all__ = [
    "HybridHit",
    "HybridRetrievalResult",
    "ManualHybridFetchService",
    "RetrievalCacheStats",
]
