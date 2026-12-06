"""Unit tests for M2 license_acl_precheck (pre-retrieval ACL isolation and )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aviation_rag_guard.bulletin_epoch_index import BulletinEpochService
from aviation_rag_guard.core.manual_wal_db import ManualWalStore
from aviation_rag_guard.license_acl_precheck import (
    BatchAclRequestItem,
    LicenseAclPrecheckService,
    MechanicLicenseProfile,
)


def _sample_bulletins() -> list[dict]:
    return [
        {
            "bulletin_id": "AD-A320-29",
            "doc_family": "A320-HYD",
            "revision_no": 1,
            "title": "A320 绿系统通告",
            "aircraft_type": "A320",
            "ata_chapter": "29-11-00",
            "required_categories": ["B1.1"],
            "min_clearance": 2,
            "allowed_stations": ["PEK", "PVG"],
            "status": "ACTIVE",
            "supersedes_id": None,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_until": None,
            "raw_text": "ATA 29-11-00 A320 绿系统检查。",
        },
        {
            "bulletin_id": "AMM-C919-49",
            "doc_family": "C919-APU",
            "revision_no": 1,
            "title": "C919 APU 涉密手册",
            "aircraft_type": "C919",
            "ata_chapter": "49-10-00",
            "required_categories": ["B2"],
            "min_clearance": 4,
            "allowed_stations": ["PVG"],
            "status": "ACTIVE",
            "supersedes_id": None,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_until": None,
            "raw_text": "ATA 49-10-00 C919 APU 引气活门排故。",
        },
        {
            "bulletin_id": "SB-A320-LINE",
            "doc_family": "A320-LINE",
            "revision_no": 1,
            "title": "A320 航线基础检查",
            "aircraft_type": "A320",
            "ata_chapter": "32-42-00",
            "required_categories": ["A1", "B1.1"],
            "min_clearance": 1,
            "allowed_stations": ["PEK"],
            "status": "ACTIVE",
            "supersedes_id": None,
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_until": None,
            "raw_text": "ATA 32-42-00 A320 航线基础检查。",
        },
    ]


class TestLicenseAclPrecheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManualWalStore(Path(self._tmp.name) / "acl.db")
        self.epoch_service = BulletinEpochService(self.store, initial_acl_edition="ACL-TEST-01")
        self.snapshot = self.epoch_service.bootstrap_corpus(_sample_bulletins(), acl_edition="ACL-TEST-01")
        self.acl = LicenseAclPrecheckService(
            {
                "enforce_station_scope": True,
                "reject_expired_license": True,
                "reject_suspended_mechanic": True,
            }
        )
        self.as_of = "2026-06-15T08:30:00Z"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_batch_vs_single_invariance_and_zero_bleed(self) -> None:
        """Mixed batch of senior/trainee/suspended/expired mechanics matches single runs."""
        mech_a320 = MechanicLicenseProfile(
            mechanic_id="M-A320",
            name="甲",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=3,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        mech_c919 = MechanicLicenseProfile(
            mechanic_id="M-C919",
            name="乙",
            license_categories=("B2",),
            type_ratings=("C919",),
            clearance_level=4,
            station_codes=("PVG",),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        mech_suspended = MechanicLicenseProfile(
            mechanic_id="M-SUSP",
            name="丙",
            license_categories=("B1.1", "B2"),
            type_ratings=("A320", "C919"),
            clearance_level=4,
            station_codes=("PEK", "PVG"),
            suspended=True,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        items = [
            BatchAclRequestItem("R1", mech_a320, self.as_of),
            BatchAclRequestItem("R2", mech_c919, self.as_of),
            BatchAclRequestItem("R3", mech_suspended, self.as_of),
        ]
        self.assertTrue(self.acl.verify_batch_invariance(items, self.snapshot))
        batch_res = self.acl.precheck_batch(items, self.snapshot)
        self.assertEqual(batch_res.masks_by_request["R1"].allowed_doc_ids, ("AD-A320-29", "SB-A320-LINE"))
        self.assertEqual(batch_res.masks_by_request["R2"].allowed_doc_ids, ("AMM-C919-49",))
        self.assertEqual(batch_res.masks_by_request["R3"].allowed_doc_ids, ())

    def test_unrated_aircraft_type_is_denied(self) -> None:
        """Mechanic without C919 type rating cannot see C919 manual."""
        mech = MechanicLicenseProfile(
            mechanic_id="M-ONLY-A320",
            name="A320持照人",
            license_categories=("B1.1", "B2"),
            type_ratings=("A320",),
            clearance_level=4,
            station_codes=("PEK", "PVG"),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        mask = self.acl.precheck_single(mech, self.snapshot, self.as_of)
        self.assertNotIn("AMM-C919-49", mask.allowed_doc_ids)
        self.assertEqual(mask.denied_reasons["AMM-C919-49"], "AIRCRAFT_TYPE_UNRATED")

    def test_license_category_and_clearance_enforced(self) -> None:
        """A1 clearance-1 trainee sees only A1/clearance-1 line checklist, not B1.1/clearance-2 AD."""
        trainee = MechanicLicenseProfile(
            mechanic_id="M-TRAINEE",
            name="见习",
            license_categories=("A1",),
            type_ratings=("A320",),
            clearance_level=1,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        mask = self.acl.precheck_single(trainee, self.snapshot, self.as_of)
        self.assertEqual(mask.allowed_doc_ids, ("SB-A320-LINE",))
        self.assertEqual(mask.denied_reasons["AD-A320-29"], "LICENSE_CATEGORY_MISMATCH")

        low_clear = MechanicLicenseProfile(
            mechanic_id="M-LOW-CLEAR",
            name="低密级",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=1,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        mask_low = self.acl.precheck_single(low_clear, self.snapshot, self.as_of)
        self.assertEqual(mask_low.denied_reasons["AD-A320-29"], "INSUFFICIENT_CLEARANCE")

    def test_station_scope_restriction_enforced(self) -> None:
        """Mechanic assigned only to CAN station cannot access PEK/PVG scoped bulletins."""
        can_mech = MechanicLicenseProfile(
            mechanic_id="M-CAN",
            name="广州机务",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=3,
            station_codes=("CAN",),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        mask = self.acl.precheck_single(can_mech, self.snapshot, self.as_of)
        self.assertEqual(mask.allowed_doc_ids, ())
        self.assertEqual(mask.denied_reasons["AD-A320-29"], "STATION_SCOPE_DENIED")

    def test_expired_license_yields_empty_authorized_mask(self) -> None:
        """Expired license produces an empty authorized mask bound to current epoch."""
        expired = MechanicLicenseProfile(
            mechanic_id="M-EXP",
            name="过期执照",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=3,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2026-01-01T00:00:00Z",
        )
        mask = self.acl.precheck_single(expired, self.snapshot, self.as_of)
        self.assertEqual(mask.allowed_doc_ids, ())
        self.assertEqual(mask.account_status, "LICENSE_EXPIRED")
        self.assertEqual(mask.epoch, self.snapshot.epoch)

    def test_duplicate_batch_request_id_rejected_and_explain_works(self) -> None:
        """Batch precheck rejects duplicate request IDs and explain_bulletin_access returns reasons."""
        mech = MechanicLicenseProfile(
            mechanic_id="M-OK",
            name="正常",
            license_categories=("B1.1",),
            type_ratings=("A320",),
            clearance_level=2,
            station_codes=("PEK",),
            suspended=False,
            expiry_utc="2028-01-01T00:00:00Z",
        )
        verdict = self.acl.explain_bulletin_access(mech, self.snapshot.by_id()["AD-A320-29"], self.as_of)
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.reason_code, "AUTHORIZED")

        dup_items = [
            BatchAclRequestItem("SAME", mech, self.as_of),
            BatchAclRequestItem("SAME", mech, self.as_of),
        ]
        with self.assertRaises(ValueError):
            self.acl.precheck_batch(dup_items, self.snapshot)


if __name__ == "__main__":
    unittest.main()
