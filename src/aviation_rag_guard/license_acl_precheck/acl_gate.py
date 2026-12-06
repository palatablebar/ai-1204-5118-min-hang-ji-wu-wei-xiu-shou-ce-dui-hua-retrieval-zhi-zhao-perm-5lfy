"""Stateless pre-retrieval license ACL gate with single/batch invariance."""

from __future__ import annotations

from typing import Any, Sequence

from aviation_rag_guard.bulletin_epoch_index.contracts import BulletinRecord, EpochSnapshot
from aviation_rag_guard.core.manual_wal_db import canonical_json_sha256, parse_iso_utc
from aviation_rag_guard.license_acl_precheck.contracts import (
    AuthorizedCorpusMask,
    BatchAclPrecheckResult,
    BatchAclRequestItem,
    BulletinAclDecision,
    MechanicLicenseProfile,
)


def evaluate_account_eligibility(
    mechanic: MechanicLicenseProfile,
    as_of_utc: str,
    acl_policy: dict[str, Any],
) -> tuple[bool, str, str]:
    """Validate whether a mechanic license is active and unexpired at query time."""
    reject_suspended = bool(acl_policy.get("reject_suspended_mechanic", True))
    reject_expired = bool(acl_policy.get("reject_expired_license", True))

    if reject_suspended and mechanic.suspended:
        return (False, "LICENSE_SUSPENDED", f"mechanic {mechanic.mechanic_id} license is suspended")

    if reject_expired:
        try:
            query_dt = parse_iso_utc(as_of_utc)
            expiry_dt = parse_iso_utc(mechanic.expiry_utc)
        except ValueError as exc:
            return (False, "INVALID_LICENSE_TIMESTAMP", str(exc))
        if query_dt > expiry_dt:
            return (
                False,
                "LICENSE_EXPIRED",
                f"license expired at {mechanic.expiry_utc} before query time {as_of_utc}",
            )

    if not mechanic.type_ratings:
        return (False, "NO_TYPE_RATINGS", f"mechanic {mechanic.mechanic_id} holds zero aircraft type ratings")

    if not mechanic.license_categories:
        return (False, "NO_LICENSE_CATEGORIES", f"mechanic {mechanic.mechanic_id} holds zero license categories")

    return (True, "ACTIVE", "license active and valid")


def evaluate_bulletin_access(
    mechanic: MechanicLicenseProfile,
    bulletin: BulletinRecord,
    as_of_utc: str,
    acl_policy: dict[str, Any],
) -> BulletinAclDecision:
    """Evaluate a single (mechanic, bulletin) pair with zero shared mutable state."""
    eligible, account_code, account_detail = evaluate_account_eligibility(mechanic, as_of_utc, acl_policy)
    if not eligible:
        return BulletinAclDecision(
            bulletin_id=bulletin.bulletin_id,
            allowed=False,
            reason_code=account_code,
            detail=account_detail,
        )

    if bulletin.aircraft_type.upper() not in mechanic.type_ratings:
        return BulletinAclDecision(
            bulletin_id=bulletin.bulletin_id,
            allowed=False,
            reason_code="AIRCRAFT_TYPE_UNRATED",
            detail=f"requires aircraft rating {bulletin.aircraft_type}; mechanic holds {list(mechanic.type_ratings)}",
        )

    if bulletin.required_categories:
        shared_cats = set(mechanic.license_categories) & set(bulletin.required_categories)
        if not shared_cats:
            return BulletinAclDecision(
                bulletin_id=bulletin.bulletin_id,
                allowed=False,
                reason_code="LICENSE_CATEGORY_MISMATCH",
                detail=(
                    f"requires one of {list(bulletin.required_categories)}; "
                    f"mechanic holds {list(mechanic.license_categories)}"
                ),
            )

    min_clearance = max(int(acl_policy.get("default_min_clearance", 1)), int(bulletin.min_clearance))
    if mechanic.clearance_level < min_clearance:
        return BulletinAclDecision(
            bulletin_id=bulletin.bulletin_id,
            allowed=False,
            reason_code="INSUFFICIENT_CLEARANCE",
            detail=f"requires clearance {min_clearance}; mechanic clearance is {mechanic.clearance_level}",
        )

    enforce_station = bool(acl_policy.get("enforce_station_scope", True))
    if enforce_station and bulletin.allowed_stations:
        shared_stations = set(mechanic.station_codes) & set(bulletin.allowed_stations)
        if not shared_stations:
            return BulletinAclDecision(
                bulletin_id=bulletin.bulletin_id,
                allowed=False,
                reason_code="STATION_SCOPE_DENIED",
                detail=(
                    f"requires station in {list(bulletin.allowed_stations)}; "
                    f"mechanic assigned to {list(mechanic.station_codes)}"
                ),
            )

    return BulletinAclDecision(
        bulletin_id=bulletin.bulletin_id,
        allowed=True,
        reason_code="AUTHORIZED",
        detail="type rating, license category, clearance, and station scope matched",
    )


def build_authorized_mask(
    mechanic: MechanicLicenseProfile,
    snapshot: EpochSnapshot,
    as_of_utc: str,
    acl_policy: dict[str, Any] | None = None,
) -> AuthorizedCorpusMask:
    """Compute a strictly isolated pre-retrieval corpus mask for one mechanic."""
    policy = acl_policy or {}
    eligible, account_status, _ = evaluate_account_eligibility(mechanic, as_of_utc, policy)
    allowed_ids: list[str] = []
    denied_reasons: dict[str, str] = {}

    for bulletin in sorted(snapshot.bulletins, key=lambda rec: rec.bulletin_id):
        decision = evaluate_bulletin_access(mechanic, bulletin, as_of_utc, policy)
        if decision.allowed:
            allowed_ids.append(bulletin.bulletin_id)
        else:
            denied_reasons[bulletin.bulletin_id] = decision.reason_code

    allowed_tuple = tuple(allowed_ids)
    digest_payload = {
        "mechanic_id": mechanic.mechanic_id,
        "as_of_utc": as_of_utc,
        "epoch": snapshot.epoch,
        "acl_edition": snapshot.acl_edition,
        "config_hash": snapshot.config_hash,
        "allowed_doc_ids": list(allowed_tuple),
        "account_status": account_status if eligible else account_status,
    }
    return AuthorizedCorpusMask(
        mechanic_id=mechanic.mechanic_id,
        as_of_utc=as_of_utc,
        epoch=snapshot.epoch,
        acl_edition=snapshot.acl_edition,
        config_hash=snapshot.config_hash,
        account_status=account_status,
        allowed_doc_ids=allowed_tuple,
        denied_reasons=denied_reasons,
        mask_digest=canonical_json_sha256(digest_payload),
    )


def build_batch_authorized_masks(
    items: Sequence[BatchAclRequestItem],
    snapshot: EpochSnapshot,
    acl_policy: dict[str, Any] | None = None,
) -> BatchAclPrecheckResult:
    """Evaluate a batch of mechanic ACL requests with zero cross-request state sharing."""
    policy = acl_policy or {}
    masks: dict[str, AuthorizedCorpusMask] = {}
    for item in items:
        if item.request_id in masks:
            raise ValueError(f"Duplicate batch request_id: {item.request_id}")
        # Strictly evaluate each item independently without shared union masks or cross-tenant caches.
        masks[item.request_id] = build_authorized_mask(
            mechanic=item.mechanic,
            snapshot=snapshot,
            as_of_utc=item.as_of_utc,
            acl_policy=policy,
        )
    return BatchAclPrecheckResult(
        epoch=snapshot.epoch,
        acl_edition=snapshot.acl_edition,
        config_hash=snapshot.config_hash,
        masks_by_request=masks,
        isolated_verified=True,
    )


def check_batch_single_invariance(
    items: Sequence[BatchAclRequestItem],
    snapshot: EpochSnapshot,
    acl_policy: dict[str, Any] | None = None,
) -> bool:
    """Verify every batched mask is bit-for-bit identical to isolated single evaluation."""
    batch_res = build_batch_authorized_masks(items, snapshot, acl_policy)
    for item in items:
        single_mask = build_authorized_mask(item.mechanic, snapshot, item.as_of_utc, acl_policy)
        batched_mask = batch_res.masks_by_request[item.request_id]
        if single_mask != batched_mask:
            return False
    return True
