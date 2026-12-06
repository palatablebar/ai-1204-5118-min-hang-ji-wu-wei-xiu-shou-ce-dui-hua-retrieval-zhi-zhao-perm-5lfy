"""Service facade for sentence-level citation verification and answer sheet synthesis."""

from __future__ import annotations

from typing import Any, Mapping

from aviation_rag_guard.grounded_cite_synth.cite_synthesizer import (
    synthesize_grounded_sheet,
    verify_raw_slice_offset,
    verify_sheet_citations,
)
from aviation_rag_guard.grounded_cite_synth.contracts import TroubleshootingAnswerSheet
from aviation_rag_guard.superseded_doc_prune.contracts import PrunedEvidenceBundle
from aviation_rag_guard.troubleshoot_rewriter.contracts import RewrittenTroubleshootQuery


class GroundedCiteSynthService:
    """Generates offset-verified maintenance answer sheets or explicit structured refusals."""

    def __init__(self, synthesis_policy: Mapping[str, Any] | None = None) -> None:
        self.synthesis_policy = dict(synthesis_policy or {})

    def synthesize(
        self,
        query: RewrittenTroubleshootQuery,
        pruned_bundle: PrunedEvidenceBundle,
        raw_text_by_doc: Mapping[str, str],
        auth_empty_reason: str | None = None,
    ) -> TroubleshootingAnswerSheet:
        return synthesize_grounded_sheet(
            query=query,
            pruned_bundle=pruned_bundle,
            raw_text_by_doc=raw_text_by_doc,
            auth_empty_reason=auth_empty_reason,
            synthesis_policy=self.synthesis_policy,
        )

    def verify_sheet(
        self,
        sheet: TroubleshootingAnswerSheet,
        raw_text_by_doc: Mapping[str, str],
    ) -> tuple[bool, list[str]]:
        return verify_sheet_citations(sheet, raw_text_by_doc)

    def verify_offset(
        self,
        raw_text: str,
        orig_start: int,
        orig_end: int,
        expected_excerpt: str,
    ) -> bool:
        return verify_raw_slice_offset(raw_text, orig_start, orig_end, expected_excerpt)
