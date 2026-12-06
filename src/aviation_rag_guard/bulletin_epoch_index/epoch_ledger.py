"""SQLite WAL optimistic-lock epoch ledger, effective window guard, and config hashing."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from typing import Any

from aviation_rag_guard.bulletin_epoch_index.contracts import (
    VALID_BULLETIN_STATUSES,
    BulletinCommitResult,
    BulletinRecord,
    EffectiveWindowConflictError,
    EpochEventRecord,
    EpochSnapshot,
    StaleEpochConflictError,
)
from aviation_rag_guard.core.manual_wal_db import (
    DEFAULT_POLICY_CONFIG,
    ManualWalStore,
    canonical_json_sha256,
    parse_iso_utc,
    utc_now_iso,
)


def content_digest(raw_text: str) -> str:
    """Compute SHA-256 digest of untouched raw manual text."""
    return hashlib.sha256(raw_text.encode("utf-8")).hexdigest()


def validate_effective_window(
    doc_family: str,
    bulletin_id: str,
    effective_from: str,
    effective_until: str | None,
) -> tuple[datetime, datetime | None]:
    """Validate that [effective_from, effective_until) is well-formed and non-inverted."""
    try:
        start_dt = parse_iso_utc(effective_from)
    except ValueError as exc:
        raise EffectiveWindowConflictError(doc_family, bulletin_id, f"invalid effective_from: {exc}") from exc

    end_dt: datetime | None = None
    if effective_until is not None:
        try:
            end_dt = parse_iso_utc(effective_until)
        except ValueError as exc:
            raise EffectiveWindowConflictError(
                doc_family, bulletin_id, f"invalid effective_until: {exc}"
            ) from exc
        if start_dt >= end_dt:
            raise EffectiveWindowConflictError(
                doc_family,
                bulletin_id,
                f"inverted or empty effective window: {effective_from} >= {effective_until}",
            )
    return start_dt, end_dt


def windows_overlap(
    start_a: datetime,
    end_a: datetime | None,
    start_b: datetime,
    end_b: datetime | None,
) -> bool:
    """Return True when two half-open intervals [start, end) intersect."""
    a_ends_before_b = end_a is not None and end_a <= start_b
    b_ends_before_a = end_b is not None and end_b <= start_a
    return not (a_ends_before_b or b_ends_before_a)


def compute_config_hash(
    epoch: int,
    acl_edition: str,
    policy_hash: str,
    bulletins: tuple[BulletinRecord, ...],
) -> str:
    """Build canonical state fingerprint propagated across ACL, retrieval, and pruning."""
    bulletin_fingerprints = [
        {
            "bulletin_id": item.bulletin_id,
            "doc_family": item.doc_family,
            "revision_no": item.revision_no,
            "aircraft_type": item.aircraft_type,
            "ata_chapter": item.ata_chapter,
            "required_categories": list(item.required_categories),
            "min_clearance": item.min_clearance,
            "allowed_stations": list(item.allowed_stations),
            "status": item.status,
            "supersedes_id": item.supersedes_id,
            "effective_from": item.effective_from,
            "effective_until": item.effective_until,
            "content_sha256": item.content_sha256 or content_digest(item.raw_text),
        }
        for item in sorted(bulletins, key=lambda rec: rec.bulletin_id)
    ]
    envelope = {
        "epoch": epoch,
        "acl_edition": acl_edition,
        "policy_hash": policy_hash,
        "bulletins": bulletin_fingerprints,
    }
    return canonical_json_sha256(envelope)


def _row_to_bulletin(row: sqlite3.Row) -> BulletinRecord:
    return BulletinRecord(
        bulletin_id=str(row["bulletin_id"]),
        doc_family=str(row["doc_family"]),
        revision_no=int(row["revision_no"]),
        title=str(row["title"]),
        aircraft_type=str(row["aircraft_type"]),
        ata_chapter=str(row["ata_chapter"]),
        required_categories=tuple(json.loads(str(row["required_categories_json"]))),
        min_clearance=int(row["min_clearance"]),
        allowed_stations=tuple(json.loads(str(row["allowed_stations_json"]))),
        status=str(row["status"]),
        supersedes_id=str(row["supersedes_id"]) if row["supersedes_id"] is not None else None,
        effective_from=str(row["effective_from"]),
        effective_until=str(row["effective_until"]) if row["effective_until"] is not None else None,
        raw_text=str(row["raw_text"]),
        content_sha256=str(row["content_sha256"]),
        committed_epoch=int(row["committed_epoch"]),
        updated_at=str(row["updated_at"]),
    )


def _build_supersede_map(bulletins: tuple[BulletinRecord, ...]) -> dict[str, tuple[str, ...]]:
    mapping: dict[str, list[str]] = {}
    for rec in bulletins:
        if rec.supersedes_id:
            mapping.setdefault(rec.supersedes_id, []).append(rec.bulletin_id)
    return {old_id: tuple(sorted(set(new_ids))) for old_id, new_ids in sorted(mapping.items())}


class BulletinEpochLedger:
    """Manages SQLite WAL bulletin revisions with optimistic locking and window verification."""

    def __init__(
        self,
        store: ManualWalStore,
        policy_config: dict[str, Any] | None = None,
        initial_acl_edition: str = "ACL-INIT-01",
    ) -> None:
        self.store = store
        self.policy_config = policy_config or DEFAULT_POLICY_CONFIG
        self.ensure_initialized(initial_acl_edition, self.policy_config)

    def ensure_initialized(self, acl_edition: str, policy_config: dict[str, Any]) -> None:
        policy_hash = canonical_json_sha256(policy_config)
        now = utc_now_iso()
        with self.store.write_transaction() as conn:
            row = conn.execute("SELECT current_epoch FROM epoch_meta WHERE singleton_id = 1").fetchone()
            if row is not None:
                return
            initial_cfg_hash = compute_config_hash(0, acl_edition, policy_hash, ())
            conn.execute(
                """
                INSERT INTO epoch_meta (singleton_id, current_epoch, acl_edition, policy_hash, config_hash, updated_at)
                VALUES (1, 0, ?, ?, ?, ?)
                """,
                (acl_edition, policy_hash, initial_cfg_hash, now),
            )

    def _load_meta(self, conn: sqlite3.Connection) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM epoch_meta WHERE singleton_id = 1").fetchone()
        if row is None:
            raise RuntimeError("epoch_meta row missing; ledger not initialized")
        return row

    def _load_bulletins(self, conn: sqlite3.Connection) -> tuple[BulletinRecord, ...]:
        rows = conn.execute("SELECT * FROM bulletins ORDER BY bulletin_id ASC").fetchall()
        return tuple(_row_to_bulletin(row) for row in rows)

    def _assert_expected_epoch(self, conn: sqlite3.Connection, expected_epoch: int, operation: str) -> sqlite3.Row:
        """Verify optimistic concurrency token inside BEGIN IMMEDIATE transaction."""
        meta = self._load_meta(conn)
        actual_epoch = int(meta["current_epoch"])
        if expected_epoch != actual_epoch:
            raise StaleEpochConflictError(expected_epoch, actual_epoch, operation)
        return meta

    def _assert_no_active_window_conflict(
        self,
        conn: sqlite3.Connection,
        candidate: BulletinRecord,
        ignore_ids: set[str] | None = None,
    ) -> None:
        """Prevent overlapping ACTIVE windows within the same doc_family."""
        start_c, end_c = validate_effective_window(
            candidate.doc_family,
            candidate.bulletin_id,
            candidate.effective_from,
            candidate.effective_until,
        )
        if candidate.status != "ACTIVE":
            return
        ignored = (ignore_ids or set()) | {candidate.bulletin_id}
        rows = conn.execute(
            "SELECT * FROM bulletins WHERE doc_family = ? AND status = 'ACTIVE'",
            (candidate.doc_family,),
        ).fetchall()
        for row in rows:
            existing = _row_to_bulletin(row)
            if existing.bulletin_id in ignored:
                continue
            start_e, end_e = validate_effective_window(
                existing.doc_family,
                existing.bulletin_id,
                existing.effective_from,
                existing.effective_until,
            )
            if windows_overlap(start_c, end_c, start_e, end_e):
                raise EffectiveWindowConflictError(
                    candidate.doc_family,
                    candidate.bulletin_id,
                    f"overlaps active bulletin {existing.bulletin_id} "
                    f"[{existing.effective_from}, {existing.effective_until or 'INF'})",
                )

    def _write_bulletin_row(
        self,
        conn: sqlite3.Connection,
        rec: BulletinRecord,
        new_epoch: int,
        now: str,
    ) -> None:
        if rec.status not in VALID_BULLETIN_STATUSES:
            raise ValueError(f"Invalid bulletin status: {rec.status}")
        digest = content_digest(rec.raw_text)
        conn.execute(
            """
            INSERT INTO bulletins (
                bulletin_id, doc_family, revision_no, title, aircraft_type, ata_chapter,
                required_categories_json, min_clearance, allowed_stations_json,
                status, supersedes_id, effective_from, effective_until,
                raw_text, content_sha256, committed_epoch, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(bulletin_id) DO UPDATE SET
                doc_family = excluded.doc_family,
                revision_no = excluded.revision_no,
                title = excluded.title,
                aircraft_type = excluded.aircraft_type,
                ata_chapter = excluded.ata_chapter,
                required_categories_json = excluded.required_categories_json,
                min_clearance = excluded.min_clearance,
                allowed_stations_json = excluded.allowed_stations_json,
                status = excluded.status,
                supersedes_id = excluded.supersedes_id,
                effective_from = excluded.effective_from,
                effective_until = excluded.effective_until,
                raw_text = excluded.raw_text,
                content_sha256 = excluded.content_sha256,
                committed_epoch = excluded.committed_epoch,
                updated_at = excluded.updated_at
            """,
            (
                rec.bulletin_id,
                rec.doc_family,
                rec.revision_no,
                rec.title,
                rec.aircraft_type,
                rec.ata_chapter,
                json.dumps(list(rec.required_categories), ensure_ascii=False),
                rec.min_clearance,
                json.dumps(list(rec.allowed_stations), ensure_ascii=False),
                rec.status,
                rec.supersedes_id,
                rec.effective_from,
                rec.effective_until,
                rec.raw_text,
                digest,
                new_epoch,
                now,
            ),
        )

    def _finalize_epoch(
        self,
        conn: sqlite3.Connection,
        new_epoch: int,
        acl_edition: str,
        policy_hash: str,
        event_type: str,
        target_id: str,
        detail: dict[str, Any],
        now: str,
    ) -> EpochSnapshot:
        bulletins = self._load_bulletins(conn)
        cfg_hash = compute_config_hash(new_epoch, acl_edition, policy_hash, bulletins)
        conn.execute(
            """
            UPDATE epoch_meta
            SET current_epoch = ?, acl_edition = ?, policy_hash = ?, config_hash = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (new_epoch, acl_edition, policy_hash, cfg_hash, now),
        )
        conn.execute(
            """
            INSERT INTO epoch_events (epoch, event_type, target_id, config_hash, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                new_epoch,
                event_type,
                target_id,
                cfg_hash,
                json.dumps(detail, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        return EpochSnapshot(
            epoch=new_epoch,
            acl_edition=acl_edition,
            policy_hash=policy_hash,
            config_hash=cfg_hash,
            updated_at=now,
            bulletins=bulletins,
            supersede_map=_build_supersede_map(bulletins),
        )

    def read_snapshot(self) -> EpochSnapshot:
        with self.store.read_session() as conn:
            meta = self._load_meta(conn)
            bulletins = self._load_bulletins(conn)
            return EpochSnapshot(
                epoch=int(meta["current_epoch"]),
                acl_edition=str(meta["acl_edition"]),
                policy_hash=str(meta["policy_hash"]),
                config_hash=str(meta["config_hash"]),
                updated_at=str(meta["updated_at"]),
                bulletins=bulletins,
                supersede_map=_build_supersede_map(bulletins),
            )

    def upsert_bulletin(self, record: BulletinRecord, expected_epoch: int) -> BulletinCommitResult:
        """Atomically insert/update a bulletin revision under optimistic lock (/26/54)."""
        now = utc_now_iso()
        with self.store.write_transaction() as conn:
            meta = self._assert_expected_epoch(conn, expected_epoch, f"upsert:{record.bulletin_id}")
            self._assert_no_active_window_conflict(conn, record)
            new_epoch = expected_epoch + 1
            self._write_bulletin_row(conn, record, new_epoch, now)
            snapshot = self._finalize_epoch(
                conn=conn,
                new_epoch=new_epoch,
                acl_edition=str(meta["acl_edition"]),
                policy_hash=str(meta["policy_hash"]),
                event_type="UPSERT_BULLETIN",
                target_id=record.bulletin_id,
                detail={"doc_family": record.doc_family, "revision_no": record.revision_no, "status": record.status},
                now=now,
            )
            return BulletinCommitResult(
                previous_epoch=expected_epoch,
                new_epoch=new_epoch,
                config_hash=snapshot.config_hash,
                affected_ids=(record.bulletin_id,),
                snapshot=snapshot,
            )

    def supersede_bulletin(
        self,
        old_bulletin_id: str,
        new_record: BulletinRecord,
        expected_epoch: int,
        close_at_utc: str | None = None,
    ) -> BulletinCommitResult:
        """Atomically close an obsolete bulletin and activate its replacement (/26/54)."""
        now = utc_now_iso()
        with self.store.write_transaction() as conn:
            meta = self._assert_expected_epoch(
                conn, expected_epoch, f"supersede:{old_bulletin_id}->{new_record.bulletin_id}"
            )
            old_row = conn.execute(
                "SELECT * FROM bulletins WHERE bulletin_id = ?", (old_bulletin_id,)
            ).fetchone()
            if old_row is None:
                raise KeyError(f"Cannot supersede unknown bulletin_id: {old_bulletin_id}")
            old_rec = _row_to_bulletin(old_row)
            if old_rec.doc_family != new_record.doc_family:
                raise EffectiveWindowConflictError(
                    new_record.doc_family,
                    new_record.bulletin_id,
                    f"doc_family mismatch against {old_bulletin_id} ({old_rec.doc_family})",
                )
            effective_close = close_at_utc or new_record.effective_from
            close_dt = parse_iso_utc(effective_close)
            new_start_dt, _ = validate_effective_window(
                new_record.doc_family,
                new_record.bulletin_id,
                new_record.effective_from,
                new_record.effective_until,
            )
            if close_dt > new_start_dt:
                raise EffectiveWindowConflictError(
                    new_record.doc_family,
                    new_record.bulletin_id,
                    f"old close timestamp {effective_close} exceeds replacement start {new_record.effective_from}",
                )
            old_start_dt = parse_iso_utc(old_rec.effective_from)
            if close_dt <= old_start_dt:
                raise EffectiveWindowConflictError(
                    old_rec.doc_family,
                    old_rec.bulletin_id,
                    f"close timestamp {effective_close} must be after old effective_from {old_rec.effective_from}",
                )
            closed_old = BulletinRecord(
                bulletin_id=old_rec.bulletin_id,
                doc_family=old_rec.doc_family,
                revision_no=old_rec.revision_no,
                title=old_rec.title,
                aircraft_type=old_rec.aircraft_type,
                ata_chapter=old_rec.ata_chapter,
                required_categories=old_rec.required_categories,
                min_clearance=old_rec.min_clearance,
                allowed_stations=old_rec.allowed_stations,
                status="SUPERSEDED",
                supersedes_id=old_rec.supersedes_id,
                effective_from=old_rec.effective_from,
                effective_until=effective_close,
                raw_text=old_rec.raw_text,
                content_sha256=old_rec.content_sha256,
            )
            linked_new = BulletinRecord(
                bulletin_id=new_record.bulletin_id,
                doc_family=new_record.doc_family,
                revision_no=new_record.revision_no,
                title=new_record.title,
                aircraft_type=new_record.aircraft_type,
                ata_chapter=new_record.ata_chapter,
                required_categories=new_record.required_categories,
                min_clearance=new_record.min_clearance,
                allowed_stations=new_record.allowed_stations,
                status="ACTIVE",
                supersedes_id=old_bulletin_id,
                effective_from=new_record.effective_from,
                effective_until=new_record.effective_until,
                raw_text=new_record.raw_text,
            )
            self._assert_no_active_window_conflict(conn, linked_new, ignore_ids={old_bulletin_id})
            new_epoch = expected_epoch + 1
            self._write_bulletin_row(conn, closed_old, new_epoch, now)
            self._write_bulletin_row(conn, linked_new, new_epoch, now)
            snapshot = self._finalize_epoch(
                conn=conn,
                new_epoch=new_epoch,
                acl_edition=str(meta["acl_edition"]),
                policy_hash=str(meta["policy_hash"]),
                event_type="SUPERSEDE_BULLETIN",
                target_id=linked_new.bulletin_id,
                detail={
                    "old_bulletin_id": old_bulletin_id,
                    "new_bulletin_id": linked_new.bulletin_id,
                    "closed_at": effective_close,
                },
                now=now,
            )
            return BulletinCommitResult(
                previous_epoch=expected_epoch,
                new_epoch=new_epoch,
                config_hash=snapshot.config_hash,
                affected_ids=(old_bulletin_id, linked_new.bulletin_id),
                snapshot=snapshot,
            )

    def bump_acl_edition(
        self,
        new_acl_edition: str,
        expected_epoch: int,
        policy_config: dict[str, Any] | None = None,
    ) -> EpochSnapshot:
        """Advance ACL edition and/or policy config hash under optimistic lock (/54)."""
        if not new_acl_edition.strip():
            raise ValueError("new_acl_edition must be non-empty")
        now = utc_now_iso()
        with self.store.write_transaction() as conn:
            meta = self._assert_expected_epoch(conn, expected_epoch, f"bump_acl:{new_acl_edition}")
            policy_hash = (
                canonical_json_sha256(policy_config)
                if policy_config is not None
                else str(meta["policy_hash"])
            )
            new_epoch = expected_epoch + 1
            return self._finalize_epoch(
                conn=conn,
                new_epoch=new_epoch,
                acl_edition=new_acl_edition.strip(),
                policy_hash=policy_hash,
                event_type="ROTATE_ACL_EDITION",
                target_id=new_acl_edition.strip(),
                detail={
                    "previous_acl_edition": str(meta["acl_edition"]),
                    "new_acl_edition": new_acl_edition.strip(),
                    "policy_changed": policy_hash != str(meta["policy_hash"]),
                },
                now=now,
            )

    def list_events(self, limit: int = 50) -> list[EpochEventRecord]:
        safe_limit = max(1, min(int(limit), 500))
        with self.store.read_session() as conn:
            rows = conn.execute(
                "SELECT * FROM epoch_events ORDER BY event_id DESC LIMIT ?", (safe_limit,)
            ).fetchall()
            return [
                EpochEventRecord(
                    event_id=int(row["event_id"]),
                    epoch=int(row["epoch"]),
                    event_type=str(row["event_type"]),
                    target_id=str(row["target_id"]),
                    config_hash=str(row["config_hash"]),
                    detail=json.loads(str(row["detail_json"])),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ]
