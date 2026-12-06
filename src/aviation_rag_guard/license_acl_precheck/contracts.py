"""Public contracts for pre-retrieval aircraft license and clearance ACL filtering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MechanicLicenseProfile:
    """Civil aviation maintenance engineer license, aircraft ratings, and station scope."""

    mechanic_id: str
    name: str
    license_categories: tuple[str, ...]
    type_ratings: tuple[str, ...]
    clearance_level: int
    station_codes: tuple[str, ...]
    suspended: bool
    expiry_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mechanic_id": self.mechanic_id,
            "name": self.name,
            "license_categories": list(self.license_categories),
            "type_ratings": list(self.type_ratings),
            "clearance_level": self.clearance_level,
            "station_codes": list(self.station_codes),
            "suspended": self.suspended,
            "expiry_utc": self.expiry_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MechanicLicenseProfile:
        return cls(
            mechanic_id=str(data["mechanic_id"]).strip(),
            name=str(data.get("name", data["mechanic_id"])).strip(),
            license_categories=tuple(
                sorted({str(c).strip().upper() for c in data.get("license_categories", ()) if str(c).strip()})
            ),
            type_ratings=tuple(
                sorted({str(t).strip().upper() for t in data.get("type_ratings", ()) if str(t).strip()})
            ),
            clearance_level=max(0, int(data.get("clearance_level", 0))),
            station_codes=tuple(
                sorted({str(s).strip().upper() for s in data.get("station_codes", ()) if str(s).strip()})
            ),
            suspended=bool(data.get("suspended", False)),
            expiry_utc=str(data["expiry_utc"]).strip(),
        )


@dataclass(frozen=True)
class BulletinAclDecision:
    """Per-bulletin authorization verdict generated prior to retrieval."""

    bulletin_id: str
    allowed: bool
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bulletin_id": self.bulletin_id,
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AuthorizedCorpusMask:
    """Pre-retrieval hard-filter mask binding a mechanic's allowed bulletin set to an epoch."""

    mechanic_id: str
    as_of_utc: str
    epoch: int
    acl_edition: str
    config_hash: str
    account_status: str
    allowed_doc_ids: tuple[str, ...]
    denied_reasons: dict[str, str]
    mask_digest: str

    def is_authorized(self, bulletin_id: str) -> bool:
        return bulletin_id in self.allowed_doc_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "mechanic_id": self.mechanic_id,
            "as_of_utc": self.as_of_utc,
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "config_hash": self.config_hash,
            "account_status": self.account_status,
            "allowed_doc_ids": list(self.allowed_doc_ids),
            "denied_reasons": dict(sorted(self.denied_reasons.items())),
            "mask_digest": self.mask_digest,
        }


@dataclass(frozen=True)
class BatchAclRequestItem:
    """Single item in a multi-mechanic pre-retrieval ACL batch evaluation."""

    request_id: str
    mechanic: MechanicLicenseProfile
    as_of_utc: str


@dataclass(frozen=True)
class BatchAclPrecheckResult:
    """Isolated batch pre-retrieval masks with invariance metadata."""

    epoch: int
    acl_edition: str
    config_hash: str
    masks_by_request: dict[str, AuthorizedCorpusMask]
    isolated_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "config_hash": self.config_hash,
            "isolated_verified": self.isolated_verified,
            "masks_by_request": {
                req_id: mask.to_dict() for req_id, mask in sorted(self.masks_by_request.items())
            },
        }
