"""Service facade for QA audit ledger persistence and compliance export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aviation_rag_guard.airworthy_qa_ledger.audit_recorder import (
    QaAuditRecorder,
    verify_qa_invariants,
)
from aviation_rag_guard.airworthy_qa_ledger.contracts import (
    InvariantCheckReport,
    LedgerComplianceSummary,
    QaAuditEntry,
)
from aviation_rag_guard.bulletin_epoch_index.contracts import EpochSnapshot
from aviation_rag_guard.core.manual_wal_db import ManualWalStore
from aviation_rag_guard.grounded_cite_synth.contracts import TroubleshootingAnswerSheet
from aviation_rag_guard.license_acl_precheck.contracts import AuthorizedCorpusMask
from aviation_rag_guard.superseded_doc_prune.contracts import PrunedEvidenceBundle


class AirworthyQaLedgerService:
    """Manages SQLite WAL QA audit logs, safety invariants, and atomic JSON exports."""

    def __init__(self, store: ManualWalStore) -> None:
        self._recorder = QaAuditRecorder(store=store)

    def record_qa(
        self,
        session_id: str,
        snapshot: EpochSnapshot,
        auth_mask: AuthorizedCorpusMask,
        pruned_bundle: PrunedEvidenceBundle,
        answer_sheet: TroubleshootingAnswerSheet,
        idempotency_key: str | None = None,
    ) -> tuple[QaAuditEntry, InvariantCheckReport, bool]:
        return self._recorder.record_transaction(
            session_id=session_id,
            snapshot=snapshot,
            auth_mask=auth_mask,
            pruned_bundle=pruned_bundle,
            answer_sheet=answer_sheet,
            idempotency_key=idempotency_key,
        )

    def find_recorded(self, idempotency_key: str):
        return self._recorder.find_by_idempotency_key(idempotency_key)

    def list_replay_events(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._recorder.list_replay_events(limit=limit)

    def check_invariants(
        self,
        snapshot: EpochSnapshot,
        auth_mask: AuthorizedCorpusMask,
        pruned_bundle: PrunedEvidenceBundle,
        answer_sheet: TroubleshootingAnswerSheet,
    ) -> InvariantCheckReport:
        return verify_qa_invariants(snapshot, auth_mask, pruned_bundle, answer_sheet)

    def list_audit_entries(
        self,
        mechanic_id: str | None = None,
        limit: int = 50,
        query_caliber: str | None = None,
    ) -> list[QaAuditEntry]:
        return self._recorder.list_entries(
            mechanic_id=mechanic_id, limit=limit, query_caliber=query_caliber
        )

    def get_audit_payload(self, audit_id: str) -> dict[str, Any] | None:
        return self._recorder.get_payload(audit_id)

    def compliance_summary(self) -> LedgerComplianceSummary:
        return self._recorder.summarize()

    def export_compliance_report(
        self,
        output_path: str | Path,
        mechanic_id: str | None = None,
        limit: int = 100,
        query_caliber: str | None = None,
    ) -> Path:
        return self._recorder.export_report_atomic(
            output_path=output_path,
            mechanic_id=mechanic_id,
            limit=limit,
            query_caliber=query_caliber,
        )
