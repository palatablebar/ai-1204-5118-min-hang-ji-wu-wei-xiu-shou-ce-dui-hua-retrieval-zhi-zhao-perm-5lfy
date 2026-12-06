"""M5: Query-time pruning of superseded, revoked, draft, and expired airworthiness bulletins."""

from aviation_rag_guard.superseded_doc_prune.contracts import (
    PrunedCandidateRecord,
    PrunedEvidenceBundle,
    RetainedEvidenceItem,
)
from aviation_rag_guard.superseded_doc_prune.service import SupersededDocPruneService

__all__ = [
    "PrunedCandidateRecord",
    "PrunedEvidenceBundle",
    "RetainedEvidenceItem",
    "SupersededDocPruneService",
]
