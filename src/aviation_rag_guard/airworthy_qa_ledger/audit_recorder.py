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
from aviation_rag_guard.query_caliber import CALIBER_HISTORICAL_AUDIT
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


def _historical_window_ineligible_ids(snapshot: EpochSnapshot, as_of_utc: str) -> set[str]:
    """Bulletin IDs that a historical replay at as_of_utc must never cite.

    A sealed revision is recallable only inside its original effective window. Revisions that
    become effective strictly after the replay instant (NOT_YET_EFFECTIVE), REVOKED and DRAFT
    records remain ineligible. Window-expired sealed revisions are likewise ineligible.
    """
    as_of_dt = parse_iso_utc(as_of_utc)
    ineligible: set[str] = set()
    for rec in snapshot.bulletins:
        if rec.status in ("REVOKED", "DRAFT"):
            ineligible.add(rec.bulletin_id)
            continue
        start_dt = parse_iso_utc(rec.effective_from)
        if as_of_dt < start_dt:
            ineligible.add(rec.bulletin_id)
            continue
        if rec.effective_until is not None and as_of_dt >= parse_iso_utc(rec.effective_until):
            ineligible.add(rec.bulletin_id)
    return ineligible


def verify_qa_invariants(
    snapshot: EpochSnapshot,
    auth_mask: AuthorizedCorpusMask,
    pruned_bundle: PrunedEvidenceBundle,
    answer_sheet: TroubleshootingAnswerSheet,
) -> InvariantCheckReport:
    """Verify zero unauthorized leaks, zero superseded citations, epoch propagation, and conservation."""
    violations: list[str] = []
    historical = pruned_bundle.query_caliber == CALIBER_HISTORICAL_AUDIT

    if answer_sheet.query_caliber != pruned_bundle.query_caliber:
        violations.append(
            f"query caliber mismatch: prune={pruned_bundle.query_caliber} vs sheet={answer_sheet.query_caliber}"
        )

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

    if historical:
        # Historical replay: only future/non-window/non-replayable records are forbidden; sealed
        # governing revisions inside their original window are legitimate evidence.
        ineligible_set = _historical_window_ineligible_ids(snapshot, answer_sheet.as_of_utc) | set(
            pruned_bundle.superseded_doc_ids
        )
        leaked_cites = sorted(cited_ids & ineligible_set)
        zero_superseded_citation = len(leaked_cites) == 0
        if not zero_superseded_citation:
            violations.append(
                "historical replay leaked revisions outside the original governing window: "
                + ", ".join(leaked_cites)
            )
        # Every historical ANSWERED citation must be flagged as a then-governing revision.
        governing_ids = set(answer_sheet.historical_governing_doc_ids())
        unflagged = sorted(cited_ids - governing_ids)
        if answer_sheet.status == "ANSWERED" and unflagged:
            zero_superseded_citation = False
            violations.append(
                "historical replay citations missing governing-revision attestation: "
                + ", ".join(unflagged)
            )
    else:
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
        query_caliber=str(row["query_caliber"]),
        idempotency_key=(
            str(row["idempotency_key"]) if row["idempotency_key"] is not None else None
        ),
    )


class QaAuditRecorder:
    """Persists verified QA transactions to SQLite WAL and writes atomic JSON audit reports."""

    def __init__(self, store: ManualWalStore) -> None:
        self.store = store

    def find_by_idempotency_key(self, idempotency_key: str) -> tuple[QaAuditEntry, InvariantCheckReport] | None:
        """Return the previously persisted transaction for an idempotency key, if any."""
        with self.store.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM qa_audit_ledger WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            entry = _row_to_entry(row)
            payload = json.loads(str(row["payload_json"]))
            report = InvariantCheckReport(
                passed=bool(int(row["invariants_passed"])),
                zero_unauthorized_leak=bool(payload["invariants"]["zero_unauthorized_leak"]),
                zero_superseded_citation=bool(payload["invariants"]["zero_superseded_citation"]),
                pruning_conserved=bool(payload["invariants"]["pruning_conserved"]),
                epoch_propagated=bool(payload["invariants"]["epoch_propagated"]),
                offsets_verified=bool(payload["invariants"]["offsets_verified"]),
                violations=tuple(json.loads(str(row["invariant_errors_json"]))),
            )
            return entry, report

    def _append_replay_event(
        self,
        *,
        idempotency_key: str,
        audit_id: str,
        query_caliber: str,
        event_kind: str,
    ) -> None:
        with self.store.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO ledger_replay_events (
                    idempotency_key, audit_id, query_caliber, event_kind, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (idempotency_key, audit_id, query_caliber, event_kind, utc_now_iso()),
            )

    def record_transaction(
        self,
        session_id: str,
        snapshot: EpochSnapshot,
        auth_mask: AuthorizedCorpusMask,
        pruned_bundle: PrunedEvidenceBundle,
        answer_sheet: TroubleshootingAnswerSheet,
        idempotency_key: str | None = None,
    ) -> tuple[QaAuditEntry, InvariantCheckReport, bool]:
        """Persist a QA transaction idempotently.

        Returns ``(entry, report, deduped)`` where ``deduped=True`` means an identical logical
        request was already recorded: the existing ledger row is returned and no new row is
        inserted, so re-runs never occupy a second ledger slot.
        """
        if idempotency_key:
            existing = self.find_by_idempotency_key(idempotency_key)
            if existing is not None:
                prev_entry, prev_report = existing
                self._append_replay_event(
                    idempotency_key=idempotency_key,
                    audit_id=prev_entry.audit_id,
                    query_caliber=prev_entry.query_caliber,
                    event_kind="DEDUPLICATED_REPLAY",
                )
                return prev_entry, prev_report, True

        report = verify_qa_invariants(snapshot, auth_mask, pruned_bundle, answer_sheet)
        audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = utc_now_iso()
        cited_ids = answer_sheet.cited_doc_ids()
        pruned_ids = pruned_bundle.superseded_doc_ids

        payload = {
            "audit_id": audit_id,
            "session_id": session_id,
            "query_caliber": answer_sheet.query_caliber,
            "idempotency_key": idempotency_key,
            "snapshot": snapshot.to_summary_dict(),
            "auth_mask": auth_mask.to_dict(),
            "pruned_bundle": pruned_bundle.to_dict(),
            "answer_sheet": answer_sheet.to_dict(),
            "invariants": report.to_dict(),
            "created_at": created_at,
        }
        with self.store.write_transaction() as conn:
            # Re-check inside the serialized transaction to close concurrent insert races.
            if idempotency_key:
                raced = conn.execute(
                    "SELECT * FROM qa_audit_ledger WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if raced is not None:
                    entry = _row_to_entry(raced)
                    raced_payload = json.loads(str(raced["payload_json"]))
                    raced_report = InvariantCheckReport(
                        passed=bool(int(raced["invariants_passed"])),
                        zero_unauthorized_leak=bool(
                            raced_payload["invariants"]["zero_unauthorized_leak"]
                        ),
                        zero_superseded_citation=bool(
                            raced_payload["invariants"]["zero_superseded_citation"]
                        ),
                        pruning_conserved=bool(raced_payload["invariants"]["pruning_conserved"]),
                        epoch_propagated=bool(raced_payload["invariants"]["epoch_propagated"]),
                        offsets_verified=bool(raced_payload["invariants"]["offsets_verified"]),
                        violations=tuple(json.loads(str(raced["invariant_errors_json"]))),
                    )
                    conn.execute(
                        """
                        INSERT INTO ledger_replay_events (
                            idempotency_key, audit_id, query_caliber, event_kind, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            idempotency_key,
                            entry.audit_id,
                            entry.query_caliber,
                            "DEDUPLICATED_REPLAY",
                            utc_now_iso(),
                        ),
                    )
                    return entry, raced_report, True
            conn.execute(
                """
                INSERT INTO qa_audit_ledger (
                    audit_id, session_id, mechanic_id, as_of_utc, epoch, acl_edition, config_hash,
                    answer_status, authorized_count, retrieved_count, retained_count, pruned_count,
                    cited_doc_ids_json, pruned_doc_ids_json, invariants_passed, invariant_errors_json,
                    payload_json, created_at, query_caliber, idempotency_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    answer_sheet.query_caliber,
                    idempotency_key,
                ),
            )
            if idempotency_key:
                conn.execute(
                    """
                    INSERT INTO ledger_replay_events (
                        idempotency_key, audit_id, query_caliber, event_kind, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        audit_id,
                        answer_sheet.query_caliber,
                        "FIRST_OCCURRENCE",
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
            query_caliber=answer_sheet.query_caliber,
            idempotency_key=idempotency_key,
        )
        return (entry, report, False)

    def list_entries(
        self,
        mechanic_id: str | None = None,
        limit: int = 50,
        query_caliber: str | None = None,
    ) -> list[QaAuditEntry]:
        safe_limit = max(1, min(int(limit), 500))
        with self.store.read_session() as conn:
            clauses: list[str] = []
            params: list[Any] = []
            if mechanic_id:
                clauses.append("mechanic_id = ?")
                params.append(mechanic_id)
            if query_caliber:
                clauses.append("query_caliber = ?")
                params.append(query_caliber)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(safe_limit)
            rows = conn.execute(
                f"""
                SELECT * FROM qa_audit_ledger
                {where}
                ORDER BY created_at DESC, audit_id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_entry(row) for row in rows]

    def get_payload(self, audit_id: str) -> dict[str, Any] | None:
        with self.store.read_session() as conn:
            row = conn.execute(
                "SELECT payload_json FROM qa_audit_ledger WHERE audit_id = ?", (audit_id,)
            ).fetchone()
            return json.loads(str(row["payload_json"])) if row else None

    def list_replay_events(self, limit: int = 100) -> list[dict[str, Any]]:
        """List idempotency / deduplication trace events (first occurrence vs suppressed rerun)."""
        safe_limit = max(1, min(int(limit), 1000))
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT idempotency_key, audit_id, query_caliber, event_kind, created_at
                FROM ledger_replay_events
                ORDER BY event_id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [
            {
                "idempotency_key": str(row["idempotency_key"]),
                "audit_id": str(row["audit_id"]),
                "query_caliber": str(row["query_caliber"]),
                "event_kind": str(row["event_kind"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def summarize(self) -> LedgerComplianceSummary:
        with self.store.read_session() as conn:
            rows = conn.execute("SELECT * FROM qa_audit_ledger").fetchall()
        entries = [_row_to_entry(row) for row in rows]
        answered = sum(1 for item in entries if item.answer_status == "ANSWERED")
        passed = sum(1 for item in entries if item.invariants_passed)
        total_pruned = sum(item.pruned_count for item in entries)
        epochs = tuple(sorted({item.epoch for item in entries}))
        live_count = sum(
            1 for item in entries if item.query_caliber != CALIBER_HISTORICAL_AUDIT
        )
        historical_count = sum(
            1 for item in entries if item.query_caliber == CALIBER_HISTORICAL_AUDIT
        )
        # Re-runs are recorded as DEDUPLICATED_REPLAY events; no second ledger row is inserted.
        with self.store.read_session() as conn:
            deduped = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ledger_replay_events WHERE event_kind = 'DEDUPLICATED_REPLAY'"
                ).fetchone()[0]
            )
        return LedgerComplianceSummary(
            total_entries=len(entries),
            answered_entries=answered,
            refused_entries=len(entries) - answered,
            invariant_passed_entries=passed,
            invariant_failed_entries=len(entries) - passed,
            total_pruned_candidates=total_pruned,
            distinct_epochs=epochs,
            live_troubleshoot_entries=live_count,
            historical_audit_entries=historical_count,
            deduplicated_replays=deduped,
        )

    def export_report_atomic(
        self,
        output_path: str | Path,
        mechanic_id: str | None = None,
        limit: int = 100,
        query_caliber: str | None = None,
    ) -> Path:
        """Atomically export a structured compliance audit report to JSON."""
        entries = self.list_entries(
            mechanic_id=mechanic_id, limit=limit, query_caliber=query_caliber
        )
        summary = self.summarize()
        payload = {
            "exported_at": utc_now_iso(),
            "filter_mechanic_id": mechanic_id,
            "filter_query_caliber": query_caliber,
            "summary": summary.to_dict(),
            "replay_events": self.list_replay_events(limit=limit),
            "entries": [item.to_dict() for item in entries],
        }
        return write_atomic_json(output_path, payload)
