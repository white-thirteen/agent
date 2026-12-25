# V7-03 总体验收报告：Append-Only History、Epoch、Fencing 与可观测性闭环

- **权威冻结设计**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`
  - 冻结 SHA-256：`8377bb166b20833d4e465ee938bb1fc92fc3176bab2e836d6ebdc658fb4cfd62`（全程逐字节一致）
- **Git 工作分支 / 基线**：`v2` / `HEAD = c088f51ceb1132f3d2c7110da966a6d384e0f893`（未执行 `git commit` / `git push`）
- **总体工程结论**：**`V7-03 PASS / FROZEN`（全部 5 个子阶段均 `PASS / FROZEN`，`P1 = 0，P2 = 0`）**

---

## 1. Task 3.1～3.5 最终完成状态

| 子阶段 | 核心交付 | 真实测试 / 回归结果 | 独立 Codex 复审裁决 | 状态 |
| --- | --- | --- | --- | --- |
| **Task 3.1** | `history-frontier-v2` 规范序列化、二维交互分组、低信任 `untrusted_epoch_summary` 渲染边界 | 9 正向 + 8 拒绝向量单测全过（纳入 44 文件回归） | 已验收冻结 | **PASS / FROZEN** |
| **Task 3.2** | `migrations/012_history_frontier_and_fencing.sql`（8 张新表 + 跨世代复合键 + 触发器）与单事务 `V7ContextRepository` | 真实 PG 17.12 **`43 passed`** | `PASS`（`P1=0, P2=0, P3=1`） | **PASS / FROZEN** |
| **Task 3.3** | `FencedPostgresSaver`（24 公开方法治理）与 `ContextVar` Fencing 三元组传播 | 真实 PG 17.12 **`10 passed`** + 单测 **`5 passed`** | `PASS`（`P1=0, P2=0, P3=0`） | **PASS / FROZEN** |
| **Task 3.4** | `AgentRuntime` 完整集成、`confirm_adoption` 屏障、6 项 Pending Writes 证明、十一态 + Round 22 恢复矩阵、只读 Reconcile、SSE 四态、全审批/退款写入口统一 Fencing | 真实 PG 17.12 **`14 passed`**（最终快照回归通过） | `PASS`（`P1=0, P2=0, P3=1`） | **PASS / FROZEN** |
| **Task 3.5** | `ModelGateway` / `ContextView` / LangSmith 观测、`history_frontier_hash`、`ContextRepository` Schema 012 世代与失效 Fencing 适配、三 Specialist + HTTP 端到端与真实模型最小实验 | 真实 PG 17.12 **`5 passed`**、观测单测 **`6 passed`**、真实 `deepseek-flash` **`7/7`** 调用 | `PASS`（`P1=0, P2=0, P3=0`） | **PASS / FROZEN** |

各阶段交付详情见：
- [v7-03-task32-implementation-result.md](v7-03-task32-implementation-result.md)
- [v7-03-task33-implementation-result.md](v7-03-task33-implementation-result.md)
- [v7-03-task34-implementation-result.md](v7-03-task34-implementation-result.md)
- [v7-03-task35-implementation-result.md](v7-03-task35-implementation-result.md)

---

## 2. 关键路径与故障场景测试覆盖矩阵

| 关键路径 / 故障类别 | 验证类型 | 核心测试证据 | 状态 |
| --- | --- | --- | --- |
| 1. 多轮正常会话与 Append-only History | 真实 PG 17.12 + 真实模型 | `test_pg_t35_multi_turn_append_only_and_cross_task_epoch_inheritance` + `deepseek-flash` 实验 | **已通过** |
| 2. Epoch Summary 采纳与历史裁剪（`confirm_adoption` TX #1/#2） | 真实 PG 17.12 + 真实模型 | `test_pg_t34_epoch_adoption_barrier_and_downstream_failure_preserves_adoption` + `test_pg_t35_schema12_deployment_gate_and_full_3_specialists_e2e` | **已通过** |
| 3. 跨 Task 上下文继承（双 Runtime 实例） | 真实 PG 17.12 | `test_pg_t35_multi_turn_append_only_and_cross_task_epoch_inheritance` | **已通过** |
| 4. Task-scoped Override 7 态生命周期与失败 `DISCARDED` 隔离 | 真实 PG 17.12 | `test_pg_t34_override_runtime_lifecycle_and_clarification_get_run` + `test_pg_t35_override_compaction_observability_and_isolation` | **已通过** |
| 5. 跨 Runtime 实例崩溃恢复（十一态 + Round 22 五窗口） | 真实 PG 17.12 | `test_pg_t34_adoption_continuation_five_crash_windows_round22` + `test_pg_t34_post_aput_state4_and_post_tx2_state5b_and_tx2_failure_no_success_sse` | **已通过** |
| 6. Lease 接管、过期 Token、旧世代及 24 方法绕过防护 | 真实 PG 17.12 | `test_v7_03_task33_fenced_saver_postgres.py`（10 项）+ `test_pg_t34_dual_runtime_lease_takeover_and_stale_writer_rejection` | **已通过** |
| 7. Commit Intent、Checkpoint、Anchor 一致性及 ABORT/TX #2 竞争 | 真实 PG 17.12 | `test_pg_t34_tx1_crash_and_window_c_safe_abort_and_abort_vs_tx2_race` + `test_v7_03_task32_postgres.py`（43 项） | **已通过** |
| 8. Pending Writes 六项证明、冻结与人工对账 | 真实 PG 17.12 + 单测 | `test_pg_t34_pending_writes_complete_state3_and_partial_state7_freeze_manual_reconcile` + `test_v7_03_task34_unit.py` | **已通过** |
| 9. HITL 审批、全 7 个审批/退款写入口统一 Fencing 与幂等退款 | 真实 PG 17.12 | `test_pg_t34_hitl_interrupt_resume_state5a_and_conflict_block_tombstone` + `test_pg_t34_repair_approval_binding_fencing_and_lock_wait_expiry` + `test_pg_t34_approval_decision_resume_expiry_and_refund_rejection_fencing` | **已通过** |
| 10. SSE 四态发布屏障与 13 字段权威 `get_run` | 真实 PG 17.12 | `test_pg_t34_sse_completion_queuefull_disconnect_and_publish_barrier` + `test_pg_t34_normal_run_completion_tx_and_cross_instance_get_run` | **已通过** |
| 11. Order / Refund / Knowledge 三 Specialist + HTTP 路由全链路 | 真实 PG 17.12 | `test_pg_t35_schema12_deployment_gate_and_full_3_specialists_e2e` | **已通过** |
| 12. V7-02 Prompt Profile、TrustedContext、四重指纹及 V6 Evidence 裁剪 | 真实 PG 17.12 + 真实模型 + 单测 | `test_v7_prompt_profiles.py` + `test_v6_context_governance.py` + `deepseek-flash` 实验 | **已通过** |
| 13. Schema 012 `ContextRepository` 跨世代与失效 Fencing 读写拒绝 | 真实 PG 17.12 | `test_pg_t35_context_repository_generation_and_maintenance` | **已通过** |
| 14. 部署安全门禁（`EXPECTED_SCHEMA_VERSION=11` 拒放行 Schema 012） | 真实 PG 17.12 | `test_pg_t35_schema12_deployment_gate` | **已通过** |
| 15. `history_frontier_hash`、`context_boundary` 与 LangSmith 安全元数据 | 单测 + 真实模型 | `test_v7_03_task35_observability_unit.py`（6 项）+ `deepseek-flash` 实验（7 次调用） | **已通过** |
| 16. 供应商 KV Cache 命中率适配与量化 | 明确延后 | V7-04 / V7-05 范围 | **未实施** |

---

## 3. 全量回归与真实模型汇总

- **最终代码快照真实 PostgreSQL 17.12 测试（`v703-disposable-pg17`）**：**`72 passed, 0 failed, 0 skipped`**（Task 3.2 `43` + Task 3.3 `10` + Task 3.4 `14` + Task 3.5 `5`），全部测试结束后剩余库 `['postgres']`（**0 残留**），VM 根分区余量 `2.2G`（> `1GB` 门禁）。
- **全仓 44 文件本地非 PG 回归**：**`459 passed, 1 failed, 5 skipped`**（唯一失败项为 V7-02 提交 `c088f51` 既有断言漂移 `tests/test_memory_reader.py:324`，非 V7-03 回归；5 项跳过均为需直连 `agent_demo_test` 或开启 `AGENT_RUN_LANGSMITH_SMOKE=1` 的隔离用例）。
- **Ruff 静态检查（39 份 V7-03 文件）**：**`All checks passed!`**
- **受控真实模型实验（`deepseek-flash`）**：**`7/7`** 真实调用成功，零敏感信息泄露；真实 tracing key 上报零 HTTP 错误（tracing-only key 按预期禁止 `runs:read` 回查）。

---

## 4. 遗留非阻断技术债务台账

| 来源 | 严重级 | 描述 | 处理建议 |
| --- | --- | --- | --- |
| Task 3.2 (`R3-P3-01`) | P3 | `create_reconcile_run_and_binding` 在最小权限角色下对只追加表 `reconcile_run_bindings` 采用普通 `SELECT` 查重并在锁退款/审批后插入，与冻结设计 L952 文字表述略有差异 | 维持非阻断观察，生产压测期持续监控 |
| Task 3.4 | P3 | `tests/test_v7_03_task34_runtime_postgres.py:174` 的 `pg_locks` 观察器未绑定到特定写者后端 PID | 未来可收紧断言精度，不影响生产安全 |
| 既有历史基线 (`c088f51`) | 非 V7-03 | `tests/test_memory_reader.py:324` 仍断言偏好位于 `SystemMessage[0]`（V7-02 已迁至 `TrustedContext` `HumanMessage[1]`） | 独立小修更新旧断言 |
| Task 3.5 环境说明 | 非阻断 | 工作区存在受 Codex 沙盒 ACL 限制的空/临时目录 `.pytest-t35-1798095051557` | 由管理员权限本地清理 |

---

## 5. 正式数据库迁移与部署就绪评估（重要！）

> **当前正式应用尚未自动启用 V7-03 Schema 012 —— 这是严格遵守保护边界的预期状态。**

核验事实：
1. `app/infrastructure/postgres.py` 仍保持 **`EXPECTED_SCHEMA_VERSION = 11`**，且 `check_schema_version` 已实测确认会**安全拒绝** Schema 012 数据库。
2. `app/main.py` 当前仍装配 `AsyncPostgresSaver` + `open_checkpoint_pool`（`autocommit=True`），尚未切换至 `open_fenced_checkpoint_pool`（`autocommit=False`）+ `FencedPostgresSaver` + `V7ContextRepository` 注入 `AgentRuntime`。
3. `migrations/012_history_frontier_and_fencing.sql` 尚未在 `agent_demo` 或 `agent_demo_test` 上执行；全部 72 项真实 PG 17.12 测试均在隔离临时容器 `v703-disposable-pg17` 的 UUID 一次性库上完成。

**后续正式迁移与启用步骤（须另行获得用户明确授权后执行）**：
1. 完整备份 `agent_demo` 与 `agent_demo_test`，先在备份恢复演练库执行 `migrations/012_history_frontier_and_fencing.sql` 的升级预检与 `grant_runtime_least_privileges`。
2. 确认无孤立 `context_*` / `refund_requests` / `approvals` 历史记录后，在维护窗口对目标库应用 Migration 012 并记录 `schema_migrations` 校验和。
3. 将 `app/infrastructure/postgres.py` 的 `EXPECTED_SCHEMA_VERSION` 升至 `12`。
4. 更新 `app/main.py` 生命周期接线：切换 `open_fenced_checkpoint_pool` + `FencedPostgresSaver`，构造 `V7ContextRepository` 并传入 `AgentRuntime(..., v7_repository=..., instance_id=...)`。
5. 启动冒烟验证 `/health`、三 Specialist 对话、HITL 审批与退款、重启恢复及 `agent_demo_test` 隔离回归。

---

## 6. V7-04 实施前置条件

V7-03 工程实现已为 V7-04（Provider KV Cache 适配与命中率量化）提供完整稳定底座：
1. 稳定的 `NodePromptProfile`、`static_prefix_hash`、`static_binding_hash`、`user_context_hash`、`input_hash`（V7-02 零改动）。
2. 独立的 `history_frontier_hash`、`context_epoch`、`adoption_status` 与 `context_boundary`（V7-03 观测已接入，严格与供应商缓存键隔离，禁止混入 `prompt_cache_key`）。
3. 建议在启动 V7-04 前先完成：正式库 Migration 012 迁移评估/授权、V7-03 Git 归档提交以及 `tests/test_memory_reader.py:324` 历史断言清理。

---

## 7. V7-03 最终验收声明

**V7-03 工程实现最终裁决：`PASS / FROZEN`。**

- `Task 3.1`～`Task 3.5` 全部 `PASS / FROZEN`，`P1 = 0`，`P2 = 0`。
- 全程未触碰 `agent_demo`、`agent_demo_test`、`.env`、`EXPECTED_SCHEMA_VERSION = 11`、`app/main.py` 及 5 份冻结文件。
- 未执行 `git commit` / `git push`，未提前实施 V7-04 / V7-05。

现立即停止，等待用户对**正式数据库迁移、Git 归档与 V7-04 实施**的后续授权。
