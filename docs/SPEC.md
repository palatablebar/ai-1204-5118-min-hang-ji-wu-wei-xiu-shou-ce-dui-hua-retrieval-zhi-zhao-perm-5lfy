# 系统契约与接口规范（SPEC）

## 1. 模块依赖拓扑（严格 DAG）

模块间仅通过公开的 `__init__.py`、`contracts.py` 或 `service.py` 衔接，禁止穿透 sibling 内部实现文件，禁止出现环形依赖：

```text
core/manual_wal_db.py
  ├── bulletin_epoch_index (M3)
  │     ├── license_acl_precheck (M2)
  │     │     └── manual_hybrid_fetch (M4)  <── troubleshoot_rewriter (M1)
  │     │           └── superseded_doc_prune (M5)
  │     │                 └── grounded_cite_synth (M6)  <── M1
  │     └── airworthy_qa_ledger (M7)  <── M2, M3, M5, M6
  └── cli.py / server.py (入口编排层)
```

## 2. 核心数据契约

### 2.1 `BulletinRecord`（适航通告与维修手册修订记录）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `bulletin_id` | `str` | 全局唯一通告/手册版本编号（如 `AD-2026-04-11`） |
| `doc_family` | `str` | 所属文档族标识（同一族内 `ACTIVE` 生效窗口不可重叠） |
| `revision_no` | `int` | 修订版本号，单调递增 |
| `aircraft_type` | `str` | 适用机型（如 `A320`、`B737NG`、`C919`） |
| `ata_chapter` | `str` | ATA 100 章节码（如 `29-11-00`） |
| `required_categories` | `tuple[str, ...]` | 所需机务执照类别集合（如 `B1.1`、`B2`、`A1`） |
| `min_clearance` | `int` | 最低密级要求（1..4） |
| `allowed_stations` | `tuple[str, ...]` | 允许访问的航站代码集合（如 `PEK`、`PVG`） |
| `status` | `str` | `ACTIVE` / `SUPERSEDED` / `DRAFT` / `REVOKED` |
| `supersedes_id` | `str \| None` | 被本版本替代的旧通告编号 |
| `effective_from` | `str` | ISO-8601 UTC 生效起点（含） |
| `effective_until` | `str \| None` | ISO-8601 UTC 失效终点（不含；`None` 表示持续有效） |
| `raw_text` | `str` | 原始手册正文（禁止原地覆盖，供字符偏移溯源核验） |

### 2.2 `MechanicLicenseProfile`（机务持照人权限画像）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `mechanic_id` | `str` | 机务人员编号 |
| `license_categories` | `tuple[str, ...]` | 持有执照类别（`A1`、`B1.1`、`B2`） |
| `type_ratings` | `tuple[str, ...]` | 持有机型签注列表 |
| `clearance_level` | `int` | 密级等级 |
| `station_codes` | `tuple[str, ...]` | 所属放行航站列表 |
| `suspended` | `bool` | 执照是否停用/暂扣 |
| `expiry_utc` | `str` | 执照有效期截止时间（ISO-8601 UTC） |

### 2.3 守恒与安全不变量（由 M7 持续核验）

1. **零越权引用**：`cited_doc_ids ⊆ auth_mask.allowed_doc_ids`
2. **零废止引用**：`cited_doc_ids ∩ obsolete_or_superseded_doc_ids == ∅`
3. **裁剪数量守恒**：`len(pruned_bundle.retained) + len(pruned_bundle.pruned) == pruned_bundle.input_count`
4. **多模块版本一致**：`snapshot.epoch / acl_edition / config_hash` 与 M2、M4、M5、M6 输出完全一致
5. **原文偏移精确对齐**：当 `status == "ANSWERED"` 时，所有引用均满足 `raw_text[orig_start:orig_end] == raw_excerpt`

## 3. SQLite WAL 持久化表结构

数据库启用 `PRAGMA journal_mode=WAL;`、`PRAGMA foreign_keys=ON;`、`PRAGMA busy_timeout=5000;`：

- `epoch_meta`：单行版本头（`current_epoch`、`acl_edition`、`policy_hash`、`config_hash`）
- `bulletins`：适航通告与手册版本表，按 `(doc_family, status)` 与 `(aircraft_type, ata_chapter)` 建索引
- `epoch_events`：每次修订提交、替代作废与 ACL 版本轮换的不可变事件日志
- `qa_audit_ledger`：排故问答合规审计台账，记录授权文档数、检索/保留/裁剪数量、引用清单与不变量核验结论

## 4. CLI 与 HTTP API 规范

### CLI 子命令（`python3 -m aviation_rag_guard.cli`）

- `demo [--db PATH] [--export PATH]`：运行标准多轮排故、批量 ACL 校验、动态 `supersede` 缓存失效与报告导出
- `degraded [--db PATH]`：运行脏字符、NaN/Inf 分数、过期执照、纯废止文档、过期 epoch 与窗口冲突退化场景
- `ask --query TEXT [--mechanic-id ID] [--as-of UTC] [--db PATH]`：执行单次排故问答
- `supersede-bulletin --db PATH --old-id ID --new-json FILE --expected-epoch N`：乐观锁提交替代修订
- `audit-export --db PATH --output FILE [--mechanic-id ID]`：原子导出合规审计 JSON 报告

### HTTP API（`python3 -m aviation_rag_guard.server --host 0.0.0.0 --port 8000`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 健康检查，返回 WAL 状态、当前 `epoch` 与 `config_hash` |
| `GET` | `/routes` | 返回全部已注册路由清单 |
| `GET` | `/api/epoch` | 查询当前 WAL 修订快照、通告列表与近期变更事件 |
| `GET` | `/api/audit` | 查询合规汇总指标与近期问答审计记录 |
| `POST` | `/api/rewrite` | M1 多轮追问指代补全与 ATA 提取 |
| `POST` | `/api/acl/precheck` | M2 单条或拼批机务执照前置权限掩码计算 |
| `POST` | `/api/bulletins` | M3 乐观锁提交新通告（过期版本返回 `409`，窗口冲突返回 `422`） |
| `POST` | `/api/bulletins/supersede` | M3 原子替代作废旧通告并启用新版本 |
| `POST` | `/api/ask` | 执行 M1..M7 全链路排故问答与台账落库 |
| `POST` | `/api/audit/export` | M7 原子导出合规 JSON 报告 |
