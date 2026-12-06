"""Authorized-only BM25 + semantic vector RRF ranker with numeric stability and cache invalidation."""

from __future__ import annotations

import hashlib
import math
from collections import Counter, OrderedDict
from typing import Any, Mapping, Sequence

from aviation_rag_guard.bulletin_epoch_index.contracts import EpochSnapshot
from aviation_rag_guard.core.manual_wal_db import canonical_json_sha256
from aviation_rag_guard.license_acl_precheck.contracts import AuthorizedCorpusMask
from aviation_rag_guard.manual_hybrid_fetch.contracts import (
    HybridHit,
    HybridRetrievalResult,
    RetrievalCacheStats,
)
from aviation_rag_guard.troubleshoot_rewriter.contracts import (
    ManualChunkSpan,
    RewrittenTroubleshootQuery,
)

MAX_FINITE_MAGNITUDE = 1e9


def sanitize_finite_score(value: Any, fallback: float = 0.0) -> tuple[float, bool]:
    """Coerce numeric value to a bounded finite float, flagging NaN/Inf/non-numeric inputs."""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return (fallback, True)
    if not math.isfinite(numeric):
        return (fallback, True)
    if numeric > MAX_FINITE_MAGNITUDE:
        return (MAX_FINITE_MAGNITUDE, True)
    if numeric < -MAX_FINITE_MAGNITUDE:
        return (-MAX_FINITE_MAGNITUDE, True)
    return (numeric, False)


def safe_minmax_normalize(values: Sequence[float]) -> list[float]:
    """Numerically stable min-max normalization handling empty or constant inputs."""
    if not values:
        return []
    cleaned = [sanitize_finite_score(v)[0] for v in values]
    low = min(cleaned)
    high = max(cleaned)
    span = high - low
    if not math.isfinite(span) or span <= 1e-12:
        return [1.0 if high > 0.0 else 0.0 for _ in cleaned]
    return [max(0.0, min(1.0, (val - low) / span)) for val in cleaned]


def stable_softmax(scores: Sequence[float]) -> list[float]:
    """Log-sum-exp shifted softmax safe against overflow, underflow, and NaN inputs."""
    if not scores:
        return []
    cleaned = [sanitize_finite_score(s)[0] for s in scores]
    peak = max(cleaned)
    exps = [math.exp(max(-700.0, min(0.0, val - peak))) for val in cleaned]
    denom = sum(exps)
    if not math.isfinite(denom) or denom <= 1e-15:
        uniform = 1.0 / len(cleaned)
        return [uniform for _ in cleaned]
    return [val / denom for val in exps]


def encode_hashed_semantic_vector(tokens: Sequence[str], dim: int = 64) -> tuple[float, ...]:
    """Deterministic signed feature-hashing dense vector normalized to unit L2 length."""
    safe_dim = max(8, int(dim))
    if not tokens:
        return tuple(0.0 for _ in range(safe_dim))
    buckets = [0.0] * safe_dim
    counts = Counter(tokens)
    for token, tf in counts.items():
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        slot = int.from_bytes(digest[:4], "big") % safe_dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        weight = 1.0 + math.log1p(tf)
        buckets[slot] += sign * weight
    norm_sq = sum(v * v for v in buckets)
    if norm_sq <= 1e-18 or not math.isfinite(norm_sq):
        return tuple(0.0 for _ in range(safe_dim))
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv_norm for v in buckets)


def safe_cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute bounded cosine similarity safe for zero vectors and non-finite entries."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a_raw, b_raw in zip(vec_a, vec_b):
        a_val, bad_a = sanitize_finite_score(a_raw)
        b_val, bad_b = sanitize_finite_score(b_raw)
        if bad_a or bad_b:
            continue
        dot += a_val * b_val
        norm_a += a_val * a_val
        norm_b += b_val * b_val
    if norm_a <= 1e-18 or norm_b <= 1e-18:
        return 0.0
    cosine = dot / math.sqrt(norm_a * norm_b)
    if not math.isfinite(cosine):
        return 0.0
    return max(-1.0, min(1.0, cosine))


def compute_bm25_scores(
    query_tokens: Sequence[str],
    chunks: Sequence[ManualChunkSpan],
    k1: float = 1.4,
    b: float = 0.72,
) -> list[float]:
    """Compute BM25 strictly over the authorized candidate chunk list (zero unauthorized IDF bleed)."""
    if not chunks or not query_tokens:
        return [0.0 for _ in chunks]
    num_docs = len(chunks)
    doc_freqs: Counter[str] = Counter()
    chunk_counters: list[Counter[str]] = []
    lengths: list[int] = []

    for chunk in chunks:
        counts = Counter(chunk.tokens)
        chunk_counters.append(counts)
        lengths.append(max(1, len(chunk.tokens)))
        for tok in counts:
            doc_freqs[tok] += 1

    avg_dl = sum(lengths) / max(1, num_docs)
    unique_query = list(dict.fromkeys(query_tokens))
    scores: list[float] = []

    for counts, dl in zip(chunk_counters, lengths):
        total = 0.0
        denom_norm = k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))
        for tok in unique_query:
            tf = counts.get(tok, 0)
            if tf <= 0:
                continue
            df = doc_freqs.get(tok, 0)
            idf = math.log(((num_docs - df + 0.5) / (df + 0.5)) + 1.0)
            total += idf * ((tf * (k1 + 1.0)) / (tf + denom_norm))
        scores.append(sanitize_finite_score(total)[0])
    return scores


def _rank_positions(scores: Sequence[float], chunks: Sequence[ManualChunkSpan]) -> list[int]:
    """Assign deterministic 1-based ranks with stable tie-breaking by (doc_id, chunk_id)."""
    order = sorted(
        range(len(chunks)),
        key=lambda i: (-scores[i], chunks[i].doc_id, chunks[i].chunk_id),
    )
    ranks = [len(chunks)] * len(chunks)
    for rank_idx, item_idx in enumerate(order, start=1):
        ranks[item_idx] = rank_idx
    return ranks


class ManualHybridRanker:
    """Pre-filtered BM25 + dense vector RRF ranker with config-hash cache invalidation."""

    def __init__(self, retrieval_policy: Mapping[str, Any] | None = None) -> None:
        cfg = dict(retrieval_policy or {})
        self.bm25_k1 = float(cfg.get("bm25_k1", 1.4))
        self.bm25_b = float(cfg.get("bm25_b", 0.72))
        self.rrf_k = max(1, int(cfg.get("rrf_k", 60)))
        self.dense_dim = max(8, int(cfg.get("dense_dim", 64)))
        self.bm25_weight = max(0.0, float(cfg.get("bm25_weight", 0.55)))
        self.dense_weight = max(0.0, float(cfg.get("dense_weight", 0.45)))
        self.ata_match_boost = max(0.0, float(cfg.get("ata_match_boost", 0.12)))
        self.default_top_k = max(1, int(cfg.get("top_k", 6)))
        self.cache_max_entries = max(4, int(cfg.get("cache_max_entries", 128)))

        self._active_config_hash: str | None = None
        self._cache: OrderedDict[str, HybridRetrievalResult] = OrderedDict()
        self._cache_hits = 0
        self._cache_misses = 0
        self._epoch_invalidations = 0

    def _sync_cache_epoch(self, config_hash: str) -> None:
        """Evict entire cache immediately when M3 commits a new config_hash/epoch (/54)."""
        if self._active_config_hash is not None and self._active_config_hash != config_hash:
            if self._cache:
                self._cache.clear()
            self._epoch_invalidations += 1
        self._active_config_hash = config_hash

    def cache_stats(self) -> RetrievalCacheStats:
        return RetrievalCacheStats(
            active_config_hash=self._active_config_hash,
            entries=len(self._cache),
            hits=self._cache_hits,
            misses=self._cache_misses,
            epoch_invalidations=self._epoch_invalidations,
        )

    def retrieve(
        self,
        query: RewrittenTroubleshootQuery,
        auth_mask: AuthorizedCorpusMask,
        snapshot: EpochSnapshot,
        chunks_by_doc: Mapping[str, Sequence[ManualChunkSpan]],
        top_k: int | None = None,
        dense_score_overrides: Mapping[str, Any] | None = None,
    ) -> HybridRetrievalResult:
        """Execute authorized-only hybrid RRF retrieval with empty-set & NaN guards (/43/50)."""
        if auth_mask.epoch != snapshot.epoch or auth_mask.config_hash != snapshot.config_hash:
            raise ValueError(
                f"Epoch/config_hash mismatch between ACL mask ({auth_mask.epoch}/{auth_mask.config_hash[:8]}) "
                f"and snapshot ({snapshot.epoch}/{snapshot.config_hash[:8]})"
            )

        self._sync_cache_epoch(snapshot.config_hash)
        limit = max(1, int(top_k if top_k is not None else self.default_top_k))

        # Never fall back to unauthorized corpus when authorized mask is empty.
        if not auth_mask.allowed_doc_ids:
            return HybridRetrievalResult(
                mechanic_id=auth_mask.mechanic_id,
                epoch=snapshot.epoch,
                acl_edition=snapshot.acl_edition,
                config_hash=snapshot.config_hash,
                mask_digest=auth_mask.mask_digest,
                query_text=query.rewritten_query,
                inferred_ata=query.inferred_ata,
                scanned_doc_count=0,
                scanned_chunk_count=0,
                cache_hit=False,
                sanitized_nonfinite_count=0,
                empty_reason=f"EMPTY_AUTHORIZED_CORPUS:{auth_mask.account_status}",
                hits=(),
            )

        if not query.query_tokens:
            return HybridRetrievalResult(
                mechanic_id=auth_mask.mechanic_id,
                epoch=snapshot.epoch,
                acl_edition=snapshot.acl_edition,
                config_hash=snapshot.config_hash,
                mask_digest=auth_mask.mask_digest,
                query_text=query.rewritten_query,
                inferred_ata=query.inferred_ata,
                scanned_doc_count=len(auth_mask.allowed_doc_ids),
                scanned_chunk_count=0,
                cache_hit=False,
                sanitized_nonfinite_count=0,
                empty_reason="EMPTY_QUERY_TOKENS",
                hits=(),
            )

        cache_key = canonical_json_sha256(
            {
                "epoch": snapshot.epoch,
                "acl_edition": snapshot.acl_edition,
                "config_hash": snapshot.config_hash,
                "mask_digest": auth_mask.mask_digest,
                "query_tokens": list(query.query_tokens),
                "inferred_ata": query.inferred_ata,
                "top_k": limit,
                "overrides": (
                    {str(k): str(v) for k, v in sorted(dense_score_overrides.items())}
                    if dense_score_overrides
                    else {}
                ),
            }
        )
        if cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            self._cache_hits += 1
            cached = self._cache[cache_key]
            return HybridRetrievalResult(
                mechanic_id=cached.mechanic_id,
                epoch=cached.epoch,
                acl_edition=cached.acl_edition,
                config_hash=cached.config_hash,
                mask_digest=cached.mask_digest,
                query_text=cached.query_text,
                inferred_ata=cached.inferred_ata,
                scanned_doc_count=cached.scanned_doc_count,
                scanned_chunk_count=cached.scanned_chunk_count,
                cache_hit=True,
                sanitized_nonfinite_count=cached.sanitized_nonfinite_count,
                empty_reason=cached.empty_reason,
                hits=cached.hits,
            )

        self._cache_misses += 1
        allowed_set = set(auth_mask.allowed_doc_ids)
        candidate_chunks: list[ManualChunkSpan] = []
        scanned_docs: set[str] = set()
        for doc_id in sorted(allowed_set):
            doc_chunks = chunks_by_doc.get(doc_id, ())
            if doc_chunks:
                scanned_docs.add(doc_id)
                candidate_chunks.extend(doc_chunks)

        if not candidate_chunks:
            return HybridRetrievalResult(
                mechanic_id=auth_mask.mechanic_id,
                epoch=snapshot.epoch,
                acl_edition=snapshot.acl_edition,
                config_hash=snapshot.config_hash,
                mask_digest=auth_mask.mask_digest,
                query_text=query.rewritten_query,
                inferred_ata=query.inferred_ata,
                scanned_doc_count=0,
                scanned_chunk_count=0,
                cache_hit=False,
                sanitized_nonfinite_count=0,
                empty_reason="NO_AUTHORIZED_CHUNKS",
                hits=(),
            )

        bm25_raw = compute_bm25_scores(
            query_tokens=query.query_tokens,
            chunks=candidate_chunks,
            k1=self.bm25_k1,
            b=self.bm25_b,
        )
        query_vec = encode_hashed_semantic_vector(query.query_tokens, dim=self.dense_dim)
        dense_raw: list[float] = []
        sanitized_count = 0

        for chunk in candidate_chunks:
            if dense_score_overrides and (
                chunk.chunk_id in dense_score_overrides or chunk.doc_id in dense_score_overrides
            ):
                raw_override = dense_score_overrides.get(chunk.chunk_id, dense_score_overrides.get(chunk.doc_id))
                val, was_bad = sanitize_finite_score(raw_override, fallback=0.0)
                if was_bad:
                    sanitized_count += 1
                dense_raw.append(val)
            else:
                chunk_vec = encode_hashed_semantic_vector(chunk.tokens, dim=self.dense_dim)
                dense_raw.append(safe_cosine_similarity(query_vec, chunk_vec))

        bm25_norm = safe_minmax_normalize(bm25_raw)
        dense_norm = safe_minmax_normalize(dense_raw)
        bm25_ranks = _rank_positions(bm25_raw, candidate_chunks)
        dense_ranks = _rank_positions(dense_raw, candidate_chunks)

        # RRF scale-invariant rank fusion + ATA chapter relevance alignment
        rrf_scores: list[float] = []
        ata_boosts: list[float] = []
        query_ata_prefix = query.inferred_ata[:5] if query.inferred_ata else None
        for idx_c, chunk in enumerate(candidate_chunks):
            rrf_val = (
                self.bm25_weight / (self.rrf_k + bm25_ranks[idx_c])
                + self.dense_weight / (self.rrf_k + dense_ranks[idx_c])
            )
            has_signal = bm25_raw[idx_c] > 0.0 or dense_raw[idx_c] > 0.05
            boost = 0.0
            if has_signal and query.inferred_ata:
                if chunk.ata_chapter == query.inferred_ata:
                    boost = self.ata_match_boost / (self.rrf_k + 1.0)
                elif query_ata_prefix and chunk.ata_chapter.startswith(query_ata_prefix):
                    boost = (0.5 * self.ata_match_boost) / (self.rrf_k + 1.0)
            ata_boosts.append(boost)
            rrf_scores.append(sanitize_finite_score(rrf_val + boost)[0])

        # Filter zero-lexical / low-semantic noise and cross-ATA mismatches when ATA is explicit.
        query_ata_major = query.inferred_ata[:2] if query.inferred_ata else None
        relevant_indices: list[int] = []
        for i in range(len(candidate_chunks)):
            chunk = candidate_chunks[i]
            ata_mismatch = (
                query_ata_major is not None
                and len(chunk.ata_chapter) >= 2
                and chunk.ata_chapter[:2] != query_ata_major
            )
            if ata_mismatch:
                if bm25_raw[i] >= 1.5:
                    relevant_indices.append(i)
            elif bm25_raw[i] > 0.0 or dense_raw[i] >= 0.25:
                relevant_indices.append(i)
        if not relevant_indices:
            result = HybridRetrievalResult(
                mechanic_id=auth_mask.mechanic_id,
                epoch=snapshot.epoch,
                acl_edition=snapshot.acl_edition,
                config_hash=snapshot.config_hash,
                mask_digest=auth_mask.mask_digest,
                query_text=query.rewritten_query,
                inferred_ata=query.inferred_ata,
                scanned_doc_count=len(scanned_docs),
                scanned_chunk_count=len(candidate_chunks),
                cache_hit=False,
                sanitized_nonfinite_count=sanitized_count,
                empty_reason="NO_MATCHING_AUTHORIZED_EVIDENCE",
                hits=(),
            )
            self._store_cache(cache_key, result)
            return result

        ordered = sorted(
            relevant_indices,
            key=lambda i: (-rrf_scores[i], -bm25_raw[i], candidate_chunks[i].doc_id, candidate_chunks[i].chunk_id),
        )[:limit]
        probs = stable_softmax([rrf_scores[i] for i in ordered])

        hits = tuple(
            HybridHit(
                doc_id=candidate_chunks[i].doc_id,
                chunk_id=candidate_chunks[i].chunk_id,
                ata_chapter=candidate_chunks[i].ata_chapter,
                bm25_raw=bm25_raw[i],
                bm25_norm=bm25_norm[i],
                dense_raw=dense_raw[i],
                dense_norm=dense_norm[i],
                bm25_rank=bm25_ranks[i],
                dense_rank=dense_ranks[i],
                ata_boost=ata_boosts[i],
                rrf_score=rrf_scores[i],
                softmax_prob=probs[pos],
                chunk=candidate_chunks[i],
            )
            for pos, i in enumerate(ordered)
        )
        result = HybridRetrievalResult(
            mechanic_id=auth_mask.mechanic_id,
            epoch=snapshot.epoch,
            acl_edition=snapshot.acl_edition,
            config_hash=snapshot.config_hash,
            mask_digest=auth_mask.mask_digest,
            query_text=query.rewritten_query,
            inferred_ata=query.inferred_ata,
            scanned_doc_count=len(scanned_docs),
            scanned_chunk_count=len(candidate_chunks),
            cache_hit=False,
            sanitized_nonfinite_count=sanitized_count,
            empty_reason=None,
            hits=hits,
        )
        self._store_cache(cache_key, result)
        return result

    def _store_cache(self, cache_key: str, result: HybridRetrievalResult) -> None:
        self._cache[cache_key] = result
        self._cache.move_to_end(cache_key)
        while len(self._cache) > self.cache_max_entries:
            self._cache.popitem(last=False)
