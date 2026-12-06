"""Unit tests for M5 superseded_doc_prune (query-time obsolescence and window pruning)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aviation_rag_guard.bulletin_epoch_index import BulletinEpochService
from aviation_rag_guard.core.manual_wal_db import ManualWalStore
from aviation_rag_guard.license_acl_precheck import (
    LicenseAclPrecheckService,
    MechanicLicenseProfile,
)
from aviation_rag_guard.manual_hybrid_fetch import ManualHybridFetchService
from aviation_rag_guard.superseded_doc_prune import SupersededDocPruneService
from aviation_rag_guard.troubleshoot_rewriter import TroubleshootRewriterService


class TestSupersededDocPrune(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManualWalStore(Path(self._tmp.name) / "prune.db")
        self.epoch_service = BulletinEpochService(self.store, initial_acl_edition="ACL-P1")
        self.rewriter = TroubleshootRewriterService()
        self.acl = LicenseAclPrecheckService()
        self.hybrid = ManualHybridFetchService({"top_k": 10})
        self.pruner = SupersededDocPruneService()
        self.mechanic = MechanicLicenseProfile(
            mechanic_id="M-P1",
            name="李工",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=3,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-12-31T00:00:00Z",
        )
        self.snapshot = self.epoch_service.bootstrap_corpus(
            [
                {
                    "bulletin_id": "AD-PTU-R1",
                    "doc_family": "A320-PTU",
                    "revision_no": 1,
                    "title": "旧版 R1",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "SUPERSEDED",
                    "supersedes_id": None,
                    "effective_from": "2025-01-01T00:00:00Z",
                    "effective_until": "2026-01-01T00:00:00Z",
                    "raw_text": "ATA 29-11-00 绿系统 PTU 压力开关 4021GM 旧版 R1 仅需复位。",
                },
                {
                    "bulletin_id": "AD-PTU-R2",
                    "doc_family": "A320-PTU",
                    "revision_no": 2,
                    "title": "过渡版 R2",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "SUPERSEDED",
                    "supersedes_id": "AD-PTU-R1",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": "2026-05-01T00:00:00Z",
                    "raw_text": "ATA 29-11-00 绿系统 PTU 压力开关 4021GM 过渡版 R2。",
                },
                {
                    "bulletin_id": "AD-PTU-R3",
                    "doc_family": "A320-PTU",
                    "revision_no": 3,
                    "title": "现行版 R3",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": "AD-PTU-R2",
                    "effective_from": "2026-05-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统 PTU 压力开关 4021GM 现行版 R3 强制拆检。",
                },
                {
                    "bulletin_id": "AD-FUTURE-R1",
                    "doc_family": "A320-FUTURE",
                    "revision_no": 1,
                    "title": "未来生效通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-09-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统 PTU 压力开关 4021GM 未来生效规则。",
                },
                {
                    "bulletin_id": "AD-DRAFT-R1",
                    "doc_family": "A320-DRAFT",
                    "revision_no": 1,
                    "title": "草稿通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "DRAFT",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统 PTU 压力开关 4021GM 内部草稿。",
                },
                {
                    "bulletin_id": "AD-REVOKED-R1",
                    "doc_family": "A320-REVOKED",
                    "revision_no": 1,
                    "title": "已撤销通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "REVOKED",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统 PTU 压力开关 4021GM 已撤销条目。",
                },
            ],
            acl_edition="ACL-P1",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_retrieval(self, as_of_utc: str):
        query = self.rewriter.rewrite_single("A320 ATA 29-11-00 绿系统 PTU 压力开关 4021GM")
        mask = self.acl.precheck_single(self.mechanic, self.snapshot, as_of_utc)
        chunks = {
            rec.bulletin_id: self.rewriter.segment_manual(rec.bulletin_id, rec.raw_text, rec.ata_chapter)
            for rec in self.snapshot.bulletins
        }
        return self.hybrid.fetch_authorized_chunks(query, mask, self.snapshot, chunks, top_k=10)

    def test_prunes_superseded_draft_revoked_and_future_leaving_only_active(self) -> None:
        """Only AD-PTU-R3 survives pruning; superseded, draft, revoked, and future docs are dropped."""
        as_of = "2026-06-15T08:30:00Z"
        retrieval = self._run_retrieval(as_of)
        bundle = self.pruner.prune_bundle(retrieval, self.snapshot, as_of)
        self.assertEqual([item.doc_id for item in bundle.retained], ["AD-PTU-R3"])
        pruned_ids = {item.doc_id for item in bundle.pruned}
        self.assertIn("AD-PTU-R1", pruned_ids)
        self.assertIn("AD-PTU-R2", pruned_ids)
        self.assertIn("AD-DRAFT-R1", pruned_ids)
        self.assertIn("AD-REVOKED-R1", pruned_ids)
        self.assertIn("AD-FUTURE-R1", pruned_ids)
        self.assertTrue(bundle.accounting_conserved)
        self.assertEqual(len(bundle.retained) + len(bundle.pruned), bundle.input_count)

    def test_transitive_multihop_supersede_resolves_latest_active_replacement(self) -> None:
        """R1 -> R2 -> R3 transitive chain resolves AD-PTU-R1 replacement directly to AD-PTU-R3."""
        rep = self.pruner.resolve_latest_replacement("AD-PTU-R1", self.snapshot, "2026-06-15T08:30:00Z")
        self.assertEqual(rep, "AD-PTU-R3")

    def test_future_bulletin_activates_after_effective_from_boundary(self) -> None:
        """AD-FUTURE-R1 is pruned before 2026-09-01 and retained at or after 2026-09-01."""
        rec = self.snapshot.by_id()["AD-FUTURE-R1"]
        before_ok, before_code, _ = self.pruner.is_bulletin_effective(
            rec, self.snapshot, "2026-08-31T23:59:59Z"
        )
        self.assertFalse(before_ok)
        self.assertEqual(before_code, "NOT_YET_EFFECTIVE")

        at_ok, at_code, _ = self.pruner.is_bulletin_effective(
            rec, self.snapshot, "2026-09-01T00:00:00Z"
        )
        self.assertTrue(at_ok)
        self.assertEqual(at_code, "ACTIVE_EFFECTIVE")

    def test_half_open_effective_until_boundary_expires_exact_end_instant(self) -> None:
        """Half-open [effective_from, effective_until) treats exact effective_until as expired."""
        c1 = self.epoch_service.commit_bulletin(
            {
                "bulletin_id": "AD-TEMP-WIN",
                "doc_family": "A320-TEMP",
                "revision_no": 1,
                "title": "限时通告",
                "aircraft_type": "A320",
                "ata_chapter": "29-11-00",
                "required_categories": ["B1.1"],
                "min_clearance": 1,
                "allowed_stations": ["PEK"],
                "status": "ACTIVE",
                "supersedes_id": None,
                "effective_from": "2026-06-01T00:00:00Z",
                "effective_until": "2026-06-15T00:00:00Z",
                "raw_text": "ATA 29-11-00 限时临时措施。",
            },
            expected_epoch=self.snapshot.epoch,
        )
        rec = c1.snapshot.by_id()["AD-TEMP-WIN"]
        ok_at_end, code_at_end, _ = self.pruner.is_bulletin_effective(
            rec, c1.snapshot, "2026-06-15T00:00:00Z"
        )
        self.assertFalse(ok_at_end)
        self.assertEqual(code_at_end, "EXPIRED_EFFECTIVE_WINDOW")

    def test_epoch_mismatch_between_retrieval_and_snapshot_raises(self) -> None:
        """Pruning rejects retrieval results produced under a stale WAL epoch."""
        as_of = "2026-06-15T08:30:00Z"
        retrieval = self._run_retrieval(as_of)
        newer_snap = self.epoch_service.rotate_acl_edition("ACL-P2", expected_epoch=self.snapshot.epoch)
        with self.assertRaises(ValueError):
            self.pruner.prune_bundle(retrieval, newer_snap, as_of)

    def test_list_obsolete_doc_ids_reports_all_non_effective_bulletins(self) -> None:
        """list_obsolete_doc_ids enumerates every superseded, draft, revoked, and future doc."""
        obsolete = set(self.pruner.list_obsolete_doc_ids(self.snapshot, "2026-06-15T08:30:00Z"))
        self.assertEqual(
            obsolete,
            {"AD-PTU-R1", "AD-PTU-R2", "AD-FUTURE-R1", "AD-DRAFT-R1", "AD-REVOKED-R1"},
        )


if __name__ == "__main__":
    unittest.main()
