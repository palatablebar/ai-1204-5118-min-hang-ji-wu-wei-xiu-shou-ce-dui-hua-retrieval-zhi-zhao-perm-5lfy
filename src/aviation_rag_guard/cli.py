"""Command-line interface and 7-module pipeline orchestrator for aviation_rag_guard."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from aviation_rag_guard.airworthy_qa_ledger import AirworthyQaLedgerService
from aviation_rag_guard.bulletin_epoch_index import (
    BulletinEpochService,
    BulletinRecord,
    EffectiveWindowConflictError,
    StaleEpochConflictError,
)
from aviation_rag_guard.core.manual_wal_db import (
    ManualWalStore,
    load_policy_config,
)
from aviation_rag_guard.grounded_cite_synth import GroundedCiteSynthService
from aviation_rag_guard.license_acl_precheck import (
    BatchAclRequestItem,
    LicenseAclPrecheckService,
    MechanicLicenseProfile,
)
from aviation_rag_guard.manual_hybrid_fetch import ManualHybridFetchService
from aviation_rag_guard.query_caliber import (
    CALIBER_HISTORICAL_AUDIT,
    CALIBER_LIVE_TROUBLESHOOT,
    QueryCaliberError,
    build_idempotency_key,
    describe_caliber_policy,
    validate_caliber_request,
)
from aviation_rag_guard.superseded_doc_prune import SupersededDocPruneService
from aviation_rag_guard.troubleshoot_rewriter import (
    DialogueTurn,
    ManualChunkSpan,
    TroubleshootRewriterService,
)


def project_root_dir() -> Path:
    return Path(__file__).resolve().parents[2]


def default_policy_path() -> Path:
    env_val = os.environ.get("AVIATION_RAG_POLICY_PATH")
    if env_val:
        return Path(env_val)
    return project_root_dir() / "configs" / "airworthy_rag_policy.json"


def default_sample_path(filename: str) -> Path:
    return project_root_dir() / "sample_data" / filename


class AirworthyRagPipeline:
    """Coordinates M1..M7 strictly through public service and contract boundaries."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        initial_acl_edition: str = "ACL-2026-Q2-01",
        clock_fn=None,
    ) -> None:
        self.policy = load_policy_config(policy_path or default_policy_path())
        self.store = ManualWalStore(db_path)
        self.clock_fn = clock_fn
        self.rewriter = TroubleshootRewriterService(self.policy.get("chunking"))
        self.acl_service = LicenseAclPrecheckService(self.policy.get("acl"))
        self.epoch_service = BulletinEpochService(
            store=self.store,
            policy_config=self.policy,
            initial_acl_edition=initial_acl_edition,
        )
        self.hybrid_service = ManualHybridFetchService(self.policy.get("retrieval"))
        self.prune_service = SupersededDocPruneService(self.policy.get("pruning"))
        self.synth_service = GroundedCiteSynthService(self.policy.get("synthesis"))
        self.ledger_service = AirworthyQaLedgerService(self.store)
        self._chunk_cache_hash: str | None = None
        self._chunks_by_doc: dict[str, list[ManualChunkSpan]] = {}

    def _wall_clock_now(self) -> str:
        from aviation_rag_guard.core.manual_wal_db import utc_now_iso

        return self.clock_fn() if self.clock_fn is not None else utc_now_iso()

    def _build_chunks_for_snapshot(
        self,
        bulletins: Sequence[BulletinRecord],
        config_hash: str,
    ) -> dict[str, list[ManualChunkSpan]]:
        if self._chunk_cache_hash == config_hash and self._chunks_by_doc:
            return self._chunks_by_doc
        rebuilt: dict[str, list[ManualChunkSpan]] = {}
        for rec in bulletins:
            rebuilt[rec.bulletin_id] = self.rewriter.segment_manual(
                doc_id=rec.bulletin_id,
                raw_text=rec.raw_text,
                default_ata=rec.ata_chapter,
            )
        self._chunks_by_doc = rebuilt
        self._chunk_cache_hash = config_hash
        return rebuilt

    def seed_bulletins(
        self,
        records: Sequence[BulletinRecord | dict[str, Any]],
        acl_edition: str | None = None,
    ) -> dict[str, Any]:
        snapshot = self.epoch_service.bootstrap_corpus(records, acl_edition=acl_edition)
        return snapshot.to_summary_dict()

    def _execute_pipeline(
        self,
        *,
        caliber: str,
        mechanic: MechanicLicenseProfile | dict[str, Any],
        turns: Sequence[DialogueTurn | dict[str, Any]],
        as_of_utc: str,
        session_id: str,
        top_k: int | None,
        dense_score_overrides: Mapping[str, Any] | None,
        idempotency_key: str | None,
        clock_anchor: str,
        explicit_as_of: bool,
    ) -> dict[str, Any]:
        mech = (
            mechanic
            if isinstance(mechanic, MechanicLicenseProfile)
            else MechanicLicenseProfile.from_dict(mechanic)
        )
        snapshot = self.epoch_service.get_snapshot()
        rewritten = self.rewriter.rewrite_dialogue(turns)
        auth_mask = self.acl_service.precheck_single(mech, snapshot, as_of_utc)
        chunks_by_doc = self._build_chunks_for_snapshot(snapshot.bulletins, snapshot.config_hash)
        retrieval = self.hybrid_service.fetch_authorized_chunks(
            query=rewritten,
            auth_mask=auth_mask,
            snapshot=snapshot,
            chunks_by_doc=chunks_by_doc,
            top_k=top_k,
            dense_score_overrides=dense_score_overrides,
        )
        pruned = self.prune_service.prune_bundle(
            retrieval, snapshot, as_of_utc, query_caliber=caliber
        )
        raw_by_doc = {rec.bulletin_id: rec.raw_text for rec in snapshot.bulletins}
        sheet = self.synth_service.synthesize(
            query=rewritten,
            pruned_bundle=pruned,
            raw_text_by_doc=raw_by_doc,
            auth_empty_reason=retrieval.empty_reason,
        )
        derived_key = build_idempotency_key(
            caliber=caliber,
            mechanic_id=sheet.mechanic_id,
            session_id=session_id,
            as_of_utc=as_of_utc,
            query_rewritten=rewritten.rewritten_query,
            epoch=snapshot.epoch,
            config_hash=snapshot.config_hash,
            client_key=idempotency_key,
        )
        audit_entry, invariants, deduped = self.ledger_service.record_qa(
            session_id=session_id,
            snapshot=snapshot,
            auth_mask=auth_mask,
            pruned_bundle=pruned,
            answer_sheet=sheet,
            idempotency_key=derived_key,
        )
        return {
            "query_caliber": caliber,
            "caliber_policy": describe_caliber_policy(caliber),
            "clock_anchor": clock_anchor,
            "explicit_as_of": explicit_as_of,
            "idempotency_key": derived_key,
            "deduplicated_replay": deduped,
            "audit_id": audit_entry.audit_id,
            "epoch": snapshot.epoch,
            "acl_edition": snapshot.acl_edition,
            "config_hash": snapshot.config_hash,
            "rewritten_query": rewritten.to_dict(),
            "auth_mask": auth_mask.to_dict(),
            "retrieval": retrieval.to_dict(),
            "pruned_bundle": pruned.to_dict(),
            "answer_sheet": sheet.to_dict(),
            "invariants": invariants.to_dict(),
            "cache_stats": self.hybrid_service.get_cache_stats().to_dict(),
        }

    def ask(
        self,
        mechanic: MechanicLicenseProfile | dict[str, Any],
        turns: Sequence[DialogueTurn | dict[str, Any]],
        as_of_utc: str | None = None,
        session_id: str = "SESS-CLI",
        top_k: int | None = None,
        dense_score_overrides: Mapping[str, Any] | None = None,
        query_caliber: str = CALIBER_LIVE_TROUBLESHOOT,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Run a caliber-guarded QA transaction.

        LIVE_TROUBLESHOOT (default): the query instant is the wall-clock now and an explicit
        ``as_of_utc`` is rejected to prevent historical bypass of the on-site interception line.
        HISTORICAL_AUDIT: requires an explicit historical ``as_of_utc`` and recalls only the
        governing revision inside its original effective window.
        """
        normalized = str(query_caliber or CALIBER_LIVE_TROUBLESHOOT).strip().upper()
        clock_anchor = self._wall_clock_now()
        resolved_as_of = validate_caliber_request(
            caliber=normalized,
            explicit_as_of_utc=as_of_utc,
            now_utc=clock_anchor,
        )
        explicit = bool(as_of_utc and str(as_of_utc).strip())
        return self._execute_pipeline(
            caliber=normalized,
            mechanic=mechanic,
            turns=turns,
            as_of_utc=resolved_as_of,
            session_id=session_id,
            top_k=top_k,
            dense_score_overrides=dense_score_overrides,
            idempotency_key=idempotency_key,
            clock_anchor=clock_anchor,
            explicit_as_of=explicit,
        )

    def replay_historical(
        self,
        mechanic: MechanicLicenseProfile | dict[str, Any],
        turns: Sequence[DialogueTurn | dict[str, Any]],
        as_of_utc: str,
        session_id: str = "SESS-REPLAY",
        top_k: int | None = None,
        dense_score_overrides: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Dedicated sealed historical audit replay entry (mandatory explicit as_of_utc)."""
        clock_anchor = self._wall_clock_now()
        resolved_as_of = validate_caliber_request(
            caliber=CALIBER_HISTORICAL_AUDIT,
            explicit_as_of_utc=as_of_utc,
            now_utc=clock_anchor,
        )
        return self._execute_pipeline(
            caliber=CALIBER_HISTORICAL_AUDIT,
            mechanic=mechanic,
            turns=turns,
            as_of_utc=resolved_as_of,
            session_id=session_id,
            top_k=top_k,
            dense_score_overrides=dense_score_overrides,
            idempotency_key=idempotency_key,
            clock_anchor=clock_anchor,
            explicit_as_of=True,
        )


def run_demo_scenario(db_path: Path | None = None, export_path: Path | None = None) -> dict[str, Any]:
    """Execute standard end-to-end civil aviation QA, ACL precheck, and live AD supersede."""
    corpus = json.loads(default_sample_path("airworthy_manuals_corpus.json").read_text(encoding="utf-8"))
    as_of_utc = str(corpus["as_of_utc"])
    mechanics = {item["mechanic_id"]: MechanicLicenseProfile.from_dict(item) for item in corpus["mechanics"]}

    with tempfile.TemporaryDirectory(prefix="avrag_demo_") as tmp_dir:
        active_db = db_path or (Path(tmp_dir) / "demo_airworthy.db")
        report_file = export_path or (Path(tmp_dir) / "demo_compliance_report.json")
        # Pin the wall clock so the live troubleshooting caliber evaluates against a deterministic
        # instant inside the sample corpus effective windows.
        fixed_clock = lambda: as_of_utc  # noqa: E731
        pipeline = AirworthyRagPipeline(
            active_db, initial_acl_edition=str(corpus["acl_edition"]), clock_fn=fixed_clock
        )
        pipeline.seed_bulletins(corpus["bulletins"], acl_edition=str(corpus["acl_edition"]))

        demo_conv = corpus["demo_conversation"]
        primary_qa = pipeline.ask(
            mechanic=mechanics[demo_conv["mechanic_id"]],
            turns=demo_conv["turns"],
            session_id=str(demo_conv["session_id"]),
        )
        cached_repeat = pipeline.ask(
            mechanic=mechanics[demo_conv["mechanic_id"]],
            turns=demo_conv["turns"],
            session_id=f"{demo_conv['session_id']}-CACHE",
        )
        trainee_qa = pipeline.ask(
            mechanic=mechanics["MECH-TRAINEE-04"],
            turns=[{"role": "user", "text": "C919 ATA 49-10-00 APU 引气活门怎么排故？"}],
            session_id="SESS-TRAINEE-DENIED",
        )

        # Verify batch vs. single ACL invariance across all four mechanics
        snap_before = pipeline.epoch_service.get_snapshot()
        batch_items = [
            BatchAclRequestItem(request_id=f"REQ-{idx}", mechanic=prof, as_of_utc=as_of_utc)
            for idx, prof in enumerate(mechanics.values(), start=1)
        ]
        batch_invariant = pipeline.acl_service.verify_batch_invariance(batch_items, snap_before)

        # Supersede AD-2026-04-11 with AD-2026-06-15 to demonstrate WAL epoch + cache invalidation
        replacement_ad = BulletinRecord.from_dict(
            {
                "bulletin_id": "AD-2026-06-15",
                "doc_family": "A320-ATA29-PTU",
                "revision_no": 3,
                "title": "A320 绿系统 PTU 歧管止回阀加严复紧适航通告",
                "aircraft_type": "A320",
                "ata_chapter": "29-11-00",
                "required_categories": ["B1.1"],
                "min_clearance": 2,
                "allowed_stations": ["PEK", "PVG", "CAN"],
                "status": "ACTIVE",
                "supersedes_id": "AD-2026-04-11",
                "effective_from": "2026-06-15T00:00:00Z",
                "effective_until": None,
                "raw_text": "ATA 29-11-00 最新紧急适航通告 AD-2026-06-15：取代 AD-2026-04-11。处理 A320 绿系统 PTU 高频作动告警时，必须拆检歧管止回阀 3082GM 并更换双道密封圈，最终复紧力矩提升至 26 N·m 后完成双压力校验。",
            }
        )
        commit_res = pipeline.epoch_service.supersede_revision(
            old_bulletin_id="AD-2026-04-11",
            new_record=replacement_ad,
            expected_epoch=snap_before.epoch,
            close_at_utc="2026-06-15T00:00:00Z",
        )
        post_supersede_qa = pipeline.ask(
            mechanic=mechanics[demo_conv["mechanic_id"]],
            turns=demo_conv["turns"],
            session_id="SESS-A320-POST-SUPERSEDE",
        )

        # Historical audit replay: after the supersede, replay an instant inside the original
        # window of the sealed AD-2026-04-11. The governing revision must be recalled while the
        # later AD-2026-06-15 (effective 2026-06-15) must not leak into a pre-2026-06-15 replay.
        historical_replay = pipeline.replay_historical(
            mechanic=mechanics[demo_conv["mechanic_id"]],
            turns=demo_conv["turns"],
            as_of_utc="2026-05-20T09:00:00Z",
            session_id="SESS-A320-HISTORICAL-REPLAY",
        )
        # Re-running the identical replay must be deduplicated: no second ledger row.
        historical_replay_rerun = pipeline.replay_historical(
            mechanic=mechanics[demo_conv["mechanic_id"]],
            turns=demo_conv["turns"],
            as_of_utc="2026-05-20T09:00:00Z",
            session_id="SESS-A320-HISTORICAL-REPLAY",
        )

        # Live caliber must refuse an explicit historical as_of (no bypass via time travel).
        live_bypass_blocked = False
        try:
            pipeline.ask(
                mechanic=mechanics[demo_conv["mechanic_id"]],
                turns=demo_conv["turns"],
                as_of_utc="2026-05-20T09:00:00Z",
                session_id="SESS-LIVE-BYPASS-ATTEMPT",
            )
        except QueryCaliberError as exc:
            live_bypass_blocked = exc.code == "HISTORICAL_BYPASS_FORBIDDEN"

        exported_path = pipeline.ledger_service.export_compliance_report(report_file)
        summary = pipeline.ledger_service.compliance_summary()
        return {
            "mode": "demo",
            "wal_journal_mode": pipeline.store.journal_mode(),
            "batch_acl_invariance": batch_invariant,
            "primary_qa": {
                "audit_id": primary_qa["audit_id"],
                "query_caliber": primary_qa["query_caliber"],
                "epoch": primary_qa["epoch"],
                "status": primary_qa["answer_sheet"]["status"],
                "cited_docs": [c["doc_id"] for c in primary_qa["answer_sheet"]["citations"]],
                "pruned_docs": primary_qa["pruned_bundle"]["superseded_doc_ids"],
                "invariants": primary_qa["invariants"],
            },
            "cache_hit_on_repeat": cached_repeat["retrieval"]["cache_hit"],
            "trainee_cross_aircraft_qa": {
                "audit_id": trainee_qa["audit_id"],
                "status": trainee_qa["answer_sheet"]["status"],
                "authorized_docs": trainee_qa["auth_mask"]["allowed_doc_ids"],
                "cited_docs": [c["doc_id"] for c in trainee_qa["answer_sheet"]["citations"]],
                "invariants": trainee_qa["invariants"],
            },
            "supersede_commit": commit_res.to_dict(),
            "post_supersede_qa": {
                "audit_id": post_supersede_qa["audit_id"],
                "epoch": post_supersede_qa["epoch"],
                "cache_hit_after_epoch_bump": post_supersede_qa["retrieval"]["cache_hit"],
                "cache_invalidations": post_supersede_qa["cache_stats"]["epoch_invalidations"],
                "status": post_supersede_qa["answer_sheet"]["status"],
                "cited_docs": [c["doc_id"] for c in post_supersede_qa["answer_sheet"]["citations"]],
                "pruned_docs": post_supersede_qa["pruned_bundle"]["superseded_doc_ids"],
                "invariants": post_supersede_qa["invariants"],
            },
            "historical_replay": {
                "audit_id": historical_replay["audit_id"],
                "query_caliber": historical_replay["query_caliber"],
                "idempotency_key": historical_replay["idempotency_key"],
                "status": historical_replay["answer_sheet"]["status"],
                "cited_docs": [c["doc_id"] for c in historical_replay["answer_sheet"]["citations"]],
                "historical_governing_docs": historical_replay["answer_sheet"][
                    "historical_governing_doc_ids"
                ],
                "pruned_docs": historical_replay["pruned_bundle"]["superseded_doc_ids"],
                "invariants": historical_replay["invariants"],
            },
            "historical_replay_rerun": {
                "audit_id": historical_replay_rerun["audit_id"],
                "same_audit_id": historical_replay_rerun["audit_id"]
                == historical_replay["audit_id"],
                "deduplicated_replay": historical_replay_rerun["deduplicated_replay"],
                "idempotency_key": historical_replay_rerun["idempotency_key"],
            },
            "live_historical_bypass_blocked": live_bypass_blocked,
            "compliance_summary": summary.to_dict(),
            "replay_events": pipeline.ledger_service.list_replay_events(),
            "report_exported_bytes": exported_path.stat().st_size,
        }


def run_degraded_scenario(db_path: Path | None = None) -> dict[str, Any]:
    """Exercise dirty text, NaN/Inf dense scores, empty ACL, stale epoch, and window conflict."""
    cases = json.loads(default_sample_path("degraded_maintenance_cases.json").read_text(encoding="utf-8"))
    as_of_utc = str(cases["as_of_utc"])
    mechanics = {item["mechanic_id"]: MechanicLicenseProfile.from_dict(item) for item in cases["mechanics"]}

    with tempfile.TemporaryDirectory(prefix="avrag_degraded_") as tmp_dir:
        active_db = db_path or (Path(tmp_dir) / "degraded_airworthy.db")
        fixed_clock = lambda: as_of_utc  # noqa: E731
        pipeline = AirworthyRagPipeline(
            active_db, initial_acl_edition=str(cases["acl_edition"]), clock_fn=fixed_clock
        )
        pipeline.seed_bulletins(cases["dirty_bulletins"], acl_edition=str(cases["acl_edition"]))

        scenario_outputs: dict[str, Any] = {}
        for scenario in cases["scenarios"]:
            name = str(scenario["name"])
            mech = mechanics[str(scenario["mechanic_id"])]
            overrides = cases["corrupted_dense_scores"] if name == "dirty_text_and_nan_scores" else None
            outcome = pipeline.ask(
                mechanic=mech,
                turns=[{"role": "user", "text": str(scenario["query"])}],
                session_id=f"DEGRADED-{name}",
                dense_score_overrides=overrides,
            )
            scenario_outputs[name] = {
                "status": outcome["answer_sheet"]["status"],
                "refusal_reason": outcome["answer_sheet"]["refusal_reason"],
                "empty_reason": outcome["retrieval"]["empty_reason"],
                "sanitized_nonfinite_count": outcome["retrieval"]["sanitized_nonfinite_count"],
                "cited_docs": [c["doc_id"] for c in outcome["answer_sheet"]["citations"]],
                "pruned_docs": outcome["pruned_bundle"]["superseded_doc_ids"],
                "all_offsets_verified": outcome["answer_sheet"]["all_offsets_verified"],
                "invariants": outcome["invariants"],
            }

        snap = pipeline.epoch_service.get_snapshot()
        stale_blocked = False
        try:
            pipeline.epoch_service.rotate_acl_edition("ACL-STALE", expected_epoch=max(0, snap.epoch - 1))
        except StaleEpochConflictError:
            stale_blocked = True

        window_conflict_blocked = False
        try:
            overlap_rec = BulletinRecord.from_dict(
                {
                    "bulletin_id": "AD-OVERLAP-BAD",
                    "doc_family": "A320-DIRTY-HYD",
                    "revision_no": 3,
                    "title": "重叠生效窗口冲突测试通告",
                    "aircraft_type": "A320",
                    "ata_chapter": "29-11-00",
                    "required_categories": ["B1.1"],
                    "min_clearance": 2,
                    "allowed_stations": ["PEK"],
                    "status": "ACTIVE",
                    "supersedes_id": None,
                    "effective_from": "2026-02-01T00:00:00Z",
                    "effective_until": None,
                    "raw_text": "ATA 29-11-00 冲突测试正文。",
                }
            )
            pipeline.epoch_service.commit_bulletin(overlap_rec, expected_epoch=snap.epoch)
        except EffectiveWindowConflictError:
            window_conflict_blocked = True

        return {
            "mode": "degraded",
            "scenarios": scenario_outputs,
            "stale_epoch_guard_blocked": stale_blocked,
            "window_overlap_guard_blocked": window_conflict_blocked,
            "compliance_summary": pipeline.ledger_service.compliance_summary().to_dict(),
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aviation-rag-guard",
        description="Civil aviation maintenance manual conversational RAG with license ACL & epoch invalidation.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end standard demonstration and print JSON.")
    p_demo.add_argument("--db", type=Path, default=None, help="Optional SQLite WAL database path.")
    p_demo.add_argument("--export", type=Path, default=None, help="Optional compliance JSON export path.")

    p_deg = sub.add_parser("degraded", help="Run dirty/degraded stress scenarios and print JSON.")
    p_deg.add_argument("--db", type=Path, default=None, help="Optional SQLite WAL database path.")

    p_ask = sub.add_parser("ask", help="Run a single live troubleshooting question for a sample mechanic.")
    p_ask.add_argument("--db", type=Path, required=False, default=None, help="SQLite WAL path.")
    p_ask.add_argument("--mechanic-id", default="MECH-A320-01", help="Mechanic ID from sample corpus.")
    p_ask.add_argument("--query", required=True, help="Troubleshooting question text.")
    p_ask.add_argument(
        "--as-of",
        default=None,
        help="Optional explicit instant; rejected for the live caliber (use 'replay' for history).",
    )
    p_ask.add_argument(
        "--caliber",
        choices=(CALIBER_LIVE_TROUBLESHOOT, CALIBER_HISTORICAL_AUDIT),
        default=CALIBER_LIVE_TROUBLESHOOT,
        help="Query caliber: live troubleshooting (default) or historical audit replay.",
    )
    p_ask.add_argument("--idempotency-key", default=None, help="Optional client idempotency key.")

    p_replay = sub.add_parser(
        "replay", help="Historical audit replay sealed to an explicit as-of instant."
    )
    p_replay.add_argument("--db", type=Path, required=True, help="SQLite WAL database path.")
    p_replay.add_argument("--mechanic-id", required=True, help="Mechanic ID from sample corpus.")
    p_replay.add_argument("--query", required=True, help="Replay question text.")
    p_replay.add_argument("--as-of", required=True, help="Historical replay instant (ISO-8601 UTC).")
    p_replay.add_argument("--session-id", default="SESS-CLI-REPLAY", help="Logical replay session id.")
    p_replay.add_argument("--idempotency-key", default=None, help="Optional client idempotency key.")

    p_sup = sub.add_parser("supersede-bulletin", help="Commit a new bulletin superseding an older one.")
    p_sup.add_argument("--db", type=Path, required=True, help="SQLite WAL database path.")
    p_sup.add_argument("--old-id", required=True, help="Existing bulletin_id to supersede.")
    p_sup.add_argument("--new-json", type=Path, required=True, help="JSON file describing replacement bulletin.")
    p_sup.add_argument("--expected-epoch", type=int, required=True, help="Optimistic-lock expected epoch.")
    p_sup.add_argument("--close-at", default=None, help="Optional UTC close timestamp for old bulletin.")

    p_exp = sub.add_parser("audit-export", help="Atomically export QA compliance report from WAL ledger.")
    p_exp.add_argument("--db", type=Path, required=True, help="SQLite WAL database path.")
    p_exp.add_argument("--output", type=Path, required=True, help="Output JSON report path.")
    p_exp.add_argument("--mechanic-id", default=None, help="Optional mechanic filter.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        payload = run_demo_scenario(db_path=args.db, export_path=args.export)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        payload = run_degraded_scenario(db_path=args.db)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ask":
        corpus = json.loads(default_sample_path("airworthy_manuals_corpus.json").read_text(encoding="utf-8"))
        mechanics = {item["mechanic_id"]: MechanicLicenseProfile.from_dict(item) for item in corpus["mechanics"]}
        if args.mechanic_id not in mechanics:
            print(json.dumps({"error": f"Unknown mechanic_id: {args.mechanic_id}"}, ensure_ascii=False))
            return 2
        with tempfile.TemporaryDirectory(prefix="avrag_ask_") as tmp_dir:
            db_path = args.db or (Path(tmp_dir) / "ask_airworthy.db")
            # Live caliber must run on wall-clock time; pin the demo clock only when the corpus
            # default instant is implied and no explicit as_of is supplied.
            clock = (lambda: str(corpus["as_of_utc"])) if args.as_of is None else None
            pipeline = AirworthyRagPipeline(
                db_path, initial_acl_edition=str(corpus["acl_edition"]), clock_fn=clock
            )
            if not pipeline.epoch_service.get_snapshot().bulletins:
                pipeline.seed_bulletins(corpus["bulletins"], acl_edition=str(corpus["acl_edition"]))
            try:
                if args.caliber == CALIBER_HISTORICAL_AUDIT:
                    result = pipeline.replay_historical(
                        mechanic=mechanics[args.mechanic_id],
                        turns=[{"role": "user", "text": args.query}],
                        as_of_utc=args.as_of,
                        session_id="SESS-CLI-ASK-HIST",
                        idempotency_key=args.idempotency_key,
                    )
                else:
                    result = pipeline.ask(
                        mechanic=mechanics[args.mechanic_id],
                        turns=[{"role": "user", "text": args.query}],
                        as_of_utc=args.as_of,
                        session_id="SESS-CLI-ASK",
                        idempotency_key=args.idempotency_key,
                    )
            except QueryCaliberError as exc:
                print(json.dumps({"error": exc.detail, "code": exc.code}, ensure_ascii=False))
                return 1
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

    if args.command == "replay":
        corpus = json.loads(default_sample_path("airworthy_manuals_corpus.json").read_text(encoding="utf-8"))
        mechanics = {item["mechanic_id"]: MechanicLicenseProfile.from_dict(item) for item in corpus["mechanics"]}
        if args.mechanic_id not in mechanics:
            print(json.dumps({"error": f"Unknown mechanic_id: {args.mechanic_id}"}, ensure_ascii=False))
            return 2
        pipeline = AirworthyRagPipeline(args.db, initial_acl_edition=str(corpus["acl_edition"]))
        if not pipeline.epoch_service.get_snapshot().bulletins:
            pipeline.seed_bulletins(corpus["bulletins"], acl_edition=str(corpus["acl_edition"]))
        try:
            result = pipeline.replay_historical(
                mechanic=mechanics[args.mechanic_id],
                turns=[{"role": "user", "text": args.query}],
                as_of_utc=args.as_of,
                session_id=args.session_id,
                idempotency_key=args.idempotency_key,
            )
        except QueryCaliberError as exc:
            print(json.dumps({"error": exc.detail, "code": exc.code}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "supersede-bulletin":
        new_data = json.loads(args.new_json.read_text(encoding="utf-8"))
        pipeline = AirworthyRagPipeline(args.db)
        try:
            commit_res = pipeline.epoch_service.supersede_revision(
                old_bulletin_id=args.old_id,
                new_record=new_data,
                expected_epoch=args.expected_epoch,
                close_at_utc=args.close_at,
            )
        except (StaleEpochConflictError, EffectiveWindowConflictError, KeyError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(commit_res.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "audit-export":
        pipeline = AirworthyRagPipeline(args.db)
        out = pipeline.ledger_service.export_compliance_report(
            output_path=args.output,
            mechanic_id=args.mechanic_id,
        )
        print(json.dumps({"exported_path": str(out), "bytes": out.stat().st_size}, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
