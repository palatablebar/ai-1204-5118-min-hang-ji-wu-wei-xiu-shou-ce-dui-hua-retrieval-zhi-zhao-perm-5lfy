"""Integration tests for the dual query-caliber pipeline (live troubleshooting vs historical replay)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from aviation_rag_guard.cli import AirworthyRagPipeline
from aviation_rag_guard.license_acl_precheck import MechanicLicenseProfile
from aviation_rag_guard.query_caliber import (
    CALIBER_HISTORICAL_AUDIT,
    CALIBER_LIVE_TROUBLESHOOT,
    QueryCaliberError,
)
from aviation_rag_guard.server import create_server


def _http_json(url: str, method: str = "POST", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class _CaliberFixture:
    """Builds a two-revision family so live vs historical semantics can be compared."""

    MECH = MechanicLicenseProfile(
        mechanic_id="M-CAL",
        name="口径测试工程师",
        license_categories=("B1.1",),
        type_ratings=("A320",),
        clearance_level=2,
        station_codes=("PEK",),
        suspended=False,
        expiry_utc="2028-12-31T00:00:00Z",
    )
    QUERY = [{"role": "user", "text": "A320 ATA 29-11-00 绿系统歧管止回阀 3082GM 力矩是多少？"}]

    @staticmethod
    def seed(pipeline: AirworthyRagPipeline) -> None:
        pipeline.seed_bulletins(
            [
                {
                    "bulletin_id": "AD-CAL-R1",
                    "doc_family": "A320-CAL-PTU",
                    "revision_no": 1,
                    "title": "旧版口径通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "SUPERSEDED",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": "2026-06-01T00:00:00Z",
                    "raw_text": "ATA 29-11-00 绿系统歧管止回阀 3082GM 旧版规程，复紧力矩 18 N·m。",
                },
                {
                    "bulletin_id": "AD-CAL-R2",
                    "doc_family": "A320-CAL-PTU",
                    "revision_no": 2,
                    "title": "现行口径通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": "AD-CAL-R1",
                    "effective_from": "2026-06-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统歧管止回阀 3082GM 现行规程，复紧力矩 24 N·m。",
                },
                {
                    "bulletin_id": "AD-CAL-FUTURE",
                    "doc_family": "A320-CAL-FUTURE",
                    "revision_no": 1,
                    "title": "未来生效通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 1,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-10-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统歧管止回阀 3082GM 未来生效力矩 30 N·m。",
                },
            ],
            acl_edition="ACL-CAL-1",
        )


class TestDualCaliberPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        # Wall clock sits after both revisions; historical replay points inside R1's window.
        self.now = "2026-08-01T08:00:00Z"
        self.pipeline = AirworthyRagPipeline(
            self.tmp_dir / "caliber.db",
            initial_acl_edition="ACL-CAL-1",
            clock_fn=lambda: self.now,
        )
        _CaliberFixture.seed(self.pipeline)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_live_caliber_cites_only_current_active_and_refuses_sealed_revision(self) -> None:
        result = self.pipeline.ask(
            _CaliberFixture.MECH, _CaliberFixture.QUERY, session_id="LIVE-1"
        )
        self.assertEqual(result["query_caliber"], CALIBER_LIVE_TROUBLESHOOT)
        cited = [c["doc_id"] for c in result["answer_sheet"]["citations"]]
        self.assertIn("AD-CAL-R2", cited)
        self.assertNotIn("AD-CAL-R1", cited)
        self.assertNotIn("AD-CAL-FUTURE", cited)
        self.assertIn("AD-CAL-R1", result["pruned_bundle"]["superseded_doc_ids"])
        self.assertIn("AD-CAL-FUTURE", result["pruned_bundle"]["superseded_doc_ids"])
        self.assertTrue(result["invariants"]["passed"])
        self.assertTrue(result["invariants"]["zero_superseded_citation"])

    def test_live_caliber_cannot_bypass_with_historical_as_of(self) -> None:
        with self.assertRaises(QueryCaliberError) as ctx:
            self.pipeline.ask(
                _CaliberFixture.MECH,
                _CaliberFixture.QUERY,
                as_of_utc="2026-03-01T00:00:00Z",
                session_id="LIVE-BYPASS",
            )
        self.assertEqual(ctx.exception.code, "HISTORICAL_BYPASS_FORBIDDEN")
        # No ledger row must be written for a rejected request.
        self.assertEqual(self.pipeline.ledger_service.compliance_summary().total_entries, 0)

    def test_historical_replay_recalls_governing_revision_inside_original_window(self) -> None:
        result = self.pipeline.replay_historical(
            _CaliberFixture.MECH,
            _CaliberFixture.QUERY,
            as_of_utc="2026-03-15T10:00:00Z",
            session_id="HIST-1",
        )
        self.assertEqual(result["query_caliber"], CALIBER_HISTORICAL_AUDIT)
        self.assertEqual(result["answer_sheet"]["status"], "ANSWERED")
        cited = [c["doc_id"] for c in result["answer_sheet"]["citations"]]
        self.assertIn("AD-CAL-R1", cited)
        self.assertNotIn("AD-CAL-R2", cited)
        # The future revision (effective 2026-10-01) must never leak into the replay evidence.
        self.assertNotIn("AD-CAL-FUTURE", cited)
        self.assertIn("AD-CAL-R2", result["pruned_bundle"]["superseded_doc_ids"])
        self.assertIn("AD-CAL-FUTURE", result["pruned_bundle"]["superseded_doc_ids"])
        governing = result["answer_sheet"]["historical_governing_doc_ids"]
        self.assertIn("AD-CAL-R1", governing)
        self.assertTrue(result["invariants"]["passed"])
        # Every historical citation is offset-verified against the sealed raw text.
        self.assertTrue(result["answer_sheet"]["all_offsets_verified"])

    def test_historical_replay_at_r2_window_recalls_r2_not_r1(self) -> None:
        result = self.pipeline.replay_historical(
            _CaliberFixture.MECH,
            _CaliberFixture.QUERY,
            as_of_utc="2026-07-01T10:00:00Z",
            session_id="HIST-2",
        )
        cited = [c["doc_id"] for c in result["answer_sheet"]["citations"]]
        self.assertIn("AD-CAL-R2", cited)
        self.assertNotIn("AD-CAL-R1", cited)

    def test_historical_replay_without_governing_revision_refuses_explicitly(self) -> None:
        # Replay before any bulletin became effective -> no governing revision in window.
        result = self.pipeline.replay_historical(
            _CaliberFixture.MECH,
            _CaliberFixture.QUERY,
            as_of_utc="2025-12-31T00:00:00Z",
            session_id="HIST-EMPTY",
        )
        self.assertEqual(
            result["answer_sheet"]["status"],
            "REFUSED_HISTORICAL_NO_GOVERNING_REVISION",
        )
        self.assertEqual(
            result["answer_sheet"]["refusal_reason"],
            "NO_GOVERNING_REVISION_INSIDE_ORIGINAL_WINDOW",
        )

    def test_replay_rerun_is_deduplicated_and_never_occupies_a_second_ledger_row(self) -> None:
        first = self.pipeline.replay_historical(
            _CaliberFixture.MECH,
            _CaliberFixture.QUERY,
            as_of_utc="2026-03-15T10:00:00Z",
            session_id="HIST-DEDUP",
        )
        second = self.pipeline.replay_historical(
            _CaliberFixture.MECH,
            _CaliberFixture.QUERY,
            as_of_utc="2026-03-15T10:00:00Z",
            session_id="HIST-DEDUP",
        )
        self.assertFalse(first["deduplicated_replay"])
        self.assertTrue(second["deduplicated_replay"])
        self.assertEqual(first["idempotency_key"], second["idempotency_key"])
        self.assertEqual(first["audit_id"], second["audit_id"])
        entries = self.pipeline.ledger_service.list_audit_entries(
            query_caliber=CALIBER_HISTORICAL_AUDIT
        )
        self.assertEqual(len(entries), 1)
        summary = self.pipeline.ledger_service.compliance_summary()
        self.assertEqual(summary.deduplicated_replays, 1)
        self.assertEqual(summary.historical_audit_entries, 1)
        events = self.pipeline.ledger_service.list_replay_events()
        kinds = {e["event_kind"] for e in events if e["idempotency_key"] == first["idempotency_key"]}
        self.assertEqual(kinds, {"FIRST_OCCURRENCE", "DEDUPLICATED_REPLAY"})

    def test_live_and_historical_calibers_keep_separate_ledger_rows(self) -> None:
        live = self.pipeline.ask(_CaliberFixture.MECH, _CaliberFixture.QUERY, session_id="SEP-LIVE")
        hist = self.pipeline.replay_historical(
            _CaliberFixture.MECH,
            _CaliberFixture.QUERY,
            as_of_utc="2026-03-15T10:00:00Z",
            session_id="SEP-HIST",
        )
        self.assertNotEqual(live["idempotency_key"], hist["idempotency_key"])
        summary = self.pipeline.ledger_service.compliance_summary()
        self.assertEqual(summary.live_troubleshoot_entries, 1)
        self.assertEqual(summary.historical_audit_entries, 1)
        self.assertEqual(summary.total_entries, 2)
        live_entries = self.pipeline.ledger_service.list_audit_entries(
            query_caliber=CALIBER_LIVE_TROUBLESHOOT
        )
        hist_entries = self.pipeline.ledger_service.list_audit_entries(
            query_caliber=CALIBER_HISTORICAL_AUDIT
        )
        self.assertEqual(len(live_entries), 1)
        self.assertEqual(len(hist_entries), 1)


class TestDualCaliberHttpEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.httpd = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.tmp_dir / "http_caliber.db",
            export_dir=self.tmp_dir / "exports",
            seed_sample=True,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def test_ask_endpoint_live_caliber_blocks_historical_as_of_with_403(self) -> None:
        status, body = _http_json(
            f"{self.base}/api/ask",
            payload={
                "mechanic_id": "MECH-A320-01",
                "session_id": "HTTP-LIVE",
                "query": "A320 ATA 29-11-00 PTU 力矩",
                "as_of_utc": "2026-05-01T00:00:00Z",
            },
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "HISTORICAL_BYPASS_FORBIDDEN")

    def test_replay_endpoint_requires_explicit_as_of(self) -> None:
        status, body = _http_json(
            f"{self.base}/api/audit/replay",
            payload={
                "mechanic_id": "MECH-A320-01",
                "session_id": "HTTP-REPLAY",
                "query": "A320 ATA 29-11-00 PTU 力矩",
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "HISTORICAL_AS_OF_REQUIRED")

    def test_replay_endpoint_returns_governing_revision_and_deduplicates_reruns(self) -> None:
        payload = {
            "mechanic_id": "MECH-A320-01",
            "session_id": "HTTP-REPLAY-OK",
            "query": "A320 ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM 复紧力矩是多少？",
            "as_of_utc": "2026-05-20T09:00:00Z",
        }
        status, first = _http_json(f"{self.base}/api/audit/replay", payload=payload)
        self.assertEqual(status, 200)
        self.assertEqual(first["query_caliber"], CALIBER_HISTORICAL_AUDIT)
        cited = [c["doc_id"] for c in first["answer_sheet"]["citations"]]
        self.assertIn("AD-2026-04-11", cited)
        self.assertNotIn("AD-2025-11-04", cited)
        self.assertTrue(first["invariants"]["passed"])

        status2, second = _http_json(f"{self.base}/api/audit/replay", payload=payload)
        self.assertEqual(status2, 200)
        self.assertTrue(second["deduplicated_replay"])
        self.assertEqual(second["audit_id"], first["audit_id"])


if __name__ == "__main__":
    unittest.main()
