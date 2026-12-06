"""Multi-turn maintenance query rewriter, ATA splitter, and exact raw-offset mapper."""

from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from aviation_rag_guard.troubleshoot_rewriter.contracts import (
    DialogueTurn,
    ManualChunkSpan,
    NormalizedTextMap,
    RewrittenTroubleshootQuery,
    SentenceOffsetSpan,
)

INVISIBLE_CHARS = frozenset({"\ufeff", "\u200b", "\u200c", "\u200d", "\u2060", "\x00"})

ATA_PATTERN = re.compile(r"(?:ATA\s*)?(\d{2}-\d{2}(?:-\d{2})?)", re.IGNORECASE)
AIRCRAFT_PATTERN = re.compile(
    r"\b(A319|A320|A321|A330|A350|B737NG|B737MAX|B737|B747|B777|B787|C919|ARJ21)\b",
    re.IGNORECASE,
)
PART_CODE_PATTERN = re.compile(
    r"\b(?:AD-\d{4}-\d{2}-\d{2}|AMM-\d{2}-\d{2}-\d{2}-R\d+|SB-[A-Z0-9-]+|"
    r"NAS\d{4}-\d{3}|\d{4}[A-Z]{2}|[A-Z]\d{3}|PTU|IDG|BSCU|APU|ECAM|CFDIU|HYD|PSI)\b",
    re.IGNORECASE,
)
TAIL_PATTERN = re.compile(r"\bB-\d{4}\b", re.IGNORECASE)
COMPONENT_TERMS: tuple[str, ...] = (
    "压力开关",
    "歧管止回阀",
    "止回阀",
    "刹车计量活门",
    "防滞伺服阀",
    "引气活门",
    "引气负载控制活门",
    "燃油增压泵",
    "滑油冷却器",
    "轮速传感器",
    "电动泵",
    "密封圈",
    "绿系统",
    "黄系统",
)
ANAPHORA_MARKERS: tuple[str, ...] = (
    "它",
    "该部件",
    "该阀门",
    "该活门",
    "该开关",
    "那个",
    "这个",
    "前序",
    "同章节",
    "上述",
    "旧通告",
)
TOKEN_ALNUM_RE = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*", re.IGNORECASE)
TOKEN_STOPWORDS = frozenset({"ata", "00", "r1", "r2", "r3", "r4", "rev"})
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?\n]+(?:[。！？!?]|(?=\n)|$)")


def normalize_with_offset_map(raw_text: str) -> NormalizedTextMap:
    """Normalize BOM/CRLF/fullwidth/whitespace while tracking exact raw char spans."""
    out_chars: list[str] = []
    orig_starts: list[int] = []
    orig_ends: list[int] = []
    stripped_controls = 0
    idx = 0
    total = len(raw_text)

    while idx < total:
        ch = raw_text[idx]
        if ch in INVISIBLE_CHARS:
            stripped_controls += 1
            idx += 1
            continue

        if ch == "\r":
            end_idx = idx + 2 if (idx + 1 < total and raw_text[idx + 1] == "\n") else idx + 1
            if out_chars and out_chars[-1] == "\n":
                orig_ends[-1] = end_idx
            else:
                out_chars.append("\n")
                orig_starts.append(idx)
                orig_ends.append(end_idx)
            idx = end_idx
            continue

        if ch == "\n":
            if out_chars and out_chars[-1] == "\n":
                orig_ends[-1] = idx + 1
            else:
                out_chars.append("\n")
                orig_starts.append(idx)
                orig_ends.append(idx + 1)
            idx += 1
            continue

        if ch in {" ", "\t", "\u3000", "\xa0"}:
            if not out_chars or out_chars[-1] in {" ", "\n"}:
                if out_chars and out_chars[-1] == " ":
                    orig_ends[-1] = idx + 1
                stripped_controls += 1
            else:
                out_chars.append(" ")
                orig_starts.append(idx)
                orig_ends.append(idx + 1)
            idx += 1
            continue

        mapped = unicodedata.normalize("NFKC", ch)
        if not mapped:
            stripped_controls += 1
            idx += 1
            continue
        for sub_ch in mapped:
            if sub_ch in INVISIBLE_CHARS:
                stripped_controls += 1
                continue
            if sub_ch == " ":
                if out_chars and out_chars[-1] not in {" ", "\n"}:
                    out_chars.append(" ")
                    orig_starts.append(idx)
                    orig_ends.append(idx + 1)
                elif out_chars and out_chars[-1] == " ":
                    orig_ends[-1] = idx + 1
            else:
                out_chars.append(sub_ch)
                orig_starts.append(idx)
                orig_ends.append(idx + 1)
        idx += 1

    while out_chars and out_chars[-1] in {" ", "\n"}:
        out_chars.pop()
        orig_starts.pop()
        orig_ends.pop()

    return NormalizedTextMap(
        raw_text=raw_text,
        normalized_text="".join(out_chars),
        orig_starts=tuple(orig_starts),
        orig_ends=tuple(orig_ends),
        stripped_control_count=stripped_controls,
    )


def tokenize_aviation_text(text: str) -> tuple[str, ...]:
    """Tokenize mixed English aviation codes, ATA tags, and Chinese CJK terms/bigrams."""
    norm = unicodedata.normalize("NFKC", text).lower()
    tokens: list[str] = []

    for match in TOKEN_ALNUM_RE.finditer(norm):
        tok = match.group(0).strip("-_.")
        if tok and tok not in TOKEN_STOPWORDS:
            tokens.append(tok)
            if "-" in tok:
                for piece in tok.split("-"):
                    if len(piece) >= 2 and piece not in TOKEN_STOPWORDS:
                        tokens.append(piece)

    for term in COMPONENT_TERMS:
        if term in norm:
            tokens.append(term)

    for run in CJK_RUN_RE.findall(norm):
        if len(run) == 1:
            tokens.append(run)
        else:
            for pos in range(len(run) - 1):
                tokens.append(run[pos : pos + 2])
    return tuple(tokens)


def extract_domain_signals(text: str) -> tuple[str | None, str | None, list[str]]:
    """Extract aircraft type, ATA chapter, and aviation component/part identifiers."""
    norm = unicodedata.normalize("NFKC", text)
    ac_match = AIRCRAFT_PATTERN.search(norm)
    aircraft = ac_match.group(1).upper() if ac_match else None

    ata_match = ATA_PATTERN.search(norm)
    ata = ata_match.group(1) if ata_match else None
    if ata and len(ata) == 5:
        ata = f"{ata}-00"

    entities: list[str] = []
    for match in TAIL_PATTERN.finditer(norm):
        val = match.group(0).upper()
        if val not in entities:
            entities.append(val)
    for match in PART_CODE_PATTERN.finditer(norm):
        val = match.group(0).upper()
        if val not in entities:
            entities.append(val)
    for term in COMPONENT_TERMS:
        if term in norm and term not in entities:
            entities.append(term)
    return aircraft, ata, entities


def rewrite_troubleshoot_dialogue(turns: Sequence[DialogueTurn]) -> RewrittenTroubleshootQuery:
    """Resolve coreferences and carry aircraft/ATA/component context across maintenance turns."""
    user_turns = [turn for turn in turns if turn.role == "user" and turn.text.strip()]
    if not user_turns:
        return RewrittenTroubleshootQuery(
            original_query="",
            rewritten_query="",
            inferred_aircraft=None,
            inferred_ata=None,
            carried_entities=(),
            resolved_pronouns=(),
            query_tokens=(),
            turn_count=len(turns),
        )

    latest_raw = user_turns[-1].text.strip()
    latest_norm = normalize_with_offset_map(latest_raw).normalized_text
    latest_ac, latest_ata, latest_entities = extract_domain_signals(latest_norm)

    hist_aircraft: str | None = None
    hist_ata: str | None = None
    hist_entities: list[str] = []
    for turn in turns[:-1]:
        ac, ata, ents = extract_domain_signals(turn.text)
        if ac:
            hist_aircraft = ac
        if ata:
            hist_ata = ata
        for ent in ents:
            if ent not in hist_entities:
                hist_entities.append(ent)

    inferred_aircraft = latest_ac or hist_aircraft
    inferred_ata = latest_ata or hist_ata

    resolved_pronouns = tuple(marker for marker in ANAPHORA_MARKERS if marker in latest_norm)
    carried: list[str] = []
    if (resolved_pronouns or latest_ac is None or latest_ata is None) and hist_entities:
        for ent in hist_entities:
            if ent not in latest_entities and ent not in carried:
                carried.append(ent)

    prefix_parts: list[str] = []
    if inferred_aircraft and latest_ac is None:
        prefix_parts.append(inferred_aircraft)
    if inferred_ata and latest_ata is None:
        prefix_parts.append(f"ATA {inferred_ata}")
    if carried:
        prefix_parts.append(" ".join(carried[:5]))

    rewritten = f"{' '.join(prefix_parts)} {latest_norm}".strip() if prefix_parts else latest_norm
    tokens = tokenize_aviation_text(rewritten)
    all_carried = tuple(dict.fromkeys([*carried, *latest_entities]))
    return RewrittenTroubleshootQuery(
        original_query=latest_raw,
        rewritten_query=rewritten,
        inferred_aircraft=inferred_aircraft,
        inferred_ata=inferred_ata,
        carried_entities=all_carried,
        resolved_pronouns=resolved_pronouns,
        query_tokens=tokens,
        turn_count=len(turns),
    )


def _extract_sentences(text_map: NormalizedTextMap, span_start: int, span_end: int) -> tuple[SentenceOffsetSpan, ...]:
    sub = text_map.normalized_text[span_start:span_end]
    sentences: list[SentenceOffsetSpan] = []
    for s_idx, match in enumerate(SENTENCE_SPLIT_RE.finditer(sub)):
        raw_seg = match.group(0)
        lead_ws = len(raw_seg) - len(raw_seg.lstrip(" \n"))
        trail_ws = len(raw_seg) - len(raw_seg.rstrip(" \n"))
        seg_start = span_start + match.start() + lead_ws
        seg_end = span_start + match.end() - trail_ws
        if seg_start >= seg_end:
            continue
        orig_s, orig_e = text_map.project_span(seg_start, seg_end)
        sentences.append(
            SentenceOffsetSpan(
                sentence_index=s_idx,
                normalized_sentence=text_map.normalized_text[seg_start:seg_end],
                orig_start=orig_s,
                orig_end=orig_e,
                raw_excerpt=text_map.raw_text[orig_s:orig_e],
            )
        )
    return tuple(sentences)


def segment_manual_with_offsets(
    doc_id: str,
    raw_text: str,
    default_ata: str,
    max_chunk_chars: int = 260,
    overlap_chars: int = 40,
    min_chunk_chars: int = 24,
) -> list[ManualChunkSpan]:
    """Segment raw manual text along ATA headings/sentences with exact original char offsets."""
    text_map = normalize_with_offset_map(raw_text)
    norm = text_map.normalized_text
    if not norm:
        return []

    safe_max = max(48, int(max_chunk_chars))
    safe_overlap = max(0, min(int(overlap_chars), safe_max // 2))
    safe_min = max(1, int(min_chunk_chars))

    # Locate ATA section boundaries inside normalized text
    section_starts: list[tuple[int, str]] = []
    for match in re.finditer(r"(?:^|\n)\s*ATA\s*(\d{2}-\d{2}(?:-\d{2})?)", norm, re.IGNORECASE):
        pos = match.start()
        if norm[pos : pos + 1] == "\n":
            pos += 1
        ata_code = match.group(1)
        if len(ata_code) == 5:
            ata_code = f"{ata_code}-00"
        if not section_starts or pos > section_starts[-1][0]:
            section_starts.append((pos, ata_code))

    if not section_starts:
        sections = [(0, len(norm), default_ata)]
    else:
        sections = []
        if section_starts[0][0] > 0:
            sections.append((0, section_starts[0][0], default_ata))
        for idx_sec, (sec_pos, ata_code) in enumerate(section_starts):
            sec_end = section_starts[idx_sec + 1][0] if idx_sec + 1 < len(section_starts) else len(norm)
            sections.append((sec_pos, sec_end, ata_code))

    chunks: list[ManualChunkSpan] = []
    chunk_seq = 0
    for sec_start, sec_end, sec_ata in sections:
        cursor = sec_start
        while cursor < sec_end:
            window_end = min(cursor + safe_max, sec_end)
            if window_end < sec_end:
                # Prefer breaking at sentence punctuation near the end of window
                cut = -1
                for punct in ("。", "！", "？", "\n", "；", "."):
                    pos_p = norm.rfind(punct, cursor + safe_min, window_end)
                    if pos_p > cut:
                        cut = pos_p + 1
                if cut > cursor:
                    window_end = cut

            trim_start = cursor
            while trim_start < window_end and norm[trim_start] in {" ", "\n"}:
                trim_start += 1
            trim_end = window_end
            while trim_end > trim_start and norm[trim_end - 1] in {" ", "\n"}:
                trim_end -= 1

            if trim_end > trim_start:
                orig_s, orig_e = text_map.project_span(trim_start, trim_end)
                chunk_norm = norm[trim_start:trim_end]
                sentences = _extract_sentences(text_map, trim_start, trim_end)
                chunks.append(
                    ManualChunkSpan(
                        chunk_id=f"{doc_id}#c{chunk_seq:03d}",
                        doc_id=doc_id,
                        ata_chapter=sec_ata,
                        normalized_text=chunk_norm,
                        norm_start=trim_start,
                        norm_end=trim_end,
                        orig_start=orig_s,
                        orig_end=orig_e,
                        raw_excerpt=raw_text[orig_s:orig_e],
                        tokens=tokenize_aviation_text(chunk_norm),
                        sentences=sentences,
                    )
                )
                chunk_seq += 1

            if window_end >= sec_end:
                break
            next_cursor = max(cursor + 1, window_end - safe_overlap)
            if sec_end - next_cursor < safe_min and window_end < sec_end:
                next_cursor = window_end
            cursor = next_cursor

    return chunks
