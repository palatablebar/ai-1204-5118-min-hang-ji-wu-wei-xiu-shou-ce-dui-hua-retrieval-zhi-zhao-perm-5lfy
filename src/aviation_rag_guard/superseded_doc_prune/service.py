"""Service facade for pruning superseded and out-of-window airworthiness bulletins."""

from __future__ import annotations

from typing import Any, Mapping

from aviation_rag_guard.bulletin_epoch_index.contracts import BulletinRecord, EpochSnapshot
from aviation_rag_guard.core.manual_wal_db import parse_iso_utc
from aviation_rag_guard.manual_hybrid_fetch.contracts import HybridRetrievalResult
from aviation_rag_guard.query_caliber import (
    CALIBER_LIVE_TROUBLESHOOT,
    CALIBER_HISTORICAL_AUDIT,
)
from aviation_rag_guard.superseded_doc_prune.contracts import PrunedEvidenceBundle
from aviation_rag_guard.superseded_doc_prune.validity_pruner import (
    check_bulletin_validity,
    collect_obsolete_bulletin_ids,
    prune_hybrid_candidates,
    resolve_active_replacement,
)


class SupersededDocPruneService:
    """Enforces query-time elimination of superseded, revoked, draft, and expired manuals."""

    def __init__(self, pruning_policy: Mapping[str, Any] | None = None) -> None:
        self.pruning_policy = dict(pruning_policy or {})

    def prune_bundle(
        self,
        retrieval: HybridRetrievalResult,
        snapshot: EpochSnapshot,
        as_of_utc: str,
        query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
    ) -> PrunedEvidenceBundle:
        return prune_hybrid_candidates(
            retrieval=retrieval,
            snapshot=snapshot,
            as_of_utc=as_of_utc,
            pruning_policy=self.pruning_policy,
            query_caliber=query_caliber,
        )

    def prune_live_bundle(
        self,
        retrieval: HybridRetrievalResult,
        snapshot: EpochSnapshot,
        as_of_utc: str,
    ) -> PrunedEvidenceBundle:
        """Live troubleshooting caliber: sealed / out-of-window bulletins are always refused."""
        return self.prune_bundle(retrieval, snapshot, as_of_utc, CALIBER_LIVE_TROUBLESHOOT)

    def prune_historical_bundle(
        self,
        retrieval: HybridRetrievalResult,
        snapshot: EpochSnapshot,
        as_of_utc: str,
    ) -> PrunedEvidenceBundle:
        """Historical audit caliber: recall only the governing revision in its original window."""
        return self.prune_bundle(retrieval, snapshot, as_of_utc, CALIBER_HISTORICAL_AUDIT)

    def is_bulletin_effective(
        self,
        bulletin: BulletinRecord,
        snapshot: EpochSnapshot,
        as_of_utc: str,
        query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
    ) -> tuple[bool, str, str | None]:
        valid, verdict, replacement, _ = check_bulletin_validity(
            bulletin=bulletin,
            snapshot=snapshot,
            as_of_dt=parse_iso_utc(as_of_utc),
            pruning_policy=self.pruning_policy,
            query_caliber=query_caliber,
        )
        return (valid, verdict, replacement)

    def resolve_latest_replacement(
        self,
        bulletin_id: str,
        snapshot: EpochSnapshot,
        as_of_utc: str,
    ) -> str | None:
        return resolve_active_replacement(bulletin_id, snapshot, parse_iso_utc(as_of_utc))

    def list_obsolete_doc_ids(
        self,
        snapshot: EpochSnapshot,
        as_of_utc: str,
        query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
    ) -> tuple[str, ...]:
        return collect_obsolete_bulletin_ids(
            snapshot, as_of_utc, self.pruning_policy, query_caliber=query_caliber
        )
