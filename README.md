> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 民航机务维修手册对话检索与执照权限版本失效（`aviation_rag_guard`）

面向民航机务航线与定检排故场景的纯 Python 3.11 标准库后端检索与合规验证服务。系统将机务机型执照与密级 ACL 校验前置到检索之前，在 SQLite WAL 中维护适航通告（AD/AMM/SB）修订链与版本指纹，确保每一次多轮排故答复均做到权限前置隔离、零引用已作废通告且逐句可精确溯源至原始手册字符偏移。

## 核心能力与 7 个独立子包

- `troubleshoot_rewriter`（M1）：多轮排故追问指代补全（机型、ATA 章节、件号继承）、ATA-100 章节切分与脏文本原文字符级 Offset 精确映射。
- `license_acl_precheck`（M2）：机型签注、执照类别（A1/B1.1/B2）、密级与航站范围前置过滤，严格保证拼批与单条执行结果一致、零跨机务泄漏。
- `bulletin_epoch_index`（M3）：SQLite WAL 适航通告修订链管理、乐观锁并发防写丢、生效时间窗冲突拦截与规范化配置哈希 `config_hash` 传播。
- `manual_hybrid_fetch`（M4）：仅在授权文档集内执行 BM25 + 语义向量 RRF 秩融合检索，具备非有限值防护、空授权集安全返回与随 `config_hash` 自动失效的检索缓存。
- `superseded_doc_prune`（M5）：按查询时点 `as_of_utc` 剔除已作废、被替代、撤销、草稿及窗外通告，并沿替代链解析现行有效替代版本。
- `grounded_cite_synth`（M6）：逐句核验原文切片偏移并合成可溯源排故答复单；无授权或仅命中废止条目时显式拒答。
- `airworthy_qa_ledger`（M7）：SQLite WAL 审计台账持久化、原子 JSON 合规报告导出与五项安全守恒核验。

## 快速运行（零第三方依赖，仅需 Python 3.11+）

### 1. 运行全部单元测试与集成测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化压测场景

```bash
# 标准多轮排故 + 权限隔离 + 动态 supersede 替代作废演示
PYTHONPATH=src python3 -m aviation_rag_guard.cli demo

# 脏字符偏移 + NaN/Inf 向量分数 + 过期执照 + 并发版本冲突退化场景
PYTHONPATH=src python3 -m aviation_rag_guard.cli degraded

# 单条机务排故问答
PYTHONPATH=src python3 -m aviation_rag_guard.cli ask \
  --mechanic-id MECH-A320-01 \
  --query "A320 ATA 29-11-00 绿系统 PTU 歧管止回阀 3082GM 复紧力矩是多少？"
```

### 3. 启动纯标准库 HTTP 服务

```bash
PYTHONPATH=src python3 -m aviation_rag_guard.server --host 127.0.0.1 --port 8000
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/routes
```

### 4. 容器化部署

```bash
docker compose up --build
# 服务映射宿主机端口 18318 -> 容器 8000
curl -s http://127.0.0.1:18318/healthz
```

## 目录结构

```text
├── configs/airworthy_rag_policy.json
├── docs/
│   └── SPEC.md
├── sample_data/
│   ├── airworthy_manuals_corpus.json
│   └── degraded_maintenance_cases.json
├── src/aviation_rag_guard/
│   ├── core/manual_wal_db.py
│   ├── troubleshoot_rewriter/
│   ├── license_acl_precheck/
│   ├── bulletin_epoch_index/
│   ├── manual_hybrid_fetch/
│   ├── superseded_doc_prune/
│   ├── grounded_cite_synth/
│   ├── airworthy_qa_ledger/
│   ├── cli.py
│   └── server.py
└── tests/
```
