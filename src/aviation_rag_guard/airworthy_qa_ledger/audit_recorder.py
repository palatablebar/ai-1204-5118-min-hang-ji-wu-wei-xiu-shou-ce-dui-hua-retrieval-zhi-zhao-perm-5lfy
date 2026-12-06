"""Audit ledger persistence, zero-leak invariant verification, and atomic JSON export."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from aviation_rag_guard.airworthy_qa_ledger.contracts import (
    InvariantCheckReport,
    LedgerComplianceSummary,
    QaAuditEntry,
)
from aviation_rag_guard.bulletin_epoch_index.contracts import EpochSnapshot
from aviation_rag_guard.core.manual_wal_db import (
    ManualWalStore,
    parse_iso_utc,
    utc_now_iso,
    write_atomic_json,
)
from aviation_rag_guard.grounded_cite_synth.contracts import TroubleshootingAnswerSheet
from aviation_rag_guard.license_acl_precheck.contracts import AuthorizedCorpusMask
from aviation_rag_guard.superseded_doc_prune.contracts import PrunedEvidenceBundle


def _snapshot_obsolete_ids(snapshot: EpochSnapshot, as_of_utc: str) -> set[str]:
    as_of_dt = parse_iso_utc(as_of_utc)
    obsolete: set[str] = set()
    by_id = snapshot.by_id()
    for rec in snapshot.bulletins:
        if rec.status != "ACTIVE":
            obsolete.add(rec.bulletin_id)
            continue
        start_dt = parse_iso_utc(rec.effective_from)
        if as_of_dt < start_dt:
            obsolete.add(rec.bulletin_id)
            continue
        if rec.effective_until is not None and as_of_dt >= parse_iso_utc(rec.effective_until):
            obsolete.add(rec.bulletin_id)
            continue
        # Also treat any bulletin targeted by an active effective replacement as obsolete
        for rep_id in snapshot.supersede_map.get(rec.bulletin_id, ()):
            rep = by_id.get(rep_id)
            if rep and rep.status == "ACTIVE" and parse_iso_utc(rep.effective_from) <= as_of_dt:
                if rep.effective_until is None or as_of_dt < parse_iso_utc(rep.effective_until):
                    obsolete.add(rec.bulletin_id)
                    break
    return obsolete


def verify_qa_invariants(
    snapshot: EpochSnapshot,
    auth_mask: AuthorizedCorpusMask,
    pruned_bundle: PrunedEvidenceBundle,
    answer_sheet: TroubleshootingAnswerSheet,
) -> InvariantCheckReport:
    """Verify zero unauthorized leaks, zero superseded citations, epoch propagation, and conservation."""
    violations: list[str] = []

    epoch_propagated = (
        snapshot.epoch == auth_mask.epoch == pruned_bundle.epoch == answer_sheet.epoch
        and snapshot.acl_edition == auth_mask.acl_edition == pruned_bundle.acl_edition == answer_sheet.acl_edition
        and snapshot.config_hash == auth_mask.config_hash == pruned_bundle.config_hash == answer_sheet.config_hash
    )
    if not epoch_propagated:
        violations.append("epoch/acl_edition/config_hash propagation mismatch across pipeline modules")

    allowed_set = set(auth_mask.allowed_doc_ids)
    cited_ids = set(answer_sheet.cited_doc_ids())
    unauthorized_cites = sorted(cited_ids - allowed_set)
    zero_unauthorized_leak = len(unauthorized_cites) == 0
    if not zero_unauthorized_leak:
        violations.append(f"unauthorized citations leaked: {', '.join(unauthorized_cites)}")

    obsolete_set = _snapshot_obsolete_ids(snapshot, answer_sheet.as_of_utc) | set(
        pruned_bundle.superseded_doc_ids
    )
    superseded_cites = sorted(cited_ids & obsolete_set)
    zero_superseded_citation = len(superseded_cites) == 0
    if not zero_superseded_citation:
        violations.append(f"superseded or out-of-window citations leaked: {', '.join(superseded_cites)}")

    pruning_conserved = (
        len(pruned_bundle.retained) + len(pruned_bundle.pruned) == pruned_bundle.input_count
        and pruned_bundle.accounting_conserved
    )
    if not pruning_conserved:
        violations.append(
            f"pruning accounting mismatch: retained({len(pruned_bundle.retained)}) + "
            f"pruned({len(pruned_bundle.pruned)}) != retrieved({pruned_bundle.input_count})"
        )

    offsets_verified = answer_sheet.all_offsets_verified
    if answer_sheet.status == "ANSWERED" and not answer_sheet.citations:
        offsets_verified = False
        violations.append("ANSWERED sheet has zero verified citations")
    elif not offsets_verified:
        violations.append("one or more citations failed raw character-offset verification")

    return InvariantCheckReport(
        passed=len(violations) == 0,
        zero_unauthorized_leak=zero_unauthorized_leak,
        zero_superseded_citation=zero_superseded_citation,
        pruning_conserved=pruning_conserved,
        epoch_propagated=epoch_propagated,
        offsets_verified=offsets_verified,
        violations=tuple(violations),
    )


def _row_to_entry(row: sqlite3.Row) -> QaAuditEntry:
    return QaAuditEntry(
        audit_id=str(row["audit_id"]),
        session_id=str(row["session_id"]),
        mechanic_id=str(row["mechanic_id"]),
        as_of_utc=str(row["as_of_utc"]),
        epoch=int(row["epoch"]),
        acl_edition=str(row["acl_edition"]),
        config_hash=str(row["config_hash"]),
        answer_status=str(row["answer_status"]),
        authorized_count=int(row["authorized_count"]),
        retrieved_count=int(row["retrieved_count"]),
        retained_count=int(row["retained_count"]),
        pruned_count=int(row["pruned_count"]),
        cited_doc_ids=tuple(json.loads(str(row["cited_doc_ids_json"]))),
        pruned_doc_ids=tuple(json.loads(str(row["pruned_doc_ids_json"]))),
        invariants_passed=bool(int(row["invariants_passed"])),
        invariant_errors=tuple(json.loads(str(row["invariant_errors_json"]))),
        created_at=str(row["created_at"]),
    )


class QaAuditRecorder:
    """Persists verified QA transactions to SQLite WAL and writes atomic JSON audit reports."""

    def __init__(self, store: ManualWalStore) -> None:
        self.store = store

    def record_transaction(
        self,
        session_id: str,
        snapshot: EpochSnapshot,
        auth_mask: AuthorizedCorpusMask,
        pruned_bundle: PrunedEvidenceBundle,
        answer_sheet: TroubleshootingAnswerSheet,
    ) -> tuple[QaAuditEntry, InvariantCheckReport]:
        report = verify_qa_invariants(snapshot, auth_mask, pruned_bundle, answer_sheet)
        audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = utc_now_iso()
        cited_ids = answer_sheet.cited_doc_ids()
        pruned_ids = pruned_bundle.superseded_doc_ids

        payload = {
            "audit_id": audit_id,
            "session_id": session_id,
            "snapshot": snapshot.to_summary_dict(),
            "auth_mask": auth_mask.to_dict(),
            "pruned_bundle": pruned_bundle.to_dict(),
            "answer_sheet": answer_sheet.to_dict(),
            "invariants": report.to_dict(),
            "created_at": created_at,
        }
        with self.store.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO qa_audit_ledger (
                    audit_id, session_id, mechanic_id, as_of_utc, epoch, acl_edition, config_hash,
                    answer_status, authorized_count, retrieved_count, retained_count, pruned_count,
                    cited_doc_ids_json, pruned_doc_ids_json, invariants_passed, invariant_errors_json,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    session_id,
                    answer_sheet.mechanic_id,
                    answer_sheet.as_of_utc,
                    snapshot.epoch,
                    snapshot.acl_edition,
                    snapshot.config_hash,
                    answer_sheet.status,
                    len(auth_mask.allowed_doc_ids),
                    pruned_bundle.input_count,
                    len(pruned_bundle.retained),
                    len(pruned_bundle.pruned),
                    json.dumps(list(cited_ids), ensure_ascii=False),
                    json.dumps(list(pruned_ids), ensure_ascii=False),
                    1 if report.passed else 0,
                    json.dumps(list(report.violations), ensure_ascii=False),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )

        entry = QaAuditEntry(
            audit_id=audit_id,
            session_id=session_id,
            mechanic_id=answer_sheet.mechanic_id,
            as_of_utc=answer_sheet.as_of_utc,
            epoch=snapshot.epoch,
            acl_edition=snapshot.acl_edition,
            config_hash=snapshot.config_hash,
            answer_status=answer_sheet.status,
            authorized_count=len(auth_mask.allowed_doc_ids),
            retrieved_count=pruned_bundle.input_count,
            retained_count=len(pruned_bundle.retained),
            pruned_count=len(pruned_bundle.pruned),
            cited_doc_ids=cited_ids,
            pruned_doc_ids=pruned_ids,
            invariants_passed=report.passed,
            invariant_errors=report.violations,
            created_at=created_at,
        )
        return (entry, report)

    def list_entries(
        self,
        mechanic_id: str | None = None,
        limit: int = 50,
    ) -> list[QaAuditEntry]:
        safe_limit = max(1, min(int(limit), 500))
        with self.store.read_session() as conn:
            if mechanic_id:
                rows = conn.execute(
                    """
                    SELECT * FROM qa_audit_ledger
                    WHERE mechanic_id = ?
                    ORDER BY created_at DESC, audit_id DESC
                    LIMIT ?
                    """,
                    (mechanic_id, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM qa_audit_ledger
                    ORDER BY created_at DESC, audit_id DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
            return [_row_to_entry(row) for row in rows]

    def get_payload(self, audit_id: str) -> dict[str, Any] | None:
        with self.store.read_session() as conn:
            row = conn.execute(
                "SELECT payload_json FROM qa_audit_ledger WHERE audit_id = ?", (audit_id,)
            ).fetchone()
            return json.loads(str(row["payload_json"])) if row else None

    def summarize(self) -> LedgerComplianceSummary:
        with self.store.read_session() as conn:
            rows = conn.execute("SELECT * FROM qa_audit_ledger").fetchall()
        entries = [_row_to_entry(row) for row in rows]
        answered = sum(1 for item in entries if item.answer_status == "ANSWERED")
        passed = sum(1 for item in entries if item.invariants_passed)
        total_pruned = sum(item.pruned_count for item in entries)
        epochs = tuple(sorted({item.epoch for item in entries}))
        return LedgerComplianceSummary(
            total_entries=len(entries),
            answered_entries=answered,
            refused_entries=len(entries) - answered,
            invariant_passed_entries=passed,
            invariant_failed_entries=len(entries) - passed,
            total_pruned_candidates=total_pruned,
            distinct_epochs=epochs,
        )

    def export_report_atomic(
        self,
        output_path: str | Path,
        mechanic_id: str | None = None,
        limit: int = 100,
    ) -> Path:
        """Atomically export a structured compliance audit report to JSON."""
        entries = self.list_entries(mechanic_id=mechanic_id, limit=limit)
        summary = self.summarize()
        payload = {
            "exported_at": utc_now_iso(),
            "filter_mechanic_id": mechanic_id,
            "summary": summary.to_dict(),
            "entries": [item.to_dict() for item in entries],
        }
        return write_atomic_json(output_path, payload)
