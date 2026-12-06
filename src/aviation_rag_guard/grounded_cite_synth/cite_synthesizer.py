"""Sentence-level offset verification and traceable troubleshooting sheet synthesizer."""

from __future__ import annotations

from typing import Any, Mapping

from aviation_rag_guard.grounded_cite_synth.contracts import (
    GroundedStepClaim,
    TroubleshootingAnswerSheet,
    VerifiedCitation,
)
from aviation_rag_guard.query_caliber import CALIBER_HISTORICAL_AUDIT
from aviation_rag_guard.superseded_doc_prune.contracts import (
    PrunedEvidenceBundle,
    RetainedEvidenceItem,
)
from aviation_rag_guard.troubleshoot_rewriter.contracts import (
    RewrittenTroubleshootQuery,
    SentenceOffsetSpan,
)


def _sentence_overlap_score(sentence: SentenceOffsetSpan, query_tokens: tuple[str, ...]) -> float:
    if not query_tokens or not sentence.normalized_sentence:
        return 0.0
    lowered = sentence.normalized_sentence.lower()
    hits = sum(1 for tok in set(query_tokens) if tok and tok in lowered)
    return hits / max(1, len(set(query_tokens)))


def verify_raw_slice_offset(
    raw_text: str,
    orig_start: int,
    orig_end: int,
    expected_excerpt: str,
) -> bool:
    """Verify [orig_start:orig_end] slices raw_text to the exact quoted excerpt."""
    if orig_start < 0 or orig_end > len(raw_text) or orig_start >= orig_end:
        return False
    return raw_text[orig_start:orig_end] == expected_excerpt


def _select_best_sentence(
    item: RetainedEvidenceItem,
    query: RewrittenTroubleshootQuery,
) -> tuple[int, int, str, str]:
    """Select highest-overlap sentence inside a retained chunk, preserving exact raw offsets."""
    sentences = item.hit.chunk.sentences
    if not sentences:
        chunk = item.hit.chunk
        return (chunk.orig_start, chunk.orig_end, chunk.raw_excerpt, chunk.normalized_text)

    scored = sorted(
        sentences,
        key=lambda sent: (
            -_sentence_overlap_score(sent, query.query_tokens),
            sent.sentence_index,
        ),
    )
    best = scored[0]
    return (best.orig_start, best.orig_end, best.raw_excerpt, best.normalized_sentence)


def _build_pruned_notices(pruned_bundle: PrunedEvidenceBundle) -> tuple[str, ...]:
    historical = pruned_bundle.query_caliber == CALIBER_HISTORICAL_AUDIT
    notices: list[str] = []
    seen: set[str] = set()
    for dropped in pruned_bundle.pruned:
        if dropped.doc_id in seen:
            continue
        seen.add(dropped.doc_id)
        if historical:
            if dropped.prune_reason == "NOT_YET_EFFECTIVE":
                notices.append(
                    f"审计回放已隔离修订 {dropped.doc_id}（原因：{dropped.prune_reason}，"
                    "该修订在回放时点之后才生效，不得混入历史依据）"
                )
            else:
                notices.append(
                    f"审计回放未召回条目 {dropped.doc_id}（原因：{dropped.prune_reason}，"
                    "不属于回放时点原有效窗口内的统领版本）"
                )
            continue
        if dropped.replacement_bulletin_id:
            notices.append(
                f"已过滤作废/失效条目 {dropped.doc_id}（原因：{dropped.prune_reason}，现行替代版本：{dropped.replacement_bulletin_id}）"
            )
        else:
            notices.append(
                f"已过滤作废/失效条目 {dropped.doc_id}（原因：{dropped.prune_reason}，当前无有效现行替代正文）"
            )
    return tuple(notices)


def synthesize_grounded_sheet(
    query: RewrittenTroubleshootQuery,
    pruned_bundle: PrunedEvidenceBundle,
    raw_text_by_doc: Mapping[str, str],
    auth_empty_reason: str | None = None,
    synthesis_policy: Mapping[str, Any] | None = None,
) -> TroubleshootingAnswerSheet:
    """Synthesize a strictly grounded troubleshooting sheet or explicit refusal."""
    policy = synthesis_policy or {}
    max_citations = max(1, int(policy.get("max_citations_per_answer", 4)))
    min_score = float(policy.get("min_evidence_score", 0.005))
    require_exact_offset = bool(policy.get("require_exact_offset_match", True))
    historical = pruned_bundle.query_caliber == CALIBER_HISTORICAL_AUDIT
    caliber = pruned_bundle.query_caliber

    notices = _build_pruned_notices(pruned_bundle)

    if auth_empty_reason and auth_empty_reason.startswith("EMPTY_AUTHORIZED_CORPUS"):
        return TroubleshootingAnswerSheet(
            mechanic_id=pruned_bundle.mechanic_id,
            as_of_utc=pruned_bundle.as_of_utc,
            epoch=pruned_bundle.epoch,
            acl_edition=pruned_bundle.acl_edition,
            config_hash=pruned_bundle.config_hash,
            query_original=query.original_query,
            query_rewritten=query.rewritten_query,
            status="REFUSED_UNAUTHORIZED",
            refusal_reason=auth_empty_reason,
            summary_text=f"拒答：当前机务人员授权集合为空（{auth_empty_reason}），禁止访问未授权机型或密级维修手册。",
            steps=(),
            citations=(),
            pruned_superseded_notice=notices,
            all_offsets_verified=True,
            query_caliber=caliber,
        )

    citations: list[VerifiedCitation] = []
    steps: list[GroundedStepClaim] = []
    used_spans: set[tuple[str, int, int]] = set()

    for item in pruned_bundle.retained:
        if len(citations) >= max_citations:
            break
        if item.hit.rrf_score < min_score:
            continue
        if not historical and item.bulletin.status != "ACTIVE":
            # Live troubleshooting: only currently ACTIVE bulletins may be cited.
            continue

        doc_id = item.bulletin.bulletin_id
        raw_doc = raw_text_by_doc.get(doc_id)
        if raw_doc is None:
            continue

        orig_start, orig_end, raw_excerpt, norm_excerpt = _select_best_sentence(item, query)
        span_key = (doc_id, orig_start, orig_end)
        if span_key in used_spans:
            continue

        offset_ok = verify_raw_slice_offset(raw_doc, orig_start, orig_end, raw_excerpt)
        if require_exact_offset and not offset_ok:
            continue

        used_spans.add(span_key)
        tag = f"[C{len(citations) + 1}]"
        is_historical_governing = historical and item.validity_verdict in (
            "HISTORICAL_GOVERNING_REVISION",
            "HISTORICAL_ACTIVE_WINDOW",
        )
        citation = VerifiedCitation(
            citation_tag=tag,
            doc_id=doc_id,
            revision_no=item.bulletin.revision_no,
            aircraft_type=item.bulletin.aircraft_type,
            ata_chapter=item.hit.ata_chapter,
            chunk_id=item.hit.chunk_id,
            orig_start=orig_start,
            orig_end=orig_end,
            raw_excerpt=raw_excerpt,
            normalized_excerpt=norm_excerpt,
            offset_verified=offset_ok,
            historical_governing=is_historical_governing,
        )
        citations.append(citation)
        if historical:
            step_statement = (
                f"{tag} 审计回放时点 {pruned_bundle.as_of_utc} 的统领版本 {doc_id}"
                f"（Rev.{item.bulletin.revision_no}，{item.bulletin.aircraft_type} "
                f"ATA {item.hit.ata_chapter}，原有效窗口 "
                f"[{item.bulletin.effective_from}, {item.bulletin.effective_until or 'INF'})）：{norm_excerpt}"
            )
        else:
            step_statement = (
                f"{tag} 依据现行 {doc_id}（Rev.{item.bulletin.revision_no}，{item.bulletin.aircraft_type} "
                f"ATA {item.hit.ata_chapter}）：{norm_excerpt}"
            )
        steps.append(
            GroundedStepClaim(
                step_index=len(steps) + 1,
                statement=step_statement,
                citation_tags=(tag,),
                doc_id=doc_id,
                orig_start=orig_start,
                orig_end=orig_end,
                verified=offset_ok,
            )
        )

    if not citations:
        if not pruned_bundle.retained and pruned_bundle.pruned:
            if historical:
                status = "REFUSED_HISTORICAL_NO_GOVERNING_REVISION"
                reason = "NO_GOVERNING_REVISION_INSIDE_ORIGINAL_WINDOW"
                summary = (
                    "拒答：审计回放时点原有效窗口内不存在可召回的统领版本，"
                    "且回放时点之后才生效的修订严禁混入历史复盘依据。"
                )
            else:
                status = "REFUSED_ONLY_SUPERSEDED"
                reason = "ALL_MATCHING_BULLETINS_SUPERSEDED_OR_OUT_OF_WINDOW"
                summary = (
                    "拒答：命中条目均已作废、被替代或超出查询生效时间窗，严禁引用废止通告生成排故建议。"
                )
        else:
            status = "REFUSED_NO_VALID_EVIDENCE"
            reason = (
                "CITATION_VERIFICATION_FAILED"
                if pruned_bundle.retained
                else (auth_empty_reason or "NO_VERIFIED_ACTIVE_EVIDENCE")
            )
            summary = "拒答：在当前机务授权范围与有效版本内未找到可核验的排故依据，请人工核对适航指令库。"
        return TroubleshootingAnswerSheet(
            mechanic_id=pruned_bundle.mechanic_id,
            as_of_utc=pruned_bundle.as_of_utc,
            epoch=pruned_bundle.epoch,
            acl_edition=pruned_bundle.acl_edition,
            config_hash=pruned_bundle.config_hash,
            query_original=query.original_query,
            query_rewritten=query.rewritten_query,
            status=status,
            refusal_reason=reason,
            summary_text=summary,
            steps=(),
            citations=(),
            pruned_superseded_notice=notices,
            all_offsets_verified=True,
            query_caliber=caliber,
        )

    all_verified = all(c.offset_verified for c in citations) and all(s.verified for s in steps)
    cited_labels = "、".join(f"{c.doc_id}(R{c.revision_no})" for c in citations)
    if historical:
        summary_lines = [
            f"审计回放已按回放时点 {pruned_bundle.as_of_utc} 召回 {len(steps)} 条原有效窗口内统领版本依据（{cited_labels}），"
            "回放时点之后生效的修订均未混入。"
        ]
        if notices:
            summary_lines.append(f"本次回放已隔离 {len(notices)} 项窗外/未生效/废止条目。")
    else:
        summary_lines = [
            f"已依据现行有效授权手册（{cited_labels}）生成 {len(steps)} 条可溯源排故核验项。"
        ]
        if notices:
            summary_lines.append(f"本次已自动拦截 {len(notices)} 项作废/失效通告。")
    summary_text = " ".join(summary_lines)

    return TroubleshootingAnswerSheet(
        mechanic_id=pruned_bundle.mechanic_id,
        as_of_utc=pruned_bundle.as_of_utc,
        epoch=pruned_bundle.epoch,
        acl_edition=pruned_bundle.acl_edition,
        config_hash=pruned_bundle.config_hash,
        query_original=query.original_query,
        query_rewritten=query.rewritten_query,
        status="ANSWERED",
        refusal_reason=None,
        summary_text=summary_text,
        steps=tuple(steps),
        citations=tuple(citations),
        pruned_superseded_notice=notices,
        all_offsets_verified=all_verified,
        query_caliber=caliber,
    )


def verify_sheet_citations(
    sheet: TroubleshootingAnswerSheet,
    raw_text_by_doc: Mapping[str, str],
) -> tuple[bool, list[str]]:
    """Independently re-verify every citation slice and step linkage in an answer sheet."""
    errors: list[str] = []
    cite_by_tag = {cite.citation_tag: cite for cite in sheet.citations}

    for cite in sheet.citations:
        raw_doc = raw_text_by_doc.get(cite.doc_id)
        if raw_doc is None:
            errors.append(f"missing raw text for cited doc {cite.doc_id}")
            continue
        if not verify_raw_slice_offset(raw_doc, cite.orig_start, cite.orig_end, cite.raw_excerpt):
            errors.append(
                f"offset mismatch for {cite.citation_tag} ({cite.doc_id}[{cite.orig_start}:{cite.orig_end}])"
            )

    for step in sheet.steps:
        if not step.citation_tags:
            errors.append(f"step {step.step_index} carries no citation tags")
        for tag in step.citation_tags:
            if tag not in cite_by_tag:
                errors.append(f"step {step.step_index} references unknown citation tag {tag}")

    if sheet.status == "ANSWERED" and not sheet.citations:
        errors.append("ANSWERED status requires at least one verified citation")

    return (len(errors) == 0, errors)
