"""M3: SQLite WAL bulletin revision chain, optimistic lock epoch, and config hash."""

from aviation_rag_guard.bulletin_epoch_index.contracts import (
    VALID_BULLETIN_STATUSES,
    BulletinCommitResult,
    BulletinRecord,
    EffectiveWindowConflictError,
    EpochEventRecord,
    EpochSnapshot,
    StaleEpochConflictError,
)
from aviation_rag_guard.bulletin_epoch_index.service import BulletinEpochService

__all__ = [
    "BulletinCommitResult",
    "BulletinEpochService",
    "BulletinRecord",
    "EffectiveWindowConflictError",
    "EpochEventRecord",
    "EpochSnapshot",
    "StaleEpochConflictError",
    "VALID_BULLETIN_STATUSES",
]
