"""Public contracts for grounded citation verification and troubleshooting sheet synthesis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class VerifiedCitation:
    """Character-offset verified citation anchoring a troubleshooting claim to raw manual text."""

    citation_tag: str
    doc_id: str
    revision_no: int
    aircraft_type: str
    ata_chapter: str
    chunk_id: str
    orig_start: int
    orig_end: int
    raw_excerpt: str
    normalized_excerpt: str
    offset_verified: bool
    historical_governing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "citation_tag": self.citation_tag,
            "doc_id": self.doc_id,
            "revision_no": self.revision_no,
            "aircraft_type": self.aircraft_type,
            "ata_chapter": self.ata_chapter,
            "chunk_id": self.chunk_id,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "raw_excerpt": self.raw_excerpt,
            "normalized_excerpt": self.normalized_excerpt,
            "offset_verified": self.offset_verified,
            "historical_governing": self.historical_governing,
        }


@dataclass(frozen=True)
class GroundedStepClaim:
    """Single actionable maintenance claim strictly backed by a verified citation."""

    step_index: int
    statement: str
    citation_tags: tuple[str, ...]
    doc_id: str
    orig_start: int
    orig_end: int
    verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "statement": self.statement,
            "citation_tags": list(self.citation_tags),
            "doc_id": self.doc_id,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class TroubleshootingAnswerSheet:
    """Final traceable civil aviation troubleshooting sheet or structured refusal."""

    mechanic_id: str
    as_of_utc: str
    epoch: int
    acl_edition: str
    config_hash: str
    query_original: str
    query_rewritten: str
    status: str
    refusal_reason: str | None
    summary_text: str
    steps: tuple[GroundedStepClaim, ...]
    citations: tuple[VerifiedCitation, ...]
    pruned_superseded_notice: tuple[str, ...]
    all_offsets_verified: bool
    query_caliber: str = "LIVE_TROUBLESHOOT"

    def cited_doc_ids(self) -> tuple[str, ...]:
        return tuple(sorted({cite.doc_id for cite in self.citations}))

    def historical_governing_doc_ids(self) -> tuple[str, ...]:
        return tuple(sorted({cite.doc_id for cite in self.citations if cite.historical_governing}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "mechanic_id": self.mechanic_id,
            "as_of_utc": self.as_of_utc,
            "query_caliber": self.query_caliber,
            "epoch": self.epoch,
            "acl_edition": self.acl_edition,
            "config_hash": self.config_hash,
            "query_original": self.query_original,
            "query_rewritten": self.query_rewritten,
            "status": self.status,
            "refusal_reason": self.refusal_reason,
            "summary_text": self.summary_text,
            "steps": [step.to_dict() for step in self.steps],
            "citations": [cite.to_dict() for cite in self.citations],
            "pruned_superseded_notice": list(self.pruned_superseded_notice),
            "all_offsets_verified": self.all_offsets_verified,
            "historical_governing_doc_ids": list(self.historical_governing_doc_ids()),
        }
