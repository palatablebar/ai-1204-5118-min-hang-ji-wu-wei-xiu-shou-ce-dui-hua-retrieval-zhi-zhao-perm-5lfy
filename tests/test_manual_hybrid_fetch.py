"""Unit tests for M4 manual_hybrid_fetch."""

from __future__ import annotations

import math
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
from aviation_rag_guard.troubleshoot_rewriter import TroubleshootRewriterService


class TestManualHybridFetch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManualWalStore(Path(self._tmp.name) / "hybrid.db")
        self.epoch_service = BulletinEpochService(self.store, initial_acl_edition="ACL-H1")
        self.rewriter = TroubleshootRewriterService()
        self.acl = LicenseAclPrecheckService()
        self.hybrid = ManualHybridFetchService({"rrf_k": 60, "top_k": 5})
        self.as_of = "2026-06-15T08:30:00Z"

        self.snapshot = self.epoch_service.bootstrap_corpus(
            [
                {
                    "bulletin_id": "AD-A320-29-NEW",
                    "doc_family": "A320-HYD",
                    "revision_no": 2,
                    "title": "A320 绿系统 PTU 歧管止回阀通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-04-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统 PTU 异常高频作动，必须拆检歧管止回阀 3082GM，力矩 24 N·m。",
                },
                {
                    "bulletin_id": "AMM-A320-24-IDG",
                    "doc_family": "A320-IDG",
                    "revision_no": 1,
                    "title": "A320 IDG 滑油超温",
                    "aircraft_type": "A320",
                    "ata_chapter": "24-22-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 24-22-00 IDG 滑油温度告警超过 185 摄氏度需检查冷却器。",
                },
                {
                    "bulletin_id": "AMM-C919-SECRET",
                    "doc_family": "C919-APU",
                    "revision_no": 1,
                    "title": "C919 涉密手册",
                    "aircraft_type": "C919",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 4,
                    "allowed_stations": ["PVG"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 C919 涉密绿系统 PTU 歧管止回阀 3082GM 高密级参数。",
                },
            ],
            acl_edition="ACL-H1",
        )
        self.mechanic = MechanicLicenseProfile(
            mechanic_id="M-A320",
            name="张工",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-12-31T00:00:00Z",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _chunks(self, snapshot) -> dict:
        return {
            rec.bulletin_id: self.rewriter.segment_manual(rec.bulletin_id, rec.raw_text, rec.ata_chapter)
            for rec in snapshot.bulletins
        }

    def test_nan_inf_and_constant_score_numerical_stability(self) -> None:
        """NaN/Inf dense overrides and constant/extreme scores remain finite and stable."""
        query = self.rewriter.rewrite_single("A320 ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM")
        mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        res = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=mask,
            snapshot=self.snapshot,
            chunks_by_doc=self._chunks(self.snapshot),
            dense_score_overrides={
                "AD-A320-29-NEW": float("nan"),
                "AMM-A320-24-IDG": float("inf"),
            },
        )
        self.assertGreaterEqual(res.sanitized_nonfinite_count, 2)
        self.assertGreaterEqual(len(res.hits), 1)
        for hit in res.hits:
            self.assertTrue(math.isfinite(hit.rrf_score))
            self.assertTrue(math.isfinite(hit.softmax_prob))
            self.assertTrue(math.isfinite(hit.dense_raw))
        self.assertEqual(self.hybrid.normalize_scores([5.0, 5.0, 5.0]), [1.0, 1.0, 1.0])
        probs = self.hybrid.compute_probabilities([1e8, 1e8, 0.0])
        self.assertAlmostEqual(sum(probs), 1.0, places=6)

    def test_empty_authorized_set_and_empty_query_return_safely(self) -> None:
        """Empty authorized mask returns structured empty result without unauthorized fallback."""
        expired = MechanicLicenseProfile(
            mechanic_id="M-EXP",
            name="过期",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2025-01-01T00:00:00Z",
        )
        query = self.rewriter.rewrite_single("A320 ATA 29-11-00 绿系统 PTU")
        empty_mask = self.acl.precheck_single(expired, self.snapshot, self.as_of)
        res = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=empty_mask,
            snapshot=self.snapshot,
            chunks_by_doc=self._chunks(self.snapshot),
        )
        self.assertEqual(res.hits, ())
        self.assertEqual(res.scanned_doc_count, 0)
        self.assertTrue((res.empty_reason or "").startswith("EMPTY_AUTHORIZED_CORPUS"))

        valid_mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        empty_query = self.rewriter.rewrite_single("   ")
        res_empty_q = self.hybrid.fetch_authorized_chunks(
            query=empty_query,
            auth_mask=valid_mask,
            snapshot=self.snapshot,
            chunks_by_doc=self._chunks(self.snapshot),
        )
        self.assertEqual(res_empty_q.empty_reason, "EMPTY_QUERY_TOKENS")

    def test_rrf_scale_invariance_and_epoch_cache_invalidation(self) -> None:
        """Huge dense spike cannot drown rank-1 BM25, and epoch change invalidates cache."""
        query = self.rewriter.rewrite_single("A320 ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM")
        mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        chunks = self._chunks(self.snapshot)

        # Even with a massive dense score on unrelated IDG doc, BM25 rank-1 + ATA boost keeps PTU #1
        res_spike = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=mask,
            snapshot=self.snapshot,
            chunks_by_doc=chunks,
            dense_score_overrides={"AMM-A320-24-IDG": 999999.0, "AD-A320-29-NEW": 0.1},
        )
        self.assertEqual(res_spike.hits[0].doc_id, "AD-A320-29-NEW")
        self.assertFalse(res_spike.cache_hit)

        # Second identical call hits cache
        res_cached = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=mask,
            snapshot=self.snapshot,
            chunks_by_doc=chunks,
            dense_score_overrides={"AMM-A320-24-IDG": 999999.0, "AD-A320-29-NEW": 0.1},
        )
        self.assertTrue(res_cached.cache_hit)

        # Rotating ACL edition in M3 changes epoch & config_hash -> invalidates M4 cache
        new_snap = self.epoch_service.rotate_acl_edition("ACL-H2", expected_epoch=self.snapshot.epoch)
        new_mask = self.acl.precheck_single(self.mechanic, new_snap, self.as_of)
        res_after = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=new_mask,
            snapshot=new_snap,
            chunks_by_doc=self._chunks(new_snap),
        )
        self.assertFalse(res_after.cache_hit)
        self.assertGreaterEqual(self.hybrid.get_cache_stats().epoch_invalidations, 1)

    def test_pre_retrieval_excludes_unauthorized_documents_completely(self) -> None:
        """Unauthorized C919 document is never scanned or returned despite exact keyword overlap."""
        query = self.rewriter.rewrite_single("ATA 29-11-00 C919 涉密绿系统 PTU 歧管止回阀 3082GM")
        mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        res = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=mask,
            snapshot=self.snapshot,
            chunks_by_doc=self._chunks(self.snapshot),
        )
        returned_ids = {hit.doc_id for hit in res.hits}
        self.assertNotIn("AMM-C919-SECRET", returned_ids)
        self.assertEqual(res.scanned_doc_count, 2)

    def test_stale_mask_epoch_mismatch_raises(self) -> None:
        """Passing an ACL mask from an outdated epoch raises ValueError immediately."""
        query = self.rewriter.rewrite_single("A320 PTU")
        old_mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        newer_snap = self.epoch_service.rotate_acl_edition("ACL-H3", expected_epoch=self.snapshot.epoch)
        with self.assertRaises(ValueError):
            self.hybrid.fetch_authorized_chunks(
                query=query,
                auth_mask=old_mask,
                snapshot=newer_snap,
                chunks_by_doc=self._chunks(newer_snap),
            )

    def test_ata_chapter_boost_elevates_exact_ata_hit(self) -> None:
        """Exact ATA match receives positive ata_boost and ranks above non-matching chapters."""
        query = self.rewriter.rewrite_single("ATA 29-11-00 绿系统 PTU")
        mask = self.acl.precheck_single(self.mechanic, self.snapshot, self.as_of)
        res = self.hybrid.fetch_authorized_chunks(
            query=query,
            auth_mask=mask,
            snapshot=self.snapshot,
            chunks_by_doc=self._chunks(self.snapshot),
        )
        self.assertEqual(res.hits[0].doc_id, "AD-A320-29-NEW")
        self.assertGreater(res.hits[0].ata_boost, 0.0)


if __name__ == "__main__":
    unittest.main()
