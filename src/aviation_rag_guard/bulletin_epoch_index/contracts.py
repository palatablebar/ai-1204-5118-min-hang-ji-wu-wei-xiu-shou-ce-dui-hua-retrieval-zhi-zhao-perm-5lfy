"""Public contracts and domain exceptions for bulletin_epoch_index."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_BULLETIN_STATUSES: tuple[str, ...] = ("ACTIVE", "SUPERSEDED", "DRAFT", "REVOKED")


class StaleEpochConflictError(RuntimeError):
    """Raised when an optimistic-lock commit presents an outdated epoch."""

    def __init__(self, expected_epoch: int, actual_epoch: int, operation: str) -> None:
        self.expected_epoch = expected_epoch
        self.actual_epoch = actual_epoch
        self.operation = operation
        super().__init__(
            f"Stale epoch conflict during {operation}: expected={expected_epoch}, actual={actual_epoch}"
        )


class EffectiveWindowConflictError(ValueError):
    """Raised when an active bulletin revision has an invalid or overlapping time window."""

    def __init__(self, doc_family: str, bulletin_id: str, reason: str) -> None:
        self.doc_family = doc_family
        self.bulletin_id = bulletin_id
        self.reason = reason
        super().__init__(f"Effective window conflict for {doc_family}/{bulletin_id}: {reason}")


@dataclass(frozen=True)
class BulletinRecord:
    """Versioned civil aviation AMM/AD/SB manual record with ACL and validity metadata."""

    bulletin_id: str
    doc_family: str
    revision_no: int
    title: str
    aircraft_type: str
    ata_chapter: str
    required_categories: tuple[str, ...]
    min_clearance: int
    allowed_stations: tuple[str, ...]
    status: str
    supersedes_id: str | None
    effective_from: str
    effective_until: str | None
    raw_text: str
    content_sha256: str = ""
    committed_epoch: int = 0
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "bulletin_id": self.bulletin_id,
            "doc_family": self.doc_family,
            "revision_no": self.revision_no,
            "title": self.title,
            "aircraft_type": self.aircraft_type,
            "ata_chapter": self.ata_chapter,
            "required_categories": list(self.required_categories),
            "min_clearance": self.min_clearance,
            "allowed_stations": list(self.allowed_stations),
            "status": self.status,
            "supersedes_id": self.supersedes_id,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "raw_text": self.raw_text,
            "content_sha256": self.content_sha256,
            "committed_epoch": self.committed_epoch,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BulletinRecord:
        status = str(data.get("status", "ACTIVE")).upper().strip()
        if status not in VALID_BULLETIN_STATUSES:
            raise ValueError(f"Unsupported bulletin status: {status}")
        return cls(
            bulletin_id=str(data["bulletin_id"]).strip(),
            doc_family=str(data["doc_family"]).strip(),
            revision_no=int(data["revision_no"]),
            title=str(data["title"]).strip(),
            aircraft_type=str(data["aircraft_type"]).strip().upper(),
            ata_chapter=str(data["ata_chapter"]).strip(),
            required_categories=tuple(
                sorted({str(cat).strip().upper() for cat in data.get("required_categories", ()) if str(cat).strip()})
            ),
            min_clearance=max(1, int(data.get("min_clearance", 1))),
            allowed_stations=tuple(
                sorted({str(st).strip().upper() for st in data.get("allowed_stations", ()) if str(st).strip()})
            ),
            status=status,
            supersedes_id=(
                str(data["supersedes_id"]).strip()
                if data.get("supersedes_id") not in (None, "")
                else None
            ),
            effective_from=str(data["effective_from"]).strip(),
            effective_until=(
                str(data["effective_until"]).strip()
                if data.get("effective_until") not in (None, "")
                else None
            ),
            raw_text=str(data["raw_text"]),
            content_sha256=str(data.get("content_sha256", "")),
            committed_epoch=int(data.get("committed_epoch", 0)),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass(frozen=True)
class EpochEventRecord:
    """Audit event persisted whenever bulletin revisions or ACL editions advance."""

    event_id: int
    epoch: int
    event_type: str
    target_id: str
    config_hash: str
    detail: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "epoch": self.epoch,
            "event_type": self.event_type,
            "target_id": self.target_id,
            "config_hash": self.config_hash,
            "detail": dict(self.detail),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EpochSnapshot:
    """Immutable view of committed bulletin revisions, ACL edition, and config fingerprint."""

    epoch: int
    acl_edition: str
    policy_hash: str
    config_hash: str
    updated_at: str
    bulletins: tuple[BulletinRecord, ...]
    supersede_map: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def by_id(self) -> dict[str, BulletinRecord]:
        return {item.bulletin_id: item for item in self.bulletins}

    def active_ids(self) -> tuple[str, ...]:
        return tuple(sorted(item.bulletin_id for item in self.bulletins if item.status == "ACTIVE"))

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "policy_hash": self.policy_hash,
            "config_hash": self.config_hash,
            "updated_at": self.updated_at,
            "total_bulletins": len(self.bulletins),
            "active_bulletins": len(self.active_ids()),
            "supersede_edges": {k: list(v) for k, v in sorted(self.supersede_map.items())},
        }


@dataclass(frozen=True)
class BulletinCommitResult:
    """Outcome returned after an optimistic-lock revision commit or supersede transition."""

    previous_epoch: int
    new_epoch: int
    config_hash: str
    affected_ids: tuple[str, ...]
    snapshot: EpochSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_epoch": self.previous_epoch,
            "new_epoch": self.new_epoch,
            "config_hash": self.config_hash,
            "affected_ids": list(self.affected_ids),
            "snapshot": self.snapshot.to_summary_dict(),
        }
