"""Service facade for authorized-only BM25 + semantic RRF hybrid manual retrieval."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from aviation_rag_guard.bulletin_epoch_index.contracts import EpochSnapshot
from aviation_rag_guard.license_acl_precheck.contracts import AuthorizedCorpusMask
from aviation_rag_guard.manual_hybrid_fetch.contracts import (
    HybridRetrievalResult,
    RetrievalCacheStats,
)
from aviation_rag_guard.manual_hybrid_fetch.hybrid_ranker import (
    ManualHybridRanker,
    safe_minmax_normalize,
    sanitize_finite_score,
    stable_softmax,
)
from aviation_rag_guard.troubleshoot_rewriter.contracts import (
    ManualChunkSpan,
    RewrittenTroubleshootQuery,
)


class ManualHybridFetchService:
    """Executes pre-filtered hybrid manual retrieval with automatic epoch cache invalidation."""

    def __init__(self, retrieval_policy: Mapping[str, Any] | None = None) -> None:
        self._ranker = ManualHybridRanker(retrieval_policy=retrieval_policy)

    def fetch_authorized_chunks(
        self,
        query: RewrittenTroubleshootQuery,
        auth_mask: AuthorizedCorpusMask,
        snapshot: EpochSnapshot,
        chunks_by_doc: Mapping[str, Sequence[ManualChunkSpan]],
        top_k: int | None = None,
        dense_score_overrides: Mapping[str, Any] | None = None,
    ) -> HybridRetrievalResult:
        return self._ranker.retrieve(
            query=query,
            auth_mask=auth_mask,
            snapshot=snapshot,
            chunks_by_doc=chunks_by_doc,
            top_k=top_k,
            dense_score_overrides=dense_score_overrides,
        )

    def get_cache_stats(self) -> RetrievalCacheStats:
        return self._ranker.cache_stats()

    def normalize_scores(self, values: Sequence[float]) -> list[float]:
        return safe_minmax_normalize(values)

    def compute_probabilities(self, scores: Sequence[float]) -> list[float]:
        return stable_softmax(scores)

    def sanitize_score(self, value: Any, fallback: float = 0.0) -> tuple[float, bool]:
        return sanitize_finite_score(value, fallback=fallback)
