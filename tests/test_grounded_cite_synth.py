"""Unit tests for M6 grounded_cite_synth (offset citation verification and refusal modes)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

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


class TestGroundedCiteSynth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManualWalStore(Path(self._tmp.name) / "synth.db")
        self.epoch_service = BulletinEpochService(self.store, initial_acl_edition="ACL-S1")
        self.rewriter = TroubleshootRewriterService()
        self.acl = LicenseAclPrecheckService()
        self.hybrid = ManualHybridFetchService()
        self.pruner = SupersededDocPruneService()
        self.synth = GroundedCiteSynthService({"max_citations_per_answer": 2})
        self.as_of = "2026-06-15T08:30:00Z"

        self.dirty_raw = (
            "\ufeffＡＴＡ　２９－１１－００\r\n"
            "\u200b现行修订通告：处理绿系统 PTU 告警时，必须拆检歧管止回阀 3082GM 并按　24 N·m　复紧。\r\n"
        )
        self.snapshot = self.epoch_service.bootstrap_corpus(
            [
                {
                    "bulletin_id": "AD-DIRTY-ACTIVE",
                    "doc_family": "A320-HYD",
                    "revision_no": 2,
                    "title": "含脏字符现行通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": self.dirty_raw,
                },
                {
                    "bulletin_id": "AD-OLD-ONLY",
                    "doc_family": "A320-FUEL",
                    "revision_no": 1,
                    "title": "仅废止燃油通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "28-21-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "SUPERSEDED",
                    "supersedes_id": None,
                    "effective_from": "2024-01-01T00:00:00Z",
                    "effective_until": "2025-12-01T00:00:00Z",
                    "raw_text": "ATA 28-21-00 已废止燃油增压泵检查周期 500 飞行小时。",
                },
            ],
            acl_edition="ACL-S1",
        )
        self.mechanic = MechanicLicenseProfile(
            mechanic_id="M-S1",
            name="王工",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-12-31T00:00:00Z",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_pipeline_to_synth(self, mechanic, query_text: str, raw_override: dict | None = None):
        query = self.rewriter.rewrite_single(query_text)
        mask = self.acl.precheck_single(mechanic, self.snapshot, self.as_of)
        chunks = {
            rec.bulletin_id: self.rewriter.segment_manual(rec.bulletin_id, rec.raw_text, rec.ata_chapter)
            for rec in self.snapshot.bulletins
        }
        retrieval = self.hybrid.fetch_authorized_chunks(query, mask, self.snapshot, chunks)
        pruned = self.pruner.prune_bundle(retrieval, self.snapshot, self.as_of)
        raw_map = raw_override if raw_override is not None else {
            rec.bulletin_id: rec.raw_text for rec in self.snapshot.bulletins
        }
        return self.synth.synthesize(query, pruned, raw_map, auth_empty_reason=retrieval.empty_reason), raw_map

    def test_synthesized_citations_match_dirty_raw_text_offsets_verbatim(self) -> None:
        """Synthesized citations slice dirty BOM/CRLF/fullwidth raw text with exact offsets."""
        sheet, raw_map = self._run_pipeline_to_synth(
            self.mechanic, "A320 ATA 29-11-00 歧管止回阀 3082GM 复紧力矩"
        )
        self.assertEqual(sheet.status, "ANSWERED")
        self.assertTrue(sheet.all_offsets_verified)
        self.assertGreaterEqual(len(sheet.citations), 1)
        for cite in sheet.citations:
            self.assertEqual(raw_map[cite.doc_id][cite.orig_start : cite.orig_end], cite.raw_excerpt)
        ok, errs = self.synth.verify_sheet(sheet, raw_map)
        self.assertTrue(ok)
        self.assertEqual(errs, [])

    def test_refuses_explicitly_when_mechanic_unauthorized(self) -> None:
        """Suspended mechanic receives REFUSED_UNAUTHORIZED with zero steps and zero citations."""
        suspended = MechanicLicenseProfile(
            mechanic_id="M-SUSP",
            name="停飞",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=3,
            station_codes=("PEK",),
            suspended=True,
            expiry_utc="2028-12-31T00:00:00Z",
        )
        sheet, _ = self._run_pipeline_to_synth(suspended, "A320 ATA 29-11-00 歧管止回阀")
        self.assertEqual(sheet.status, "REFUSED_UNAUTHORIZED")
        self.assertEqual(sheet.steps, ())
        self.assertEqual(sheet.citations, ())

    def test_refuses_explicitly_when_only_superseded_bulletins_match(self) -> None:
        """Query hitting only a superseded bulletin emits REFUSED_ONLY_SUPERSEDED with zero cites."""
        sheet, _ = self._run_pipeline_to_synth(
            self.mechanic, "A320 ATA 28-21-00 燃油增压泵检查周期"
        )
        self.assertEqual(sheet.status, "REFUSED_ONLY_SUPERSEDED")
        self.assertEqual(sheet.citations, ())
        self.assertEqual(sheet.steps, ())
        self.assertGreaterEqual(len(sheet.pruned_superseded_notice), 1)

    def test_tampered_raw_text_causes_citation_rejection(self) -> None:
        """When raw text no longer matches chunk offsets, strict offset verification rejects citation."""
        sheet, _ = self._run_pipeline_to_synth(
            self.mechanic,
            "A320 ATA 29-11-00 歧管止回阀 3082GM",
            raw_override={"AD-DIRTY-ACTIVE": "被篡改的完全不同文本内容。"},
        )
        self.assertEqual(sheet.status, "REFUSED_NO_VALID_EVIDENCE")
        self.assertEqual(sheet.citations, ())

    def test_verify_sheet_detects_corrupted_citation_offset_and_missing_tag(self) -> None:
        """verify_sheet independently catches bad offsets and ungrounded ANSWERED sheets."""
        bad_cite = VerifiedCitation(
            citation_tag="[C1]",
            doc_id="AD-DIRTY-ACTIVE",
            revision_no=2,
            aircraft_type="A320",
            ata_chapter="29-11-00",
            chunk_id="AD-DIRTY-ACTIVE#c000",
            orig_start=0,
            orig_end=5,
            raw_excerpt="WRONG",
            normalized_excerpt="WRONG",
            offset_verified=False,
        )
        bad_sheet = TroubleshootingAnswerSheet(
            mechanic_id="M-S1",
            as_of_utc=self.as_of,
            epoch=self.snapshot.epoch,
            acl_edition=self.snapshot.acl_edition,
            config_hash=self.snapshot.config_hash,
            query_original="q",
            query_rewritten="q",
            status="ANSWERED",
            refusal_reason=None,
            summary_text="bad",
            steps=(),
            citations=(bad_cite,),
            pruned_superseded_notice=(),
            all_offsets_verified=False,
        )
        ok, errs = self.synth.verify_sheet(bad_sheet, {"AD-DIRTY-ACTIVE": self.dirty_raw})
        self.assertFalse(ok)
        self.assertTrue(any("offset mismatch" in err for err in errs))

    def test_verify_offset_rejects_negative_and_out_of_bounds_ranges(self) -> None:
        """verify_offset safely rejects negative, empty, or out-of-range character slices."""
        self.assertFalse(self.synth.verify_offset("hello", -1, 3, "hel"))
        self.assertFalse(self.synth.verify_offset("hello", 3, 3, ""))
        self.assertFalse(self.synth.verify_offset("hello", 0, 99, "hello"))
        self.assertTrue(self.synth.verify_offset("hello", 1, 4, "ell"))


if __name__ == "__main__":
    unittest.main()
