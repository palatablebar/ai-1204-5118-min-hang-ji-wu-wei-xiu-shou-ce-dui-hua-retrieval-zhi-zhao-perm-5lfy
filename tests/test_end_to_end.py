"""End-to-end integration tests: CLI, stdlib HTTP server, WAL propagation, and anti-naive proofs."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from aviation_rag_guard.bulletin_epoch_index import BulletinRecord
from aviation_rag_guard.cli import (
    AirworthyRagPipeline,
    main as cli_main,
    run_degraded_scenario,
    run_demo_scenario,
)
from aviation_rag_guard.license_acl_precheck import MechanicLicenseProfile
from aviation_rag_guard.server import create_server


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndAirworthyRag(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_and_degraded_return_valid_json_and_zero_violations(self) -> None:
        """CLI demo and degraded subcommands exit 0, emit valid JSON, and pass all invariants."""
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_out = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_out["wal_journal_mode"], "wal")
        self.assertTrue(demo_out["batch_acl_invariance"])
        self.assertEqual(demo_out["primary_qa"]["status"], "ANSWERED")
        self.assertIn("AD-2026-04-11", demo_out["primary_qa"]["cited_docs"])
        self.assertNotIn("AD-2025-11-04", demo_out["primary_qa"]["cited_docs"])
        self.assertTrue(demo_out["cache_hit_on_repeat"])
        self.assertFalse(demo_out["post_supersede_qa"]["cache_hit_after_epoch_bump"])
        self.assertIn("AD-2026-06-15", demo_out["post_supersede_qa"]["cited_docs"])
        self.assertNotIn("AD-2026-04-11", demo_out["post_supersede_qa"]["cited_docs"])
        self.assertEqual(demo_out["compliance_summary"]["invariant_failed_entries"], 0)

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_out = json.loads(buf_deg.getvalue())
        self.assertTrue(deg_out["stale_epoch_guard_blocked"])
        self.assertTrue(deg_out["window_overlap_guard_blocked"])
        self.assertEqual(deg_out["scenarios"]["expired_license_empty_auth"]["status"], "REFUSED_UNAUTHORIZED")
        self.assertEqual(deg_out["scenarios"]["only_superseded_refusal"]["status"], "REFUSED_ONLY_SUPERSEDED")
        self.assertEqual(deg_out["scenarios"]["dirty_text_and_nan_scores"]["status"], "ANSWERED")
        self.assertTrue(deg_out["scenarios"]["dirty_text_and_nan_scores"]["all_offsets_verified"])

    def test_cli_ask_supersede_and_audit_export_subcommands(self) -> None:
        """CLI ask, supersede-bulletin, and audit-export persist WAL state across commands."""
        db_file = self.tmp_dir / "cli_state.db"
        buf_ask = io.StringIO()
        with redirect_stdout(buf_ask):
            rc = cli_main(
                [
                    "ask",
                    "--db",
                    str(db_file),
                    "--mechanic-id",
                    "MECH-A320-01",
                    "--query",
                    "A320 ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM 复紧力矩是多少？",
                ]
            )
        self.assertEqual(rc, 0)
        ask_payload = json.loads(buf_ask.getvalue())
        current_epoch = ask_payload["epoch"]
        self.assertEqual(ask_payload["answer_sheet"]["status"], "ANSWERED")

        new_ad_path = self.tmp_dir / "new_ad.json"
        new_ad_path.write_text(
            json.dumps(
                {
                    "bulletin_id": "AD-2026-06-20",
                    "doc_family": "A320-ATA29-PTU",
                    "revision_no": 3,
                    "title": "A320 PTU 紧急修订",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK", "PVG"],
                    "status": "ACTIVE",
                    "supersedes_id": "AD-2026-04-11",
                    "effective_from": "2026-06-15T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 紧急修订 AD-2026-06-20：歧管止回阀 3082GM 力矩 28 N·m。",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        buf_sup = io.StringIO()
        with redirect_stdout(buf_sup):
            rc_sup = cli_main(
                [
                    "supersede-bulletin",
                    "--db",
                    str(db_file),
                    "--old-id",
                    "AD-2026-04-11",
                    "--new-json",
                    str(new_ad_path),
                    "--expected-epoch",
                    str(current_epoch),
                ]
            )
        self.assertEqual(rc_sup, 0)
        sup_payload = json.loads(buf_sup.getvalue())
        self.assertEqual(sup_payload["new_epoch"], current_epoch + 1)

        report_out = self.tmp_dir / "exported_audit.json"
        buf_exp = io.StringIO()
        with redirect_stdout(buf_exp):
            rc_exp = cli_main(["audit-export", "--db", str(db_file), "--output", str(report_out)])
        self.assertEqual(rc_exp, 0)
        self.assertTrue(report_out.is_file())

    def test_stdlib_http_server_routes_qa_supersede_and_conflict_codes(self) -> None:
        """ThreadingHTTPServer on port 0 serves healthz, routes, ask, supersede, 409/422, export."""
        db_file = self.tmp_dir / "http.db"
        export_dir = self.tmp_dir / "http_exports"
        httpd = create_server(
            host="127.0.0.1",
            port=0,
            db_path=db_file,
            export_dir=export_dir,
            seed_sample=True,
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            st, health = _http_json(f"{base}/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["journal_mode"], "wal")

            st_r, routes = _http_json(f"{base}/routes")
            self.assertEqual(st_r, 200)
            self.assertGreaterEqual(len(routes["routes"]), 8)

            st_ask, ask_res = _http_json(
                f"{base}/api/ask",
                method="POST",
                payload={
                    "mechanic_id": "MECH-A320-01",
                    "session_id": "HTTP-S1",
                    "turns": [
                        {"role": "user", "text": "A320 ATA 29-11-00 绿系统 PTU 压力开关 4021GM 异常"},
                        {"role": "user", "text": "它可以直接复位吗？那个歧管止回阀复紧力矩要求是多少？"},
                    ],
                },
            )
            self.assertEqual(st_ask, 200)
            self.assertEqual(ask_res["answer_sheet"]["status"], "ANSWERED")
            self.assertTrue(ask_res["invariants"]["passed"])
            epoch_now = ask_res["epoch"]

            # Stale epoch -> HTTP 409 Conflict
            st_409, err_409 = _http_json(
                f"{base}/api/bulletins/supersede",
                method="POST",
                payload={
                    "old_bulletin_id": "AD-2026-04-11",
                    "expected_epoch": epoch_now - 1,
                    "new_bulletin": {
                        "bulletin_id": "AD-STALE-HTTP",
                        "doc_family": "A320-ATA29-PTU",
                        "revision_no": 3,
                        "title": "过期提交",
                        "aircraft_type": "A320",
                        "ata_chapter": "29-11-00",
                        "required_categories": ["B1.1"],
                        "min_clearance": 2,
                        "allowed_stations": ["PEK"],
                        "status": "ACTIVE",
                        "supersedes_id": "AD-2026-04-11",
                        "effective_from": "2026-06-15T00:00:00Z",
                        "effective_until": None,
                        "raw_text": "ATA 29-11-00 过期并发写入。",
                    },
                },
            )
            self.assertEqual(st_409, 409)
            self.assertEqual(err_409["code"], "STALE_EPOCH_CONFLICT")

            # Overlapping active window -> HTTP 422
            st_422, err_422 = _http_json(
                f"{base}/api/bulletins",
                method="POST",
                payload={
                    "expected_epoch": epoch_now,
                    "bulletin": {
                        "bulletin_id": "AD-OVERLAP-HTTP",
                        "doc_family": "A320-ATA29-PTU",
                        "revision_no": 3,
                        "title": "窗口冲突",
                        "aircraft_type": "A320",
                        "ata_chapter": "29-11-00",
                        "required_categories": ["B1.1"],
                        "min_clearance": 2,
                        "allowed_stations": ["PEK"],
                        "status": "ACTIVE",
                        "supersedes_id": None,
                        "effective_from": "2026-05-01T00:00:00Z",
                        "effective_until": None,
                        "raw_text": "ATA 29-11-00 冲突测试。",
                    },
                },
            )
            self.assertEqual(st_422, 422)
            self.assertEqual(err_422["code"], "EFFECTIVE_WINDOW_CONFLICT")

            # Export compliance report atomically
            st_exp, exp_res = _http_json(
                f"{base}/api/audit/export",
                method="POST",
                payload={"filename": "http_report.json"},
            )
            self.assertEqual(st_exp, 200)
            self.assertTrue((export_dir / exp_res["exported_file"]).is_file())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_cross_module_wal_state_propagation_across_five_modules(self) -> None:
        """M3 WAL commit propagates epoch & config_hash to M2, M4 (cache invalidation), M5, M6, M7."""
        db_file = self.tmp_dir / "propagation.db"
        fixed_instant = "2026-06-15T08:00:00Z"
        pipeline = AirworthyRagPipeline(
            db_file,
            initial_acl_edition="ACL-PROP-1",
            clock_fn=lambda: fixed_instant,
        )
        pipeline.seed_bulletins(
            [
                {
                    "bulletin_id": "AD-PROP-V1",
                    "doc_family": "A320-PROP",
                    "revision_no": 1,
                    "title": "版本1",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统歧管止回阀 3082GM 力矩 20 N·m。",
                }
            ],
            acl_edition="ACL-PROP-1",
        )
        mech = MechanicLicenseProfile(
            mechanic_id="M-PROP",
            name="周工",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-12-31T00:00:00Z",
        )
        q_turns = [{"role": "user", "text": "A320 ATA 29-11-00 绿系统歧管止回阀 3082GM 力矩是多少？"}]
        r1 = pipeline.ask(mech, q_turns, session_id="P1")
        r2 = pipeline.ask(mech, q_turns, session_id="P2")
        self.assertTrue(r2["retrieval"]["cache_hit"])
        self.assertEqual([c["doc_id"] for c in r1["answer_sheet"]["citations"]], ["AD-PROP-V1"])

        # Supersede V1 -> V2 in M3 WAL
        snap = pipeline.epoch_service.get_snapshot()
        pipeline.epoch_service.supersede_revision(
            old_bulletin_id="AD-PROP-V1",
            new_record=BulletinRecord.from_dict(
                {
                    "bulletin_id": "AD-PROP-V2",
                    "doc_family": "A320-PROP",
                    "revision_no": 2,
                    "title": "版本2",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": "AD-PROP-V1",
                    "effective_from": "2026-06-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 绿系统歧管止回阀 3082GM 最新修订力矩 25 N·m。",
                }
            ),
            expected_epoch=snap.epoch,
        )
        r3 = pipeline.ask(mech, q_turns, session_id="P3")
        self.assertFalse(r3["retrieval"]["cache_hit"])
        self.assertGreater(r3["epoch"], r1["epoch"])
        self.assertNotEqual(r3["config_hash"], r1["config_hash"])
        self.assertEqual([c["doc_id"] for c in r3["answer_sheet"]["citations"]], ["AD-PROP-V2"])
        self.assertIn("AD-PROP-V1", r3["pruned_bundle"]["superseded_doc_ids"])
        self.assertTrue(r3["invariants"]["passed"])

    def test_anti_naive_counterexample_pre_acl_and_prune_beat_naive_topk(self) -> None:
        """Anti-naive proof: naive top-1 keyword match would leak restricted or superseded ADs."""
        db_file = self.tmp_dir / "anti_naive.db"
        anti_naive_instant = "2026-06-15T08:00:00Z"
        pipeline = AirworthyRagPipeline(
            db_file,
            initial_acl_edition="ACL-AN-1",
            clock_fn=lambda: anti_naive_instant,
        )
        pipeline.seed_bulletins(
            [
                {
                    "bulletin_id": "AD-OBSOLETE-EXACT",
                    "doc_family": "A320-ANTI",
                    "revision_no": 1,
                    "title": "废止高词频旧通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "SUPERSEDED",
                    "supersedes_id": None,
                    "effective_from": "2024-01-01T00:00:00Z",
                    "effective_until": "2025-12-31T00:00:00Z",
                    "raw_text": "ATA 29-11-00 止回阀 3082GM 止回阀 3082GM 止回阀 3082GM 旧规程仅复位。",
                },
                {
                    "bulletin_id": "AD-SECRET-EXACT",
                    "doc_family": "C919-SECRET",
                    "revision_no": 1,
                    "title": "涉密高词频通告",
                    "aircraft_type": "C919",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B2"],
                    "min_clearance": 4,
                    "allowed_stations": ["PVG"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 止回阀 3082GM 止回阀 3082GM C919 涉密四级高密级方案。",
                },
                {
                    "bulletin_id": "AD-VALID-CONCISE",
                    "doc_family": "A320-ANTI",
                    "revision_no": 2,
                    "title": "现行简洁有效通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": "AD-OBSOLETE-EXACT",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 现行规程：止回阀 3082GM 必须拆检并按 24 N·m 复紧。",
                },
            ],
            acl_edition="ACL-AN-1",
        )
        mech = MechanicLicenseProfile(
            mechanic_id="M-AN",
            name="赵工",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-12-31T00:00:00Z",
        )
        res = pipeline.ask(
            mech,
            [{"role": "user", "text": "ATA 29-11-00 止回阀 3082GM 如何处置？"}],
            session_id="ANTI-NAIVE",
        )
        cited = [c["doc_id"] for c in res["answer_sheet"]["citations"]]
        self.assertEqual(cited, ["AD-VALID-CONCISE"])
        self.assertNotIn("AD-SECRET-EXACT", res["auth_mask"]["allowed_doc_ids"])
        self.assertIn("AD-OBSOLETE-EXACT", res["pruned_bundle"]["superseded_doc_ids"])
        self.assertTrue(res["invariants"]["passed"])

    def test_run_demo_and_degraded_helpers_directly(self) -> None:
        """Direct helper invocation supports custom DB and export paths cleanly."""
        demo = run_demo_scenario(
            db_path=self.tmp_dir / "direct_demo.db",
            export_path=self.tmp_dir / "direct_report.json",
        )
        self.assertGreater(demo["report_exported_bytes"], 100)
        degraded = run_degraded_scenario(db_path=self.tmp_dir / "direct_degraded.db")
        self.assertEqual(degraded["compliance_summary"]["invariant_failed_entries"], 0)


if __name__ == "__main__":
    unittest.main()
