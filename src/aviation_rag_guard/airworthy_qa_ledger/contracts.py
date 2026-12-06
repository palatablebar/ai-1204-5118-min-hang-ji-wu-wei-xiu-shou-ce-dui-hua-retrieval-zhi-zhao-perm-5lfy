"""Public contracts for QA compliance audit persistence and zero-leak conservation checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class InvariantCheckReport:
    """Conservation and zero-leak safety verification outcome for one QA execution."""

    passed: bool
    zero_unauthorized_leak: bool
    zero_superseded_citation: bool
    pruning_conserved: bool
    epoch_propagated: bool
    offsets_verified: bool
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "zero_unauthorized_leak": self.zero_unauthorized_leak,
            "zero_superseded_citation": self.zero_superseded_citation,
            "pruning_conserved": self.pruning_conserved,
            "epoch_propagated": self.epoch_propagated,
            "offsets_verified": self.offsets_verified,
            "violations": list(self.violations),
        }


@dataclass(frozen=True)
class QaAuditEntry:
    """Persisted audit ledger row recording license ACL, epoch hash, citations, and invariants."""

    audit_id: str
    session_id: str
    mechanic_id: str
    as_of_utc: str
    epoch: int
    acl_edition: str
    config_hash: str
    answer_status: str
    authorized_count: int
    retrieved_count: int
    retained_count: int
    pruned_count: int
    cited_doc_ids: tuple[str, ...]
    pruned_doc_ids: tuple[str, ...]
    invariants_passed: bool
    invariant_errors: tuple[str, ...]
    created_at: str
    query_caliber: str = "LIVE_TROUBLESHOOT"
    idempotency_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "session_id": self.session_id,
            "mechanic_id": self.mechanic_id,
            "as_of_utc": self.as_of_utc,
            "query_caliber": self.query_caliber,
            "idempotency_key": self.idempotency_key,
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "config_hash": self.config_hash,
            "answer_status": self.answer_status,
            "authorized_count": self.authorized_count,
            "retrieved_count": self.retrieved_count,
            "retained_count": self.retained_count,
            "pruned_count": self.pruned_count,
            "cited_doc_ids": list(self.cited_doc_ids),
            "pruned_doc_ids": list(self.pruned_doc_ids),
            "invariants_passed": self.invariants_passed,
            "invariant_errors": list(self.invariant_errors),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class LedgerComplianceSummary:
    """Aggregated compliance telemetry across persisted QA audit entries."""

    total_entries: int
    answered_entries: int
    refused_entries: int
    invariant_passed_entries: int
    invariant_failed_entries: int
    total_pruned_candidates: int
    distinct_epochs: tuple[int, ...]
    live_troubleshoot_entries: int = 0
    historical_audit_entries: int = 0
    deduplicated_replays: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_entries": self.total_entries,
            "answered_entries": self.answered_entries,
            "refused_entries": self.refused_entries,
            "invariant_passed_entries": self.invariant_passed_entries,
            "invariant_failed_entries": self.invariant_failed_entries,
            "total_pruned_candidates": self.total_pruned_candidates,
            "distinct_epochs": list(self.distinct_epochs),
            "live_troubleshoot_entries": self.live_troubleshoot_entries,
            "historical_audit_entries": self.historical_audit_entries,
            "deduplicated_replays": self.deduplicated_replays,
        }
