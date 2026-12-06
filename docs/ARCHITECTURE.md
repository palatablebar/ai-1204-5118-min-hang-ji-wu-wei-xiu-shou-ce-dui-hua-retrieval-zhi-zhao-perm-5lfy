# 架构与核心设计 · 民航机务维修手册对话检索与执照权限版本失效（`aviation_rag_guard`）

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `troubleshoot_rewriter` | 多轮排故追问指代补全、ATA 章节边界切分与原文字符级 Offset 精确映射 | `src/aviation_rag_guard/troubleshoot_rewriter/contracts.py` `src/aviation_rag_guard/troubleshoot_rewriter/span_rewriter.py` `src/aviation_rag_guard/troubleshoot_rewriter/service.py` | `tests/test_troubleshoot_rewriter.py` |
| `license_acl_precheck` | 机务机型执照、类别、密级与航站 ACL 检索前置强过滤及单条/拼批不变性隔离 | `src/aviation_rag_guard/license_acl_precheck/contracts.py` `src/aviation_rag_guard/license_acl_precheck/acl_gate.py` `src/aviation_rag_guard/license_acl_precheck/service.py` | `tests/test_license_acl_precheck.py` |
| `bulletin_epoch_index` | SQLite WAL 适航通告修订链乐观锁版本推进、生效时间窗冲突拦截与配置哈希指纹 | `src/aviation_rag_guard/bulletin_epoch_index/contracts.py` `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py` `src/aviation_rag_guard/bulletin_epoch_index/service.py` | `tests/test_bulletin_epoch_index.py` |
| `manual_hybrid_fetch` | 授权子集内 BM25 + 语义向量 RRF 秩融合检索、数值稳定归一、空授权安全返回与缓存版本失效 | `src/aviation_rag_guard/manual_hybrid_fetch/contracts.py` `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py` `src/aviation_rag_guard/manual_hybrid_fetch/service.py` | `tests/test_manual_hybrid_fetch.py` |
| `superseded_doc_prune` | 按查询时点裁剪已作废、被替代、撤销、草稿及未生效/过期通告片段并追踪替代链路 | `src/aviation_rag_guard/superseded_doc_prune/contracts.py` `src/aviation_rag_guard/superseded_doc_prune/validity_pruner.py` `src/aviation_rag_guard/superseded_doc_prune/service.py` | `tests/test_superseded_doc_prune.py` |
| `grounded_cite_synth` | 逐句原文偏移核验与可溯源排故答复单合成，授权为空或仅命中作废条目时显式拒答 | `src/aviation_rag_guard/grounded_cite_synth/contracts.py` `src/aviation_rag_guard/grounded_cite_synth/cite_synthesizer.py` `src/aviation_rag_guard/grounded_cite_synth/service.py` | `tests/test_grounded_cite_synth.py` |
| `airworthy_qa_ledger` | 排故问答权限与版本溯源审计台账持久化、原子 JSON 导出及零越权零废止守恒核验 | `src/aviation_rag_guard/airworthy_qa_ledger/contracts.py` `src/aviation_rag_guard/airworthy_qa_ledger/audit_recorder.py` `src/aviation_rag_guard/airworthy_qa_ledger/service.py` | `tests/test_airworthy_qa_ledger.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 并发修改适航通告修订链或 ACL 版本时，基于过期 `expected_epoch` 的覆盖写入在 SQLite `BEGIN IMMEDIATE` 事务内被拒绝并抛出 `StaleEpochConflictError` | `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:178` | `tests/test_bulletin_epoch_index.py::TestBulletinEpochIndex::test_stale_epoch_optimistic_lock_rejected` |
| INV-02 | 同一文档族内逆序区间（`effective_from >= effective_until`）或重叠 `ACTIVE` 生效时间窗被拦截并抛出 `EffectiveWindowConflictError` | `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:34`, `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:186` | `tests/test_bulletin_epoch_index.py::TestBulletinEpochIndex::test_overlapping_and_inverted_effective_windows_rejected` |
| INV-03 | 混合打分与归一化防 `NaN`/`Inf`/极大值溢出与全常数分母除零，通过有限值净化、安全 min-max 与平移 softmax 保持稳定 | `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:26`, `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:54` | `tests/test_manual_hybrid_fetch.py::TestManualHybridFetch::test_nan_inf_and_constant_score_numerical_stability` |
| INV-04 | 过期或停飞执照导致授权集合为空，或空查询词输入时安全返回结构化空结果，禁止除零崩溃且禁止回退未过滤全库 | `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:219` | `tests/test_manual_hybrid_fetch.py::TestManualHybridFetch::test_empty_authorized_set_and_empty_query_return_safely` |
| INV-05 | 含 UTF-8 BOM、CRLF、零宽字符与全角符号的脏手册经规范化与 ATA 分块后，维护逐字符原始映射表确保 `raw_text[orig_start:orig_end]` 精确对齐引用 | `src/aviation_rag_guard/troubleshoot_rewriter/span_rewriter.py:65`, `src/aviation_rag_guard/grounded_cite_synth/cite_synthesizer.py:30` | `tests/test_troubleshoot_rewriter.py::TestTroubleshootRewriter::test_dirty_bom_crlf_fullwidth_offset_exact_alignment`, `tests/test_grounded_cite_synth.py::TestGroundedCiteSynth::test_synthesized_citations_match_dirty_raw_text_offsets_verbatim` |
| INV-06 | RRF 秩融合对异常量级向量分数具备尺度不变性，且检索缓存绑定 `config_hash`，M3 提交修订后自动失效驱逐旧缓存 | `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:183`, `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:345` | `tests/test_manual_hybrid_fetch.py::TestManualHybridFetch::test_rrf_scale_invariance_and_epoch_cache_invalidation` |
| INV-07 | 拼批评估多位机务（高密级、低密级、停飞）权限掩码时无跨请求共享状态，每位机务授权结果与单条独立执行逐比特一致 | `src/aviation_rag_guard/license_acl_precheck/acl_gate.py:162`, `src/aviation_rag_guard/license_acl_precheck/acl_gate.py:189` | `tests/test_license_acl_precheck.py::TestLicenseAclPrecheck::test_batch_vs_single_invariance_and_zero_bleed` |
| INV-08 | 规范化 JSON 摘要 `config_hash` 绑定 `epoch`、`acl_edition`、`policy_hash` 与全部通告摘要，任何修订或策略变动均生成新指纹并贯穿全链路 | `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:75` | `tests/test_bulletin_epoch_index.py::TestBulletinEpochIndex::test_config_hash_mutates_on_bulletin_acl_and_policy_change` |
