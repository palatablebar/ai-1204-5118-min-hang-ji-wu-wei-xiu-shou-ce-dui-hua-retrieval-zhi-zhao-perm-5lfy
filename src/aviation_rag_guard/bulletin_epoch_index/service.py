"""Service facade for bulletin revision epoch management and WAL state propagation."""

from __future__ import annotations

from typing import Any, Iterable

from aviation_rag_guard.bulletin_epoch_index.contracts import (
    BulletinCommitResult,
    BulletinRecord,
    EpochEventRecord,
    EpochSnapshot,
)
from aviation_rag_guard.bulletin_epoch_index.epoch_ledger import BulletinEpochLedger
from aviation_rag_guard.core.manual_wal_db import ManualWalStore


class BulletinEpochService:
    """Public service entrypoint for committing AD/AMM revisions and reading WAL snapshots."""

    def __init__(
        self,
        store: ManualWalStore,
        policy_config: dict[str, Any] | None = None,
        initial_acl_edition: str = "ACL-INIT-01",
    ) -> None:
        self._ledger = BulletinEpochLedger(
            store=store,
            policy_config=policy_config,
            initial_acl_edition=initial_acl_edition,
        )

    def get_snapshot(self) -> EpochSnapshot:
        return self._ledger.read_snapshot()

    def commit_bulletin(
        self,
        record: BulletinRecord | dict[str, Any],
        expected_epoch: int,
    ) -> BulletinCommitResult:
        typed = record if isinstance(record, BulletinRecord) else BulletinRecord.from_dict(record)
        return self._ledger.upsert_bulletin(typed, expected_epoch=expected_epoch)

    def supersede_revision(
        self,
        old_bulletin_id: str,
        new_record: BulletinRecord | dict[str, Any],
        expected_epoch: int,
        close_at_utc: str | None = None,
    ) -> BulletinCommitResult:
        typed = (
            new_record if isinstance(new_record, BulletinRecord) else BulletinRecord.from_dict(new_record)
        )
        return self._ledger.supersede_bulletin(
            old_bulletin_id=old_bulletin_id,
            new_record=typed,
            expected_epoch=expected_epoch,
            close_at_utc=close_at_utc,
        )

    def rotate_acl_edition(
        self,
        new_acl_edition: str,
        expected_epoch: int,
        policy_config: dict[str, Any] | None = None,
    ) -> EpochSnapshot:
        return self._ledger.bump_acl_edition(
            new_acl_edition=new_acl_edition,
            expected_epoch=expected_epoch,
            policy_config=policy_config,
        )

    def bootstrap_corpus(
        self,
        records: Iterable[BulletinRecord | dict[str, Any]],
        acl_edition: str | None = None,
    ) -> EpochSnapshot:
        """Sequentially commit a seed corpus into the SQLite WAL ledger."""
        snapshot = self.get_snapshot()
        for item in records:
            result = self.commit_bulletin(item, expected_epoch=snapshot.epoch)
            snapshot = result.snapshot
        if acl_edition and acl_edition != snapshot.acl_edition:
            snapshot = self.rotate_acl_edition(acl_edition, expected_epoch=snapshot.epoch)
        return snapshot

    def get_revision_chain(self, doc_family: str) -> list[BulletinRecord]:
        """Return all revisions belonging to a document family ordered by revision_no."""
        snapshot = self.get_snapshot()
        chain = [rec for rec in snapshot.bulletins if rec.doc_family == doc_family]
        return sorted(chain, key=lambda item: (item.revision_no, item.effective_from))

    def list_recent_events(self, limit: int = 50) -> list[EpochEventRecord]:
        return self._ledger.list_events(limit=limit)
