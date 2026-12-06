"""Unit tests for M3 bulletin_epoch_index (SQLite WAL, , , )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aviation_rag_guard.bulletin_epoch_index import (
    BulletinEpochService,
    BulletinRecord,
    EffectiveWindowConflictError,
    StaleEpochConflictError,
)
from aviation_rag_guard.core.manual_wal_db import DEFAULT_POLICY_CONFIG, ManualWalStore


def _make_record(
    bulletin_id: str,
    doc_family: str = "A320-ATA29-PTU",
    revision_no: int = 1,
    status: str = "ACTIVE",
    effective_from: str = "2026-01-01T00:00:00Z",
    effective_until: str | None = None,
    supersedes_id: str | None = None,
    raw_text: str = "ATA 29-11-00 现行检查正文。",
) -> BulletinRecord:
    return BulletinRecord(
        bulletin_id=bulletin_id,
        doc_family=doc_family,
        revision_no=revision_no,
        title=f"Title {bulletin_id}",
        aircraft_type="A320",
        ata_chapter="29-11-00",
        required_categories=("B1.1",),
        min_clearance=2,
        allowed_stations=("PEK",),
        status=status,
        supersedes_id=supersedes_id,
        effective_from=effective_from,
        effective_until=effective_until,
        raw_text=raw_text,
    )


class TestBulletinEpochIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManualWalStore(Path(self._tmp.name) / "epoch.db")
        self.service = BulletinEpochService(self.store, policy_config=DEFAULT_POLICY_CONFIG)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_journal_mode_and_initial_epoch(self) -> None:
        """SQLite WAL journal mode is active and initial snapshot starts at epoch 0."""
        self.assertEqual(self.store.journal_mode(), "wal")
        snap = self.service.get_snapshot()
        self.assertEqual(snap.epoch, 0)
        self.assertEqual(len(snap.config_hash), 64)

    def test_stale_epoch_optimistic_lock_rejected(self) -> None:
        """Concurrent/stale writer with outdated expected_epoch raises StaleEpochConflictError."""
        snap0 = self.service.get_snapshot()
        commit1 = self.service.commit_bulletin(_make_record("AD-1"), expected_epoch=snap0.epoch)
        self.assertEqual(commit1.new_epoch, 1)

        with self.assertRaises(StaleEpochConflictError) as ctx:
            self.service.commit_bulletin(
                _make_record("AD-2", doc_family="A320-OTHER"),
                expected_epoch=snap0.epoch,
            )
        self.assertEqual(ctx.exception.expected_epoch, 0)
        self.assertEqual(ctx.exception.actual_epoch, 1)
        self.assertNotIn("AD-2", self.service.get_snapshot().by_id())

    def test_overlapping_and_inverted_effective_windows_rejected(self) -> None:
        """Inverted [from>=until) or overlapping ACTIVE windows in same family are blocked."""
        snap = self.service.get_snapshot()
        bad_inverted = _make_record(
            "AD-INV",
            effective_from="2026-06-01T00:00:00Z",
            effective_until="2026-05-01T00:00:00Z",
        )
        with self.assertRaises(EffectiveWindowConflictError):
            self.service.commit_bulletin(bad_inverted, expected_epoch=snap.epoch)

        c1 = self.service.commit_bulletin(
            _make_record("AD-V1", effective_from="2026-01-01T00:00:00Z", effective_until="2026-07-01T00:00:00Z"),
            expected_epoch=snap.epoch,
        )
        overlap_v2 = _make_record(
            "AD-V2",
            revision_no=2,
            effective_from="2026-06-15T00:00:00Z",
            effective_until=None,
        )
        with self.assertRaises(EffectiveWindowConflictError):
            self.service.commit_bulletin(overlap_v2, expected_epoch=c1.new_epoch)

    def test_atomic_supersede_closes_old_window_and_links_chain(self) -> None:
        """Superseding atomically closes old bulletin and activates replacement with supersede edge."""
        c1 = self.service.commit_bulletin(
            _make_record("AD-R1", revision_no=1, effective_from="2026-01-01T00:00:00Z"),
            expected_epoch=0,
        )
        c2 = self.service.supersede_revision(
            old_bulletin_id="AD-R1",
            new_record=_make_record("AD-R2", revision_no=2, effective_from="2026-04-01T00:00:00Z"),
            expected_epoch=c1.new_epoch,
            close_at_utc="2026-04-01T00:00:00Z",
        )
        by_id = c2.snapshot.by_id()
        self.assertEqual(by_id["AD-R1"].status, "SUPERSEDED")
        self.assertEqual(by_id["AD-R1"].effective_until, "2026-04-01T00:00:00Z")
        self.assertEqual(by_id["AD-R2"].status, "ACTIVE")
        self.assertEqual(by_id["AD-R2"].supersedes_id, "AD-R1")
        self.assertEqual(c2.snapshot.supersede_map["AD-R1"], ("AD-R2",))

    def test_config_hash_mutates_on_bulletin_acl_and_policy_change(self) -> None:
        """Any revision, ACL edition, or policy change deterministically alters config_hash."""
        snap0 = self.service.get_snapshot()
        c1 = self.service.commit_bulletin(_make_record("AD-H1"), expected_epoch=snap0.epoch)
        self.assertNotEqual(snap0.config_hash, c1.config_hash)

        snap2 = self.service.rotate_acl_edition("ACL-2026-Q3-01", expected_epoch=c1.new_epoch)
        self.assertNotEqual(c1.config_hash, snap2.config_hash)
        self.assertEqual(snap2.acl_edition, "ACL-2026-Q3-01")

        altered_policy = dict(DEFAULT_POLICY_CONFIG)
        altered_policy["retrieval"] = dict(DEFAULT_POLICY_CONFIG["retrieval"], rrf_k=45)
        snap3 = self.service.rotate_acl_edition(
            "ACL-2026-Q3-01", expected_epoch=snap2.epoch, policy_config=altered_policy
        )
        self.assertNotEqual(snap2.policy_hash, snap3.policy_hash)
        self.assertNotEqual(snap2.config_hash, snap3.config_hash)

    def test_revision_chain_and_event_log_ordering(self) -> None:
        """Revision chain orders by revision_no and WAL records every epoch transition event."""
        c1 = self.service.commit_bulletin(
            _make_record("AD-C1", revision_no=1, effective_from="2026-01-01T00:00:00Z"), expected_epoch=0
        )
        c2 = self.service.supersede_revision(
            "AD-C1",
            _make_record("AD-C2", revision_no=2, effective_from="2026-03-01T00:00:00Z"),
            expected_epoch=c1.new_epoch,
        )
        chain = self.service.get_revision_chain("A320-ATA29-PTU")
        self.assertEqual([r.bulletin_id for r in chain], ["AD-C1", "AD-C2"])
        events = self.service.list_recent_events(limit=10)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].epoch, c2.new_epoch)
        self.assertEqual(events[0].event_type, "SUPERSEDE_BULLETIN")


if __name__ == "__main__":
    unittest.main()
