"""Public contracts for multi-turn troubleshooting rewriter and ATA span offset mapping."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DialogueTurn:
    """Single message turn in a civil aviation line-maintenance troubleshooting session."""

    role: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"role": self.role, "text": self.text}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DialogueTurn:
        return cls(
            role=str(data.get("role", "user")).strip().lower(),
            text=str(data.get("text", "")),
        )


@dataclass(frozen=True)
class RewrittenTroubleshootQuery:
    """Self-contained maintenance query produced after coreference resolution and ATA parsing."""

    original_query: str
    rewritten_query: str
    inferred_aircraft: str | None
    inferred_ata: str | None
    carried_entities: tuple[str, ...]
    resolved_pronouns: tuple[str, ...]
    query_tokens: tuple[str, ...]
    turn_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_query": self.original_query,
            "rewritten_query": self.rewritten_query,
            "inferred_aircraft": self.inferred_aircraft,
            "inferred_ata": self.inferred_ata,
            "carried_entities": list(self.carried_entities),
            "resolved_pronouns": list(self.resolved_pronouns),
            "query_tokens": list(self.query_tokens),
            "turn_count": self.turn_count,
        }


@dataclass(frozen=True)
class NormalizedTextMap:
    """Normalized text paired with exact character-level start/end indices into raw text."""

    raw_text: str
    normalized_text: str
    orig_starts: tuple[int, ...]
    orig_ends: tuple[int, ...]
    stripped_control_count: int

    def project_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        """Project a normalized slice [norm_start, norm_end) onto exact raw_text char bounds."""
        if not self.normalized_text or norm_start >= norm_end:
            return (0, 0)
        clamped_start = max(0, min(norm_start, len(self.normalized_text) - 1))
        clamped_end = max(clamped_start + 1, min(norm_end, len(self.normalized_text)))
        return (self.orig_starts[clamped_start], self.orig_ends[clamped_end - 1])


@dataclass(frozen=True)
class SentenceOffsetSpan:
    """Single sentence slice anchored to exact raw manual character offsets."""

    sentence_index: int
    normalized_sentence: str
    orig_start: int
    orig_end: int
    raw_excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sentence_index": self.sentence_index,
            "normalized_sentence": self.normalized_sentence,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "raw_excerpt": self.raw_excerpt,
        }


@dataclass(frozen=True)
class ManualChunkSpan:
    """ATA-segmented manual chunk preserving exact character offsets into original raw text."""

    chunk_id: str
    doc_id: str
    ata_chapter: str
    normalized_text: str
    norm_start: int
    norm_end: int
    orig_start: int
    orig_end: int
    raw_excerpt: str
    tokens: tuple[str, ...]
    sentences: tuple[SentenceOffsetSpan, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "ata_chapter": self.ata_chapter,
            "normalized_text": self.normalized_text,
            "norm_start": self.norm_start,
            "norm_end": self.norm_end,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "raw_excerpt": self.raw_excerpt,
            "tokens": list(self.tokens),
            "sentences": [sent.to_dict() for sent in self.sentences],
        }
