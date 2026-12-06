"""Pure Python stdlib ThreadingHTTPServer exposing M1..M7 diagnostics and QA endpoints."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

from aviation_rag_guard.bulletin_epoch_index import (
    EffectiveWindowConflictError,
    StaleEpochConflictError,
)
from aviation_rag_guard.cli import AirworthyRagPipeline, default_policy_path, default_sample_path
from aviation_rag_guard.license_acl_precheck import BatchAclRequestItem, MechanicLicenseProfile
from aviation_rag_guard.query_caliber import (
    CALIBER_LIVE_TROUBLESHOOT,
    VALID_QUERY_CALIBERS,
    QueryCaliberError,
)

ROUTES_TABLE: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, WAL mode, active epoch and config hash"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "GET", "path": "/api/epoch", "summary": "Inspect WAL bulletin epoch snapshot and recent events"},
    {"method": "GET", "path": "/api/audit", "summary": "Inspect compliance summary and QA audit ledger"},
    {"method": "POST", "path": "/api/rewrite", "summary": "M1 multi-turn troubleshooting coreference rewrite"},
    {"method": "POST", "path": "/api/acl/precheck", "summary": "M2 single or batch license ACL pre-filtering"},
    {"method": "POST", "path": "/api/bulletins", "summary": "M3 optimistic-lock bulletin revision commit"},
    {"method": "POST", "path": "/api/bulletins/supersede", "summary": "M3 atomic bulletin supersede transition"},
    {"method": "POST", "path": "/api/ask", "summary": "Full M1..M7 live troubleshooting QA pipeline (wall-clock pinned)"},
    {"method": "POST", "path": "/api/audit/replay", "summary": "Sealed historical audit replay at an explicit as_of instant"},
    {"method": "POST", "path": "/api/audit/export", "summary": "M7 atomic JSON compliance report export"},
]


class AviationRagHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to an initialized AirworthyRagPipeline instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: AirworthyRagPipeline,
        export_dir: Path,
        mechanics_registry: dict[str, MechanicLicenseProfile],
    ) -> None:
        self.pipeline = pipeline
        self.export_dir = export_dir
        self.mechanics_registry = dict(mechanics_registry)
        super().__init__(server_address, AviationRagRequestHandler)


class AviationRagRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler routing requests to M1..M7 services."""

    server: AviationRagHttpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > 5 * 1024 * 1024:
            raise ValueError("Request payload size out of bounds")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _resolve_mechanic(self, body: dict[str, Any]) -> MechanicLicenseProfile:
        if isinstance(body.get("mechanic"), dict):
            return MechanicLicenseProfile.from_dict(body["mechanic"])
        mech_id = str(body.get("mechanic_id", "")).strip()
        if mech_id and mech_id in self.server.mechanics_registry:
            return self.server.mechanics_registry[mech_id]
        raise KeyError(f"Unknown or missing mechanic profile: {mech_id or '<empty>'}")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/healthz":
            snap = self.server.pipeline.epoch_service.get_snapshot()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "journal_mode": self.server.pipeline.store.journal_mode(),
                    "epoch": snap.epoch,
                    "acl_edition": snap.acl_edition,
                    "config_hash": snap.config_hash,
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTES_TABLE})
            return

        if path == "/api/epoch":
            snap = self.server.pipeline.epoch_service.get_snapshot()
            events = self.server.pipeline.epoch_service.list_recent_events(limit=20)
            self._send_json(
                HTTPStatus.OK,
                {
                    "snapshot": snap.to_summary_dict(),
                    "bulletins": [b.to_dict() for b in snap.bulletins],
                    "recent_events": [e.to_dict() for e in events],
                },
            )
            return

        if path == "/api/audit":
            mech_filter = params.get("mechanic_id", [None])[0]
            caliber_filter = params.get("query_caliber", [None])[0]
            if caliber_filter is not None and caliber_filter not in VALID_QUERY_CALIBERS:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": f"query_caliber must be one of {list(VALID_QUERY_CALIBERS)}",
                        "code": "INVALID_QUERY_CALIBER",
                    },
                )
                return
            limit = int(params.get("limit", ["50"])[0])
            entries = self.server.pipeline.ledger_service.list_audit_entries(
                mechanic_id=mech_filter,
                limit=limit,
                query_caliber=caliber_filter,
            )
            summary = self.server.pipeline.ledger_service.compliance_summary()
            self._send_json(
                HTTPStatus.OK,
                {
                    "summary": summary.to_dict(),
                    "replay_events": self.server.pipeline.ledger_service.list_replay_events(),
                    "entries": [item.to_dict() for item in entries],
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Malformed JSON request: {exc}"})
            return

        try:
            if path == "/api/rewrite":
                turns = body.get("turns")
                if not isinstance(turns, list):
                    raise ValueError("'turns' must be a list of dialogue turns")
                rewritten = self.server.pipeline.rewriter.rewrite_dialogue(turns)
                self._send_json(HTTPStatus.OK, rewritten.to_dict())
                return

            if path == "/api/acl/precheck":
                snap = self.server.pipeline.epoch_service.get_snapshot()
                as_of_utc = str(body.get("as_of_utc", "2026-06-15T08:30:00Z"))
                if isinstance(body.get("batch"), list):
                    items = [
                        BatchAclRequestItem(
                            request_id=str(entry["request_id"]),
                            mechanic=self._resolve_mechanic(entry),
                            as_of_utc=str(entry.get("as_of_utc", as_of_utc)),
                        )
                        for entry in body["batch"]
                    ]
                    batch_res = self.server.pipeline.acl_service.precheck_batch(items, snap)
                    self._send_json(HTTPStatus.OK, batch_res.to_dict())
                    return
                mech = self._resolve_mechanic(body)
                mask = self.server.pipeline.acl_service.precheck_single(mech, snap, as_of_utc)
                self._send_json(HTTPStatus.OK, mask.to_dict())
                return

            if path == "/api/bulletins":
                expected_epoch = int(body["expected_epoch"])
                bulletin_payload = body.get("bulletin")
                if not isinstance(bulletin_payload, dict):
                    raise ValueError("'bulletin' object is required")
                commit = self.server.pipeline.epoch_service.commit_bulletin(
                    bulletin_payload, expected_epoch=expected_epoch
                )
                self._send_json(HTTPStatus.CREATED, commit.to_dict())
                return

            if path == "/api/bulletins/supersede":
                expected_epoch = int(body["expected_epoch"])
                old_id = str(body["old_bulletin_id"])
                new_bulletin = body.get("new_bulletin")
                if not isinstance(new_bulletin, dict):
                    raise ValueError("'new_bulletin' object is required")
                commit = self.server.pipeline.epoch_service.supersede_revision(
                    old_bulletin_id=old_id,
                    new_record=new_bulletin,
                    expected_epoch=expected_epoch,
                    close_at_utc=body.get("close_at_utc"),
                )
                self._send_json(HTTPStatus.OK, commit.to_dict())
                return

            if path == "/api/ask":
                mech = self._resolve_mechanic(body)
                turns = body.get("turns")
                if turns is None and isinstance(body.get("query"), str):
                    turns = [{"role": "user", "text": body["query"]}]
                if not isinstance(turns, list):
                    raise ValueError("'turns' list or 'query' string is required")
                caliber = str(body.get("query_caliber", CALIBER_LIVE_TROUBLESHOOT)).strip().upper()
                if caliber not in VALID_QUERY_CALIBERS:
                    raise QueryCaliberError(
                        "INVALID_QUERY_CALIBER",
                        f"query_caliber must be one of {list(VALID_QUERY_CALIBERS)}",
                    )
                explicit_as_of = body.get("as_of_utc")
                session_id = str(body.get("session_id", "SESS-HTTP"))
                top_k = int(body["top_k"]) if body.get("top_k") is not None else None
                result = self.server.pipeline.ask(
                    mechanic=mech,
                    turns=turns,
                    as_of_utc=str(explicit_as_of) if explicit_as_of is not None else None,
                    session_id=session_id,
                    top_k=top_k,
                    dense_score_overrides=body.get("dense_score_overrides"),
                    query_caliber=caliber,
                    idempotency_key=body.get("idempotency_key"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/audit/replay":
                mech = self._resolve_mechanic(body)
                turns = body.get("turns")
                if turns is None and isinstance(body.get("query"), str):
                    turns = [{"role": "user", "text": body["query"]}]
                if not isinstance(turns, list):
                    raise ValueError("'turns' list or 'query' string is required")
                replay_as_of = body.get("as_of_utc")
                if replay_as_of is None or not str(replay_as_of).strip():
                    raise QueryCaliberError(
                        "HISTORICAL_AS_OF_REQUIRED",
                        "historical audit replay requires an explicit as_of_utc",
                    )
                session_id = str(body.get("session_id", "SESS-HTTP-REPLAY"))
                top_k = int(body["top_k"]) if body.get("top_k") is not None else None
                result = self.server.pipeline.replay_historical(
                    mechanic=mech,
                    turns=turns,
                    as_of_utc=str(replay_as_of),
                    session_id=session_id,
                    top_k=top_k,
                    dense_score_overrides=body.get("dense_score_overrides"),
                    idempotency_key=body.get("idempotency_key"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/audit/export":
                filename = str(body.get("filename", "airworthy_compliance_report.json"))
                safe_name = Path(filename).name
                if not safe_name.endswith(".json"):
                    safe_name = f"{safe_name}.json"
                target = self.server.export_dir / safe_name
                exported = self.server.pipeline.ledger_service.export_compliance_report(
                    output_path=target,
                    mechanic_id=body.get("mechanic_id"),
                    query_caliber=body.get("query_caliber"),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "exported_file": exported.name,
                        "bytes": exported.stat().st_size,
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})
        except QueryCaliberError as exc:
            # Live bypass / missing historical as_of / future replay instant are client errors.
            status = (
                HTTPStatus.FORBIDDEN
                if exc.code == "HISTORICAL_BYPASS_FORBIDDEN"
                else HTTPStatus.BAD_REQUEST
            )
            self._send_json(status, {"error": exc.detail, "code": exc.code})
        except StaleEpochConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "code": "STALE_EPOCH_CONFLICT"})
        except EffectiveWindowConflictError as exc:
            self._send_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {"error": str(exc), "code": "EFFECTIVE_WINDOW_CONFLICT"},
            )
        except (KeyError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
    export_dir: str | Path | None = None,
    seed_sample: bool = True,
) -> AviationRagHttpServer:
    """Create a configured ThreadingHTTPServer (pass port=0 for ephemeral test port)."""
    resolved_db = Path(
        db_path or os.environ.get("AVIATION_RAG_DB_PATH") or Path(tempfile.gettempdir()) / "aviation_rag_guard.db"
    )
    resolved_export = Path(
        export_dir
        or os.environ.get("AVIATION_RAG_EXPORT_DIR")
        or Path(tempfile.gettempdir()) / "aviation_rag_reports"
    )
    resolved_export.mkdir(parents=True, exist_ok=True)
    corpus = json.loads(default_sample_path("airworthy_manuals_corpus.json").read_text(encoding="utf-8"))
    mechanics = {item["mechanic_id"]: MechanicLicenseProfile.from_dict(item) for item in corpus["mechanics"]}

    # Pin the demo server wall clock to the corpus reference instant for deterministic live
    # caliber behavior; production deployments construct AirworthyRagPipeline without clock_fn.
    reference_instant = str(corpus["as_of_utc"])
    pipeline = AirworthyRagPipeline(
        db_path=resolved_db,
        policy_path=policy_path or default_policy_path(),
        initial_acl_edition=str(corpus["acl_edition"]),
        clock_fn=lambda: reference_instant,
    )
    if seed_sample and not pipeline.epoch_service.get_snapshot().bulletins:
        pipeline.seed_bulletins(corpus["bulletins"], acl_edition=str(corpus["acl_edition"]))

    return AviationRagHttpServer((host, port), pipeline, resolved_export, mechanics)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run aviation_rag_guard stdlib HTTP server.")
    parser.add_argument("--host", default=os.environ.get("AVIATION_RAG_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AVIATION_RAG_PORT", "8000")))
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--policy", type=Path, default=None)
    parser.add_argument("--export-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    httpd = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        policy_path=args.policy,
        export_dir=args.export_dir,
        seed_sample=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
