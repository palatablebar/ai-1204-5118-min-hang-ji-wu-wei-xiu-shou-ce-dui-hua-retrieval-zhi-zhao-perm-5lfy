# 系统设计文档 · 民航机务维修手册对话检索与执照权限版本失效（`aviation_rag_guard`）

## 1. 系统定位与架构概览

- 所属领域：`AI/ML - 搜索与推荐`
- 系统包名：`aviation_rag_guard`
- 交付形态：纯 Python 3.11 标准库后端服务（CLI + `ThreadingHTTPServer` HTTP API + SQLite WAL）
- 核心业务对象与产物：民航机务多轮排故追问 + 适航通告（AD/AMM/SB）修订链 + 机型执照与密级 ACL → 权限前置裁剪且零引用作废通告的可溯源排故答复单
- **业务对象与输出**：对象：民航机务多轮排故追问与适航通告修订链及执照 ACL；结果：权限前置裁剪且零引用作废通告的可溯源排故答复单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `query_caliber` | 双查询口径互斥护栏（现场排故锚定墙钟拒历史绕过；历史审计强制显式时点、只召回原窗口统领版本）与确定性幂等键派生 | 模块门面 `caliber.py` | `src/aviation_rag_guard/query_caliber/contracts.py`, `src/aviation_rag_guard/query_caliber/caliber.py` | `tests/test_query_caliber.py`, `tests/test_query_caliber_pipeline.py` |
| `troubleshoot_rewriter` | 多轮排故追问指代补全、ATA 章节边界切分与原文字符级 Offset 精确映射 | 模块门面 `service.py` | `src/aviation_rag_guard/troubleshoot_rewriter/contracts.py`, `src/aviation_rag_guard/troubleshoot_rewriter/span_rewriter.py`, `src/aviation_rag_guard/troubleshoot_rewriter/service.py` | `tests/test_troubleshoot_rewriter.py` |
| `license_acl_precheck` | 机务机型执照、类别、密级与航站 ACL 检索前置强过滤及单条/拼批不变性隔离 | 模块门面 `service.py` | `src/aviation_rag_guard/license_acl_precheck/contracts.py`, `src/aviation_rag_guard/license_acl_precheck/acl_gate.py`, `src/aviation_rag_guard/license_acl_precheck/service.py` | `tests/test_license_acl_precheck.py` |
| `bulletin_epoch_index` | SQLite WAL 适航通告修订链乐观锁版本推进、生效时间窗冲突拦截与配置哈希指纹 | 模块门面 `service.py` | `src/aviation_rag_guard/bulletin_epoch_index/contracts.py`, `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py`, `src/aviation_rag_guard/bulletin_epoch_index/service.py` | `tests/test_bulletin_epoch_index.py` |
| `manual_hybrid_fetch` | 授权子集内 BM25 + 语义向量 RRF 秩融合检索、数值稳定归一、空授权安全返回与缓存版本失效 | 模块门面 `service.py` | `src/aviation_rag_guard/manual_hybrid_fetch/contracts.py`, `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py`, `src/aviation_rag_guard/manual_hybrid_fetch/service.py` | `tests/test_manual_hybrid_fetch.py` |
| `superseded_doc_prune` | 按查询时点与查询口径裁剪：现场口径剔除作废/替代/撤销/草稿/窗外片段；历史口径仅保留原窗口统领版本并隔离后生效修订 | 模块门面 `service.py` | `src/aviation_rag_guard/superseded_doc_prune/contracts.py`, `src/aviation_rag_guard/superseded_doc_prune/validity_pruner.py`, `src/aviation_rag_guard/superseded_doc_prune/service.py` | `tests/test_superseded_doc_prune.py`, `tests/test_query_caliber_pipeline.py` |
| `grounded_cite_synth` | 逐句原文偏移核验与可溯源排故答复单合成，历史口径引用标注统领版本佐证，授权为空或仅命中作废条目时显式拒答 | 模块门面 `service.py` | `src/aviation_rag_guard/grounded_cite_synth/contracts.py`, `src/aviation_rag_guard/grounded_cite_synth/cite_synthesizer.py`, `src/aviation_rag_guard/grounded_cite_synth/service.py` | `tests/test_grounded_cite_synth.py`, `tests/test_query_caliber_pipeline.py` |
| `airworthy_qa_ledger` | 口径与版本溯源审计台账持久化、口径感知零废止核验、幂等键去重（重跑不重复占位）与原子 JSON 导出 | 模块门面 `service.py` | `src/aviation_rag_guard/airworthy_qa_ledger/contracts.py`, `src/aviation_rag_guard/airworthy_qa_ledger/audit_recorder.py`, `src/aviation_rag_guard/airworthy_qa_ledger/service.py` | `tests/test_airworthy_qa_ledger.py`, `tests/test_query_caliber_pipeline.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 并发修改适航通告修订链或 ACL 版本时 | 基于过期 `expected_epoch` 的覆盖写入在 SQLite `BEGIN IMMEDIATE` 事务内被拒绝并抛出 `StaleEpochConflictError` | `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:178` | `tests/test_bulletin_epoch_index.py::TestBulletinEpochIndex::test_stale_epoch_optimistic_lock_rejected` |
| 并发更新乐观锁冲突拦截 | 边界输入与退化状态处理（并发更新乐观锁冲突拦截） | 同一文档族内逆序区间（`effective_from >= effective_until`）或重叠 `ACTIVE` 生效时间窗被拦截并抛出 `EffectiveWindowConflictError` | `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:34`, `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:186` | `tests/test_bulletin_epoch_index.py::TestBulletinEpochIndex::test_overlapping_and_inverted_effective_windows_rejected` |
| 极端得分数值溢出稳定性 | 混合打分与归一化防 `NaN`/`Inf`/极大值溢出与全常数分母除零 | 通过有限值净化、安全 min-max 与平移 softmax 保持稳定 | `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:26`, `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:54` | `tests/test_manual_hybrid_fetch.py::TestManualHybridFetch::test_nan_inf_and_constant_score_numerical_stability` |
| 空集与零正样本安全评测 | 过期或停飞执照导致授权集合为空 | 或空查询词输入时安全返回结构化空结果，禁止除零崩溃且禁止回退未过滤全库 | `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:219` | `tests/test_manual_hybrid_fetch.py::TestManualHybridFetch::test_empty_authorized_set_and_empty_query_return_safely` |
| 多字节混排与偏移映射保真 | 含 UTF-8 BOM、CRLF、零宽字符与全角符号的脏手册经规范化与 ATA 分块后 | 维护逐字符原始映射表确保 `raw_text[orig_start:orig_end]` 精确对齐引用 | `src/aviation_rag_guard/troubleshoot_rewriter/span_rewriter.py:65`, `src/aviation_rag_guard/grounded_cite_synth/cite_synthesizer.py:30` | `tests/test_troubleshoot_rewriter.py::TestTroubleshootRewriter::test_dirty_bom_crlf_fullwidth_offset_exact_alignment`, `tests/test_grounded_cite_synth.py::TestGroundedCiteSynth::test_synthesized_citations_match_dirty_raw_text_offsets_verbatim` |
| 多路异构分数融合与位置纠偏 | RRF 秩融合对异常量级向量分数具备尺度不变性 | 且检索缓存绑定 `config_hash`，M3 提交修订后自动失效驱逐旧缓存 | `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:183`, `src/aviation_rag_guard/manual_hybrid_fetch/hybrid_ranker.py:345` | `tests/test_manual_hybrid_fetch.py::TestManualHybridFetch::test_rrf_scale_invariance_and_epoch_cache_invalidation` |
| 单条与拼批推理结果一致性 | 拼批评估多位机务（高密级、低密级、停飞）权限掩码时无跨请求共享状态 | 每位机务授权结果与单条独立执行逐比特一致 | `src/aviation_rag_guard/license_acl_precheck/acl_gate.py:162`, `src/aviation_rag_guard/license_acl_precheck/acl_gate.py:189` | `tests/test_license_acl_precheck.py::TestLicenseAclPrecheck::test_batch_vs_single_invariance_and_zero_bleed` |
| 版本与参数变更缓存自动失效 | 边界输入与退化状态处理（版本与参数变更缓存自动失效） | 规范化 JSON 摘要 `config_hash` 绑定 `epoch`、`acl_edition`、`policy_hash` 与全部通告摘要，任何修订或策略变动均生成新指纹并贯穿全链路 | `src/aviation_rag_guard/bulletin_epoch_index/epoch_ledger.py:75` | `tests/test_bulletin_epoch_index.py::TestBulletinEpochIndex::test_config_hash_mutates_on_bulletin_acl_and_policy_change` |
| 双口径互斥与历史版本封存 | 通告被替代后旧版整体封存，但现场拦废线不能因放开历史时点而松动 | M0 将现场排故锚定墙钟并拒绝显式历史 `as_of`；历史审计独立入口强制显式时点，M5 仅放行原窗口内统领版本并隔离后生效修订，M7 分别留痕 | `src/aviation_rag_guard/query_caliber/caliber.py:24`, `src/aviation_rag_guard/superseded_doc_prune/validity_pruner.py:63` | `tests/test_query_caliber_pipeline.py::TestDualCaliberPipeline` |
| 重跑幂等不重复占位 | 同一逻辑问答/回放被重复提交或并发重放 | 确定性 `idempotency_key` + 部分唯一索引在 `BEGIN IMMEDIATE` 事务内收敛，命中既有行只追加 `DEDUPLICATED_REPLAY` 事件 | `src/aviation_rag_guard/airworthy_qa_ledger/audit_recorder.py:171` | `tests/test_query_caliber_pipeline.py::TestDualCaliberPipeline::test_replay_rerun_is_deduplicated_and_never_occupies_a_second_ledger_row` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。
- **双口径互斥**：现场排故与历史审计回放为两条互斥口径，分别在答复单（`query_caliber`、`historical_governing`）、引文校验（口径感知零废止核验）与审计台账（`query_caliber`、`idempotency_key`、`ledger_replay_events`）三处留痕。
- **重跑幂等**：相同逻辑请求重放不产生第二条台账记录，仅在重放事件流追加去重事件，保证台账行数与真实唯一问答次数一致。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
