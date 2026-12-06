"""SQLite WAL storage, canonical policy hashing, and atomic JSON export."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_POLICY_CONFIG: dict[str, Any] = {
    "policy_version": "2026.06",
    "chunking": {
        "max_chunk_chars": 260,
        "overlap_chars": 40,
        "min_chunk_chars": 24,
    },
    "retrieval": {
        "bm25_k1": 1.4,
        "bm25_b": 0.72,
        "rrf_k": 60,
        "dense_dim": 64,
        "bm25_weight": 0.55,
        "dense_weight": 0.45,
        "ata_match_boost": 0.12,
        "top_k": 6,
        "cache_max_entries": 128,
    },
    "acl": {
        "enforce_station_scope": True,
        "reject_expired_license": True,
        "reject_suspended_mechanic": True,
        "default_min_clearance": 1,
    },
    "pruning": {
        "allow_draft": False,
        "allow_revoked": False,
        "allow_superseded": False,
        "strict_effective_window": True,
    },
    "synthesis": {
        "max_citations_per_answer": 4,
        "min_evidence_score": 0.005,
        "require_exact_offset_match": True,
    },
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS epoch_meta (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    current_epoch INTEGER NOT NULL,
    acl_edition TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bulletins (
    bulletin_id TEXT PRIMARY KEY,
    doc_family TEXT NOT NULL,
    revision_no INTEGER NOT NULL,
    title TEXT NOT NULL,
    aircraft_type TEXT NOT NULL,
    ata_chapter TEXT NOT NULL,
    required_categories_json TEXT NOT NULL,
    min_clearance INTEGER NOT NULL,
    allowed_stations_json TEXT NOT NULL,
    status TEXT NOT NULL,
    supersedes_id TEXT,
    effective_from TEXT NOT NULL,
    effective_until TEXT,
    raw_text TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    committed_epoch INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bulletins_family_status
    ON bulletins (doc_family, status);

CREATE INDEX IF NOT EXISTS idx_bulletins_aircraft_ata
    ON bulletins (aircraft_type, ata_chapter);

CREATE TABLE IF NOT EXISTS epoch_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    epoch INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qa_audit_ledger (
    audit_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    mechanic_id TEXT NOT NULL,
    as_of_utc TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    acl_edition TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    answer_status TEXT NOT NULL,
    authorized_count INTEGER NOT NULL,
    retrieved_count INTEGER NOT NULL,
    retained_count INTEGER NOT NULL,
    pruned_count INTEGER NOT NULL,
    cited_doc_ids_json TEXT NOT NULL,
    pruned_doc_ids_json TEXT NOT NULL,
    invariants_passed INTEGER NOT NULL,
    invariant_errors_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_mechanic_epoch
    ON qa_audit_ledger (mechanic_id, epoch);
"""

# Objects introduced after the initial environment snapshot. These are applied separately so
# databases created by older releases can be migrated in-place before any dependent index runs.
_POST_SNAPSHOT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ledger_replay_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    query_caliber TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_replay_events_key
    ON ledger_replay_events (idempotency_key);

CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_idempotency_key
    ON qa_audit_ledger (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_audit_caliber
    ON qa_audit_ledger (query_caliber);
"""

# Columns added after the initial environment snapshot; applied idempotently to pre-existing DBs.
_SCHEMA_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("qa_audit_ledger", "query_caliber"),
    ("qa_audit_ledger", "idempotency_key"),
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp string into an aware datetime."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def canonical_json_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical sorted JSON."""
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def load_policy_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load policy configuration from JSON path merged with safe defaults."""
    if path is None:
        return copy.deepcopy(DEFAULT_POLICY_CONFIG)
    policy_path = Path(path)
    if not policy_path.is_file():
        return copy.deepcopy(DEFAULT_POLICY_CONFIG)
    loaded = json.loads(policy_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Policy configuration must be a JSON object: {policy_path}")
    return _deep_merge(DEFAULT_POLICY_CONFIG, loaded)


def write_atomic_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically persist JSON to disk using temp file + fsync + os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class ManualWalStore:
    """Thread-safe SQLite WAL persistence gateway shared by epoch and audit services."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._apply_column_migrations(conn)
            conn.executescript(_POST_SNAPSHOT_SCHEMA_SQL)

    @staticmethod
    def _apply_column_migrations(conn: sqlite3.Connection) -> None:
        """Idempotently add post-snapshot columns to databases created by older releases."""
        column_defs = {
            "query_caliber": "TEXT NOT NULL DEFAULT 'LIVE_TROUBLESHOOT'",
            "idempotency_key": "TEXT",
        }
        for table, column in _SCHEMA_MIGRATIONS:
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table});").fetchall()}
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {column_defs[column]};"
                )

    @contextlib.contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Acquire a serialized BEGIN IMMEDIATE transaction for optimistic-lock commits."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def read_session(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only snapshot connection."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode to verify WAL configuration."""
        with self.read_session() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
