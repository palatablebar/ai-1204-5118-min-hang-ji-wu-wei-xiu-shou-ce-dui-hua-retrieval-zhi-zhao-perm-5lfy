"""Unit tests for M1 troubleshoot_rewriter (coreference, ATA splitting,  offsets)."""

from __future__ import annotations

import unittest

from aviation_rag_guard.troubleshoot_rewriter import (
    DialogueTurn,
    TroubleshootRewriterService,
)


class TestTroubleshootRewriter(unittest.TestCase):
    def setUp(self) -> None:
        self.service = TroubleshootRewriterService(
            {"max_chunk_chars": 140, "overlap_chars": 24, "min_chunk_chars": 20}
        )

    def test_dirty_bom_crlf_fullwidth_offset_exact_alignment(self) -> None:
        """BOM, CRLF, zero-width, and fullwidth text preserves exact raw offsets."""
        raw = (
            "\ufeffＡＴＡ　２９－１１－００\r\n"
            "\u200b现行修订通告：处理绿系统 PTU 告警时，必须拆检歧管止回阀 3082GM。\r\n"
            "最终复紧力矩按　24 N·m　执行并完成保压测试。\r\n"
        )
        chunks = self.service.segment_manual("AD-DIRTY-01", raw, default_ata="29-11-00")
        self.assertGreaterEqual(len(chunks), 1)
        for chunk in chunks:
            self.assertEqual(raw[chunk.orig_start : chunk.orig_end], chunk.raw_excerpt)
            self.assertTrue(self.service.verify_span_alignment(raw, chunk))
            self.assertGreaterEqual(len(chunk.sentences), 1)
            for sent in chunk.sentences:
                self.assertEqual(raw[sent.orig_start : sent.orig_end], sent.raw_excerpt)
                self.assertNotIn("\ufeff", sent.normalized_sentence)
                self.assertNotIn("\u200b", sent.normalized_sentence)
                self.assertNotIn("\r", sent.normalized_sentence)

    def test_multiturn_coreference_and_ata_carryover(self) -> None:
        """Multi-turn follow-up pronouns inherit aircraft type, ATA chapter, and part codes."""
        turns = [
            DialogueTurn(
                role="user",
                text="B-6821 号 A320 出现 ATA 29-11-00 绿系统 PTU 频繁切入，压力开关 4021GM 异常。",
            ),
            DialogueTurn(role="assistant", text="请核对绿黄双系统压力读数。"),
            DialogueTurn(role="user", text="它能直接复位吗？那个歧管止回阀复紧力矩是多少？"),
        ]
        rewritten = self.service.rewrite_dialogue(turns)
        self.assertEqual(rewritten.inferred_aircraft, "A320")
        self.assertEqual(rewritten.inferred_ata, "29-11-00")
        self.assertIn("它", rewritten.resolved_pronouns)
        self.assertIn("那个", rewritten.resolved_pronouns)
        self.assertIn("A320", rewritten.rewritten_query)
        self.assertIn("29-11-00", rewritten.rewritten_query)
        self.assertIn("4021GM", rewritten.carried_entities)

    def test_ata_chapter_boundary_segmentation(self) -> None:
        """Manual containing multiple ATA headings splits cleanly by chapter code."""
        raw = (
            "ATA 29-11-00 绿系统液压泵压力检查规范。测量地面电动泵出口压力。\n"
            "ATA 32-42-05 刹车计量活门排故程序。检查双通道防滞伺服阀力矩。"
        )
        chunks = self.service.segment_manual("AMM-MULTI-ATA", raw, default_ata="00-00-00")
        atas = [chunk.ata_chapter for chunk in chunks]
        self.assertIn("29-11-00", atas)
        self.assertIn("32-42-05", atas)
        for chunk in chunks:
            self.assertEqual(raw[chunk.orig_start : chunk.orig_end], chunk.raw_excerpt)

    def test_sliding_window_long_manual_preserves_offsets(self) -> None:
        """Long manual produces overlapping sliding chunks whose raw offsets remain exact."""
        sentences = [
            f"第{i}步：检查 A320 绿系统歧管止回阀 3082GM 滤网与密封圈 NAS1611-014 磨损状态，力矩 24 N·m。"
            for i in range(1, 8)
        ]
        raw = "ATA 29-11-00\r\n" + "".join(sentences)
        chunks = self.service.segment_manual("AMM-LONG-29", raw, default_ata="29-11-00")
        self.assertGreaterEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertTrue(self.service.verify_span_alignment(raw, chunk))
            self.assertGreater(chunk.orig_end, chunk.orig_start)

    def test_aviation_tokenizer_extracts_codes_and_cjk_bigrams(self) -> None:
        """Tokenizer preserves part numbers, ATA hyphen splits, and Chinese bigrams."""
        tokens = self.service.tokenize("A320 ATA 29-11-00 压力开关 4021GM AD-2026-04-11")
        self.assertIn("a320", tokens)
        self.assertIn("29-11-00", tokens)
        self.assertIn("4021gm", tokens)
        self.assertIn("ad-2026-04-11", tokens)
        self.assertIn("压力开关", tokens)
        self.assertIn("压力", tokens)

    def test_empty_and_invisible_only_inputs_are_safe(self) -> None:
        """Empty turns or control-char-only text return empty results without crashing."""
        rewritten = self.service.rewrite_dialogue([DialogueTurn(role="assistant", text="仅系统提示")])
        self.assertEqual(rewritten.rewritten_query, "")
        self.assertEqual(rewritten.query_tokens, ())

        chunks = self.service.segment_manual("EMPTY-DOC", "\ufeff\u200b   \r\n\t", default_ata="29-11-00")
        self.assertEqual(chunks, [])


if __name__ == "__main__":
    unittest.main()
