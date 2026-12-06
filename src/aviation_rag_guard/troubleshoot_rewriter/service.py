"""Service facade for multi-turn query rewriting and offset-preserving ATA manual chunking."""

from __future__ import annotations

from typing import Any, Sequence

from aviation_rag_guard.troubleshoot_rewriter.contracts import (
    DialogueTurn,
    ManualChunkSpan,
    NormalizedTextMap,
    RewrittenTroubleshootQuery,
)
from aviation_rag_guard.troubleshoot_rewriter.span_rewriter import (
    normalize_with_offset_map,
    rewrite_troubleshoot_dialogue,
    segment_manual_with_offsets,
    tokenize_aviation_text,
)


class TroubleshootRewriterService:
    """Orchestrates conversational query rewriting and ATA manual chunk segmentation."""

    def __init__(self, chunking_policy: dict[str, Any] | None = None) -> None:
        cfg = chunking_policy or {}
        self.max_chunk_chars = int(cfg.get("max_chunk_chars", 260))
        self.overlap_chars = int(cfg.get("overlap_chars", 40))
        self.min_chunk_chars = int(cfg.get("min_chunk_chars", 24))

    def rewrite_dialogue(
        self,
        turns: Sequence[DialogueTurn | dict[str, Any]],
    ) -> RewrittenTroubleshootQuery:
        typed_turns = [
            item if isinstance(item, DialogueTurn) else DialogueTurn.from_dict(item) for item in turns
        ]
        return rewrite_troubleshoot_dialogue(typed_turns)

    def rewrite_single(self, query_text: str) -> RewrittenTroubleshootQuery:
        return rewrite_troubleshoot_dialogue([DialogueTurn(role="user", text=query_text)])

    def normalize_text(self, raw_text: str) -> NormalizedTextMap:
        return normalize_with_offset_map(raw_text)

    def segment_manual(
        self,
        doc_id: str,
        raw_text: str,
        default_ata: str,
    ) -> list[ManualChunkSpan]:
        return segment_manual_with_offsets(
            doc_id=doc_id,
            raw_text=raw_text,
            default_ata=default_ata,
            max_chunk_chars=self.max_chunk_chars,
            overlap_chars=self.overlap_chars,
            min_chunk_chars=self.min_chunk_chars,
        )

    def tokenize(self, text: str) -> tuple[str, ...]:
        return tokenize_aviation_text(text)

    def verify_span_alignment(self, raw_text: str, chunk: ManualChunkSpan) -> bool:
        """Verify chunk and sentence character offsets match raw_text verbatim."""
        if raw_text[chunk.orig_start : chunk.orig_end] != chunk.raw_excerpt:
            return False
        for sent in chunk.sentences:
            if raw_text[sent.orig_start : sent.orig_end] != sent.raw_excerpt:
                return False
        return True
