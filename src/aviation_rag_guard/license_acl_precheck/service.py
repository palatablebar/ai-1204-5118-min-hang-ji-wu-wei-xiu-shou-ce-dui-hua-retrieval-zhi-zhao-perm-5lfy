"""Service facade for pre-retrieval mechanic license ACL filtering."""

from __future__ import annotations

from typing import Any, Sequence

from aviation_rag_guard.bulletin_epoch_index.contracts import BulletinRecord, EpochSnapshot
from aviation_rag_guard.license_acl_precheck.acl_gate import (
    build_authorized_mask,
    build_batch_authorized_masks,
    check_batch_single_invariance,
    evaluate_bulletin_access,
)
from aviation_rag_guard.license_acl_precheck.contracts import (
    AuthorizedCorpusMask,
    BatchAclPrecheckResult,
    BatchAclRequestItem,
    BulletinAclDecision,
    MechanicLicenseProfile,
)


class LicenseAclPrecheckService:
    """Enforces pre-retrieval hard ACL filtering bound to the active WAL epoch."""

    def __init__(self, acl_policy: dict[str, Any] | None = None) -> None:
        self.acl_policy = dict(acl_policy or {})

    def precheck_single(
        self,
        mechanic: MechanicLicenseProfile | dict[str, Any],
        snapshot: EpochSnapshot,
        as_of_utc: str,
    ) -> AuthorizedCorpusMask:
        typed = mechanic if isinstance(mechanic, MechanicLicenseProfile) else MechanicLicenseProfile.from_dict(mechanic)
        return build_authorized_mask(
            mechanic=typed,
            snapshot=snapshot,
            as_of_utc=as_of_utc,
            acl_policy=self.acl_policy,
        )

    def precheck_batch(
        self,
        items: Sequence[BatchAclRequestItem],
        snapshot: EpochSnapshot,
    ) -> BatchAclPrecheckResult:
        return build_batch_authorized_masks(
            items=items,
            snapshot=snapshot,
            acl_policy=self.acl_policy,
        )

    def explain_bulletin_access(
        self,
        mechanic: MechanicLicenseProfile | dict[str, Any],
        bulletin: BulletinRecord,
        as_of_utc: str,
    ) -> BulletinAclDecision:
        typed = mechanic if isinstance(mechanic, MechanicLicenseProfile) else MechanicLicenseProfile.from_dict(mechanic)
        return evaluate_bulletin_access(typed, bulletin, as_of_utc, self.acl_policy)

    def verify_batch_invariance(
        self,
        items: Sequence[BatchAclRequestItem],
        snapshot: EpochSnapshot,
    ) -> bool:
        return check_batch_single_invariance(items, snapshot, self.acl_policy)
