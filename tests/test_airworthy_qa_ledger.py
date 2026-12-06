"""Unit tests for M7 airworthy_qa_ledger (SQLite WAL audit, invariants, atomic JSON export)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aviation_rag_guard.airworthy_qa_ledger import AirworthyQaLedgerService
from aviation_rag_guard.bulletin_epoch_index import BulletinEpochService
from aviation_rag_guard.core.manual_wal_db import ManualWalStore
from aviation_rag_guard.grounded_cite_synth import (
    GroundedCiteSynthService,
    TroubleshootingAnswerSheet,
    VerifiedCitation,
)
from aviation_rag_guard.license_acl_precheck import (
    LicenseAclPrecheckService,
    MechanicLicenseProfile,
)
from aviation_rag_guard.manual_hybrid_fetch import ManualHybridFetchService
from aviation_rag_guard.superseded_doc_prune import SupersededDocPruneService
from aviation_rag_guard.troubleshoot_rewriter import TroubleshootRewriterService


class TestAirworthyQaLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = ManualWalStore(self.tmp_dir / "ledger.db")
        self.epoch_service = BulletinEpochService(self.store, initial_acl_edition="ACL-L1")
        self.rewriter = TroubleshootRewriterService()
        self.acl = LicenseAclPrecheckService()
        self.hybrid = ManualHybridFetchService()
        self.pruner = SupersededDocPruneService()
        self.synth = GroundedCiteSynthService()
        self.ledger = AirworthyQaLedgerService(self.store)
        self.as_of = "2026-06-15T08:30:00Z"

        self.snapshot = self.epoch_service.bootstrap_corpus(
            [
                {
                    "bulletin_id": "AD-OLD-1",
                    "doc_family": "A320-HYD",
                    "revision_no": 1,
                    "title": "旧版",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "SUPERSEDED",
                    "supersedes_id": None,
                    "effective_from": "2025-01-01T00:00:00Z",
                    "effective_until": "2026-04-01T00:00:00Z",
                    "raw_text": "ATA 29-11-00 绿系统 PTU 旧版通告。",
                },
                {
                    "bulletin_id": "AD-CUR-2",
                    "doc_family": "A320-HYD",
                    "revision_no": 2,
                    "title": "现行版",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": "AD-OLD-1",
                    "effective_from": "2026-04-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM 现行通告，力矩 24 N·m。",
                },
                {
                    "bulletin_id": "AMM-C919-RESTRICTED",
                    "doc_family": "C919-APU",
                    "revision_no": 1,
                    "title": "C919 涉密",
                    "aircraft_type": "C919",
                    "ata_chapter": "49-10-00",
                    "required_categories": ["B2"],
                    "min_clearance": 4,
                    "allowed_stations": ["PVG"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 49-10-00 C919 APU 引气活门涉密规程。",
                },
            ],
            acl_edition="ACL-L1",
        )
        self.mechanic = MechanicLicenseProfile(
            mechanic_id="M-L1",
            name="刘工",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-12-31T00:00:00Z",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_full(self):
        query = self.rewriter.rewrite_single("A320 ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM")
        mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        chunks = {
            rec.bulletin_id: self.rewriter.segment_manual(rec.bulletin_id, rec.raw_text, rec.ata_chapter)
            for rec in self.snapshot.bulletins
        }
        retrieval = self.hybrid.fetch_authorized_chunks(query, mask, self.snapshot, chunks)
        pruned = self.pruner.prune_bundle(retrieval, self.snapshot, self.as_of)
        raw_map = {rec.bulletin_id: rec.raw_text for rec in self.snapshot.bulletins}
        sheet = self.synth.synthesize(query, pruned, raw_map, auth_empty_reason=retrieval.empty_reason)
        return mask, pruned, sheet

    def test_valid_qa_transaction_persists_and_passes_all_invariants(self) -> None:
        """Clean QA transaction persists to SQLite WAL and passes all 5 safety invariants."""
        mask, pruned, sheet = self._run_full()
        entry, report, deduped = self.ledger.record_qa("SESS-01", self.snapshot, mask, pruned, sheet)
        self.assertFalse(deduped)
        self.assertTrue(report.passed)
        self.assertTrue(report.zero_unauthorized_leak)
        self.assertTrue(report.zero_superseded_citation)
        self.assertTrue(report.pruning_conserved)
        self.assertTrue(report.epoch_propagated)
        self.assertEqual(entry.cited_doc_ids, ("AD-CUR-2",))
        payload = self.ledger.get_audit_payload(entry.audit_id)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["audit_id"], entry.audit_id)

    def test_detects_unauthorized_citation_leak_invariant_violation(self) -> None:
        """Invariant verifier catches any citation referencing an unauthorized bulletin."""
        mask, pruned, sheet = self._run_full()
        leaked_cite = VerifiedCitation(
            citation_tag="[C9]",
            doc_id="AMM-C919-RESTRICTED",
            revision_no=1,
            aircraft_type="C919",
            ata_chapter="49-10-00",
            chunk_id="AMM-C919-RESTRICTED#c000",
            orig_start=0,
            orig_end=5,
            raw_excerpt="ATA 4",
            normalized_excerpt="ATA 4",
            offset_verified=True,
        )
        bad_sheet = TroubleshootingAnswerSheet(
            **{**sheet.__dict__, "citations": sheet.citations + (leaked_cite,)}
        )
        report = self.ledger.check_invariants(self.snapshot, mask, pruned, bad_sheet)
        self.assertFalse(report.passed)
        self.assertFalse(report.zero_unauthorized_leak)

    def test_detects_superseded_citation_leak_invariant_violation(self) -> None:
        """Invariant verifier catches any citation referencing a superseded bulletin."""
        mask, pruned, sheet = self._run_full()
        old_cite = VerifiedCitation(
            citation_tag="[C8]",
            doc_id="AD-OLD-1",
            revision_no=1,
            aircraft_type="A320",
            ata_chapter="29-11-00",
            chunk_id="AD-OLD-1#c000",
            orig_start=0,
            orig_end=5,
            raw_excerpt="ATA 2",
            normalized_excerpt="ATA 2",
            offset_verified=True,
        )
        bad_sheet = TroubleshootingAnswerSheet(
            **{**sheet.__dict__, "citations": sheet.citations + (old_cite,)}
        )
        report = self.ledger.check_invariants(self.snapshot, mask, pruned, bad_sheet)
        self.assertFalse(report.passed)
        self.assertFalse(report.zero_superseded_citation)

    def test_detects_epoch_and_config_hash_propagation_mismatch(self) -> None:
        """Invariant verifier flags stale snapshot epoch mismatch against downstream artifacts."""
        mask, pruned, sheet = self._run_full()
        newer_snap = self.epoch_service.rotate_acl_edition("ACL-L2", expected_epoch=self.snapshot.epoch)
        report = self.ledger.check_invariants(newer_snap, mask, pruned, sheet)
        self.assertFalse(report.passed)
        self.assertFalse(report.epoch_propagated)

    def test_atomic_json_report_export_and_mechanic_filter(self) -> None:
        """export_compliance_report writes valid atomic JSON with summary and filtered entries."""
        mask, pruned, sheet = self._run_full()
        self.ledger.record_qa("SESS-EXP-1", self.snapshot, mask, pruned, sheet)
        out_file = self.tmp_dir / "reports" / "compliance.json"
        written = self.ledger.export_compliance_report(out_file, mechanic_id="M-L1")
        self.assertTrue(written.is_file())
        parsed = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(parsed["summary"]["total_entries"], 1)
        self.assertEqual(parsed["summary"]["invariant_passed_entries"], 1)
        self.assertEqual(len(parsed["entries"]), 1)
        self.assertEqual(parsed["entries"][0]["mechanic_id"], "M-L1")

    def test_list_entries_filters_by_mechanic_and_summarizes_refusals(self) -> None:
        """Ledger separates mechanic audit queries and counts answered vs refused runs."""
        mask, pruned, sheet = self._run_full()
        self.ledger.record_qa("SESS-A", self.snapshot, mask, pruned, sheet)

        refused_sheet = TroubleshootingAnswerSheet(
            mechanic_id="M-OTHER",
            as_of_utc=self.as_of,
            epoch=self.snapshot.epoch,
            acl_edition=self.snapshot.acl_edition,
            config_hash=self.snapshot.config_hash,
            query_original="q",
            query_rewritten="q",
            status="REFUSED_UNAUTHORIZED",
            refusal_reason="EMPTY_AUTHORIZED_CORPUS:LICENSE_SUSPENDED",
            summary_text="拒答",
            steps=(),
            citations=(),
            pruned_superseded_notice=(),
            all_offsets_verified=True,
        )
        other_mask = self.acl.precheck_single(
            MechanicLicenseProfile(
                mechanic_id="M-OTHER",
                name="他",
                license_categories=("B1.1",),
                type_ratings=("A320",),
                clearance_level=1,
                station_codes=("PEK",),
                suspended=True,
                expiry_utc="2028-12-31T00:00:00Z",
            ),
            self.snapshot,
            self.as_of,
        )
        empty_ret = self.hybrid.fetch_authorized_chunks(
            self.rewriter.rewrite_single("PTU"), other_mask, self.snapshot, {}
        )
        empty_pruned = self.pruner.prune_bundle(empty_ret, self.snapshot, self.as_of)
        self.ledger.record_qa("SESS-B", self.snapshot, other_mask, empty_pruned, refused_sheet)

        self.assertEqual(len(self.ledger.list_audit_entries(mechanic_id="M-L1")), 1)
        self.assertEqual(len(self.ledger.list_audit_entries(mechanic_id="M-OTHER")), 1)
        summary = self.ledger.compliance_summary()
        self.assertEqual(summary.total_entries, 2)
        self.assertEqual(summary.answered_entries, 1)
        self.assertEqual(summary.refused_entries, 1)


if __name__ == "__main__":
    unittest.main()
