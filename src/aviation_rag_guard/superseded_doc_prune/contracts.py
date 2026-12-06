"""Public contracts for query-time pruning of superseded and out-of-window bulletins."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aviation_rag_guard.bulletin_epoch_index.contracts import BulletinRecord
from aviation_rag_guard.manual_hybrid_fetch.contracts import HybridHit


@dataclass(frozen=True)
class RetainedEvidenceItem:
    """Active, effective, authorized evidence chunk approved for grounded answer synthesis."""

    hit: HybridHit
    bulletin: BulletinRecord
    validity_verdict: str

    @property
    def doc_id(self) -> str:
        return self.bulletin.bulletin_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.bulletin.bulletin_id,
            "doc_family": self.bulletin.doc_family,
            "revision_no": self.bulletin.revision_no,
            "aircraft_type": self.bulletin.aircraft_type,
            "ata_chapter": self.hit.ata_chapter,
            "status": self.bulletin.status,
            "effective_from": self.bulletin.effective_from,
            "effective_until": self.bulletin.effective_until,
            "validity_verdict": self.validity_verdict,
            "rrf_score": round(self.hit.rrf_score, 6),
            "chunk_id": self.hit.chunk_id,
            "orig_start": self.hit.chunk.orig_start,
            "orig_end": self.hit.chunk.orig_end,
            "raw_excerpt": self.hit.chunk.raw_excerpt,
        }


@dataclass(frozen=True)
class PrunedCandidateRecord:
    """Dropped candidate chunk with explicit obsolescence reason and active replacement."""

    doc_id: str
    chunk_id: str
    doc_family: str
    revision_no: int
    status: str
    prune_reason: str
    replacement_bulletin_id: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "chunk_id": self.chunk_id,
            "doc_family": self.doc_family,
            "revision_no": self.revision_no,
            "status": self.status,
            "prune_reason": self.prune_reason,
            "replacement_bulletin_id": self.replacement_bulletin_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PrunedEvidenceBundle:
    """Output of query-time validity pruning with zero-superseded accounting invariants."""

    mechanic_id: str
    as_of_utc: str
    epoch: int
    acl_edition: str
    config_hash: str
    input_count: int
    retained: tuple[RetainedEvidenceItem, ...]
    pruned: tuple[PrunedCandidateRecord, ...]
    superseded_doc_ids: tuple[str, ...]
    active_replacement_map: dict[str, str]
    accounting_conserved: bool
    query_caliber: str = "LIVE_TROUBLESHOOT"

    def to_dict(self) -> dict[str, Any]:
        return {
            "mechanic_id": self.mechanic_id,
            "as_of_utc": self.as_of_utc,
            "query_caliber": self.query_caliber,
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "config_hash": self.config_hash,
            "input_count": self.input_count,
            "retained_count": len(self.retained),
            "pruned_count": len(self.pruned),
            "accounting_conserved": self.accounting_conserved,
            "superseded_doc_ids": list(self.superseded_doc_ids),
            "active_replacement_map": dict(sorted(self.active_replacement_map.items())),
            "retained": [item.to_dict() for item in self.retained],
            "pruned": [item.to_dict() for item in self.pruned],
        }
