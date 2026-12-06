"""Public contracts for authorized-only BM25 + dense RRF hybrid retrieval."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aviation_rag_guard.troubleshoot_rewriter.contracts import ManualChunkSpan


@dataclass(frozen=True)
class HybridHit:
    """Single retrieved manual chunk with BM25, dense cosine, RRF, and normalized scores."""

    doc_id: str
    chunk_id: str
    ata_chapter: str
    bm25_raw: float
    bm25_norm: float
    dense_raw: float
    dense_norm: float
    bm25_rank: int
    dense_rank: int
    ata_boost: float
    rrf_score: float
    softmax_prob: float
    chunk: ManualChunkSpan

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "chunk_id": self.chunk_id,
            "ata_chapter": self.ata_chapter,
            "bm25_raw": round(self.bm25_raw, 6),
            "bm25_norm": round(self.bm25_norm, 6),
            "dense_raw": round(self.dense_raw, 6),
            "dense_norm": round(self.dense_norm, 6),
            "bm25_rank": self.bm25_rank,
            "dense_rank": self.dense_rank,
            "ata_boost": round(self.ata_boost, 6),
            "rrf_score": round(self.rrf_score, 6),
            "softmax_prob": round(self.softmax_prob, 6),
            "orig_start": self.chunk.orig_start,
            "orig_end": self.chunk.orig_end,
            "raw_excerpt": self.chunk.raw_excerpt,
        }


@dataclass(frozen=True)
class HybridRetrievalResult:
    """Bounded output of authorized-only hybrid manual retrieval."""

    mechanic_id: str
    epoch: int
    acl_edition: str
    config_hash: str
    mask_digest: str
    query_text: str
    inferred_ata: str | None
    scanned_doc_count: int
    scanned_chunk_count: int
    cache_hit: bool
    sanitized_nonfinite_count: int
    empty_reason: str | None
    hits: tuple[HybridHit, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mechanic_id": self.mechanic_id,
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "config_hash": self.config_hash,
            "mask_digest": self.mask_digest,
            "query_text": self.query_text,
            "inferred_ata": self.inferred_ata,
            "scanned_doc_count": self.scanned_doc_count,
            "scanned_chunk_count": self.scanned_chunk_count,
            "cache_hit": self.cache_hit,
            "sanitized_nonfinite_count": self.sanitized_nonfinite_count,
            "empty_reason": self.empty_reason,
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True)
class RetrievalCacheStats:
    """Telemetry snapshot for epoch/config-hash keyed retrieval cache."""

    active_config_hash: str | None
    entries: int
    hits: int
    misses: int
    epoch_invalidations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "entries": self.entries,
            "hits": self.hits,
            "misses": self.misses,
            "epoch_invalidations": self.epoch_invalidations,
        }
