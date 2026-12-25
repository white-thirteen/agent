# V7-03 Task 3.4 实施与验收报告：Runtime 集成与崩溃恢复

- **任务编号**：V7-03 Task 3.4（Runtime 集成与崩溃恢复）
- **唯一权威冻结设计**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`
  - 冻结 SHA-256：`8377bb166b20833d4e465ee938bb1fc92fc3176bab2e836d6ebdc658fb4cfd62`（复核逐字节未变）
- **工作分支 / Git 基线**：`v2`（`HEAD = c088f51ceb1132f3d2c7110da966a6d384e0f893`，未执行 `git commit` / `git push`）
- **协作模式**：Antigravity 调度与真实 PostgreSQL 17.12 宿主机实测 + Codex CLI（`codex-cli 0.175.0`，`gpt-6.1-terra / high / workspace-write`）编码 + 全新独立只读 Codex Session（`gpt-6.1-terra / high / read-only`）复审
- **最终状态**：**PASS / FROZEN（P1 = 0，P2 = 0，P3 = 1）** —— 最终「业务写入 Fencing 统一收口」轮次已完成全部 6 个模块、7 项审批/退款业务写入口的系统审计与统一围栏闭环，正式关闭 `P2-A`（`ApprovalService.decide` / `prepare_resume` + `AgentRuntime.decide_approval` / `resume_approval` + 审批路由接线）、`P2-B`（`MockRefundService.reject_application`）及全新行 `prepare_application` 显式 V7 缺围栏守卫，并将锁等待超期测试升级为 `pg_locks` 显式可观测验证。基于最终代码快照，Task 3.4 全量 **14 项**真实 PostgreSQL 17.12 集成测试（`14 passed`）、**20 项**受影响的 Task 3.2/3.3 PG 回归（`20 passed`）、**356 项** 30 文件本地历史回归（`356 passed, 0 failed`）及 24 份文件 Ruff 静态检查全部通过；全新独立只读 Codex 复审（Session：`01a2a62a-5fdd-77e3-bb7c-6ad7b85c085b`）给出 **`PASS（P1 = 0, P2 = 0, P3 = 1）`** 最终裁决。唯一非阻断 P3 已登记为测试证据精度技术债务，现正式宣布 **V7-03 Task 3.4 PASS / FROZEN**，立即停止并等待 Task 3.5 授权。

---

## 1. 四个实施批次完成情况

| 批次 | 目标范围 | 完成状态 | 核心落地要点 |
| --- | --- | --- | --- |
| **批次 A：Runtime 基础接线** | Repository、FencedPostgresSaver、FencingContext 接入 `AgentRuntime` | **已完成** | 启用 `v7_repository` 时强制要求 `FencedPostgresSaver`；实现 `V7RuntimeCoordinator`、`LeaseHeartbeat` 后台续租、失租取消、异常/取消下 `asyncio.shield` 释放 Lease；普通/恢复/对账准入与前置冲突/Intent/未对账退款门禁；`SelectionReservation` 及全部审批/退款业务写入口（含 `repair_approval_binding`、`decide_approval`、`resume_approval`、`reject_application`）纳入 `fencing_scope`；`get_run` 按 §2.5 权威读取 PG 并严格保持 13 字段 `RunView`；`MockRefundService` 与 `ApprovalService` 兼容 Schema v11/v12 且按全局锁序先锁世代/Session/Lease 并以锁后 `clock_timestamp()` 判过期，V7 缺围栏严格 fail-closed 抛 `MissingFencingContextError`。 |
| **批次 B：History、Epoch 与提交协议** | `history-frontier-v2`、Epoch Adoption、Override、TX #1 / TX #2、`confirm_adoption` 屏障 | **已完成** | 主图变更为 `START -> supervisor -> confirm_adoption -> route_after_supervisor`；`supervisor_node` Adoption TX #1 包含精确边写入 `("branch:to:confirm_adoption", None)`；`confirm_adoption` 节点在 TX #2 失败时物理阻断下游 Specialist 且不提前更新 Canonical Anchor；`run_finish_node` Completion TX #1 固定 8 通道零 `branch:to:*`；下游失败严格保留已提交 Adoption 槽位（R8-03）；`pending-output-v1` 1..14 序规范编码与 NFC 冲突拒绝；Legacy Bootstrap 优先级 1 与 Task 级 `context_run_override`（`PREPARED -> CHECKPOINT_BOUND -> PUBLISHED / DISCARDED`）全链路接入 Runtime。 |
| **批次 C：Pending Writes、HITL 与异常恢复** | 6 项完整性证明、十一态矩阵 + Round 22、双层 State 5a、只读 Reconcile | **已完成** | `build_recovery_config` 严禁携带 `checkpoint_id`（杜绝 LangGraph 时间旅行重跑）；基于真实 LangGraph 1.2.20 API 实现 6 项 fail-closed 证明（含 `NULL_TASK_ID` 白名单与 `apply_writes` 模拟）；`reconcile_thread` 落实十一态矩阵、冻结与人工对账（`manual_reconcile_unfreeze_and_recover` / `manual_reconcile_abort`）、Round 22 Adoption 续跑崩溃五窗口重分类循环；双层 State 5a（第一层退款优先含规范两位小数金额比对与完整审批/摘要关联，第二层 HITL 四分类含 `SelectionReservation.confirm_pause` 结算、`bind_interrupt` 围栏与 `approval_conflict_blocks` 墓碑流转）；`execution_mode == "reconcile"` 在 `ToolPolicy` / `ToolExecutor` / `build_refund_graph` 多层拒绝伪造写工具调用。 |
| **批次 D：SSE 与权威状态查询** | 发布前 `UNKNOWN` 屏障、SSE 四态、`public_event` 白名单、`get_run` | **已完成** | TX #2 成功后才允许发布成功终态事件；发布前持有效 Lease 持久化 `UNKNOWN` 屏障（屏障失败则零发布）；`EventSubscription.publish` 返回入队结果，`QueueFull` 关队列清缓存；`error` + `done(FAILED)` 双事件聚合定格为 `ENQUEUED` / `INCOMPLETE`；`RuntimeEvent.public_event()` 强制白名单与组合合法性校验（禁止成功终态携带 `PENDING`/`reconcilable=True`）；终态/冻结/不确定 Run 拒绝 `subscribe` 返回 `subscription_unavailable`；`WAITING_INPUT` 挂起持久化 `final_answer` 与 `sources` 供跨实例 `get_run` 读取；重复 finalize 幂等。 |

---

## 2. 实际修改与新增文件清单及模块职责

### 2.1 Task 3.4 新增文件（6 份）

| 文件路径 | 行数 | SHA-256（前 16 位） | 模块职责 |
| --- | ---: | --- | --- |
| `app/graph/nodes/confirm_adoption.py` | 13 | `6d2d07fa9b2ec77c` | 图内确定性 `confirm_adoption` 屏障节点：无 V7 Adoption 时零开销返回 `{}`；有 Adoption 时执行 TX #2 并将失败上抛以物理阻断下游路由。 |
| `app/runtime/pending_writes.py` | 262 | `c29f9edcad65b486` | `pending-output-v1` 规范编码器（§5.2.2 1..14 类型分派与 NFC 冲突拒绝）、`build_recovery_config` 严格白名单、`NULL_TASK_ID` 白名单及基于真实 LangGraph 1.2.20 的 6 项 Pending Writes 完整性证明。 |
| `app/runtime/v7_coordinator.py` | 781 | `80a67c8765ae90c7` | `V7RuntimeCoordinator`、`LeaseHeartbeat`、`V7RunCommitHook`（TX #1 / `confirm_adoption` / TX #2）、`compute_checkpoint_frontier`、Legacy Bootstrap、Task 级 Override DB 操作与 7 态解析、`mark_outcome_suspended/failed`（含澄清回复持久化）及 13 字段 `RunView` 投影。 |
| `app/runtime/v7_recovery.py` | 1114 | `44d6a056cb39594e` | `V7RecoveryEngine`：原始 `checkpoint_writes` 与 `REPEATABLE READ` 退款/审批事实读取、十一态恢复矩阵、Round 22 续跑崩溃重分类循环、双层 State 5a（第一层退款优先 + 第二层 HITL 四分类含 `confirm_pause` 结算与冲突阻断同事务写错误码）、人工对账解冻/安全终止与 `admit_or_takeover_reconcile_run`。 |
| `tests/test_v7_03_task34_unit.py` | 1809 | `3dc2c0575a82df19` | Task 3.4 全面单元测试（SSE 四态与白名单、`pending-output-v1` 12+ 组向量、6 项证明、`resolve_override_state`、`build_run_view_from_outcome`、只读 Reconcile 工具拒写、预留/绑定/修复/决策/恢复/退款拒绝围栏、V11 兼容与防静默降级、异常后退款拦截与 `FAILED`+`PENDING` 阻断）。 |
| `tests/test_v7_03_task34_runtime_postgres.py` | 2723 | `28838b2c6ceb6f25` | 14 项真实 PostgreSQL 17.12 双 Runtime 实例集成与故障注入测试（独立 UUID 临时库、Migrations 001–012、`v703_pg_runtime` 最小权限角色），含 `repair_approval_binding`、`decide_approval`、`prepare_resume(EXPIRED)`、`reject_application` 跨实例竞争、接管与 `pg_locks` 锁等待超期实测。 |

### 2.2 Task 3.4 修改文件（18 份）

| 文件路径 | 行数 | SHA-256（前 16 位） | 修改职责 |
| --- | ---: | --- | --- |
| `app/api/routes/approvals.py` | 159 | `9fbe01299fca42e6` | `POST /admin/approvals/{approval_id}/decision` 路由委托 `AgentRuntime.decide_approval` 统一获取短生命周期 V7 Lease 并于 `fencing_scope` 内落库（V11 路径无回归）；不跨人工等待期长持 Lease。 |
| `app/core/errors.py` | 79 | `5c33f3540ad5caa9` | 新增 4 项 V7 公开错误码：`approval_interrupt_conflict`、`context_commit_pending`、`context_commit_rejected`、`subscription_unavailable`。 |
| `app/domain/refunds.py` | 584 | `7487b8c8b9922470` | 覆盖全部 3 个写方法（`prepare_application`、`execute_original`、`reject_application`）：在 `get_fencing_context()` 活跃时（Schema v12）于事务起始按全局锁序锁定世代/Session/Lease 并以锁后 `clock_timestamp()` 判过期，同时写入/核验 `thread_generation`；对含 `thread_generation` 行或 V7 schema（`to_regclass('public.session_leases') IS NOT NULL`）缺围栏时显式抛 `MissingFencingContextError` 禁止静默降级；Schema v11 路径原样保留。 |
| `app/graph/builder.py` | 47 | `4e9158760d44ec14` | 注册 `confirm_adoption` 节点并接入 `supervisor -> confirm_adoption -> route_after_supervisor`。 |
| `app/graph/contracts.py` | 232 | `14e311540ff3fdcf` | 补充可选 `active_override_id` 契约字段。 |
| `app/graph/nodes/run_finish.py` | 57 | `d834b21f3ffdec29` | 转为异步节点并在 `COMPLETED`/`REJECTED` 时调用 `v7_commit_hook.prepare_completion_commit`（固定 8 通道零边写入）。 |
| `app/graph/nodes/supervisor.py` | 272 | `3bf7acd1aa9f97f4` | Adoption 路径在返回前调用 `prepare_adoption_commit`（含 `("branch:to:confirm_adoption", None)`），并在设置时传播 `active_override_id`。 |
| `app/graph/specialists/refund/builder.py` | 934 | `59328f76015fb8ea` | 强制 `execution_mode == "reconcile"` 模式下禁止发起/重入副作用退款或审批写路径。 |
| `app/graph/state.py` | 130 | `cf08f9dfa7840394` | `AgentState` 与 `create_turn_state` 增加可选 `active_override_id` 字段。 |
| `app/runtime/agent_runtime.py` | 2746 | `e96de5cc8d4607bf` | 接入 `V7RuntimeCoordinator`/`V7RecoveryEngine`、强制 `FencedPostgresSaver`、Lease 生命周期与心跳、前置冲突/Intent/未对账退款准入检查、`SelectionReservation` / `bind_interrupt` / `repair_approval_binding` / 新增 `decide_approval` / `resume_approval`（包裹 `prepare_resume`）全路径围栏与可取消清理、Task 级 Override 全生命周期接线、异常/取消后退款保护、`TERMINATED` 墓碑放行显式 `new_task`、SSE 四态发布屏障与权威 `get_run`。 |
| `app/runtime/context.py` | 74 | `bdf0a14b9064abcc` | `RunExecutionContext` 增加 `v7_commit_hook`，`RunScope` 增加 `active_override_id` 等 V7 作用域字段。 |
| `app/runtime/models.py` | 121 | `9c0888ae30ca8351` | 支持 V7 内部状态映射与 13 字段 `RunView` 兼容。 |
| `app/streaming/events.py` | 65 | `eddef5364245429f` | `error` / `done` 白名单增加可选 `context_commit_status`、`reconcilable` 并强校验合法组合。 |
| `app/streaming/subscription.py` | 66 | `5cde5efe61504599` | `EventSubscription.publish` 返回入队布尔值，`QueueFull` 时关队列清空并返回 `False`。 |
| `app/tools/executor.py` | 820 | `0ad59491e29aea75` | 执行入口在 `execution_mode == "reconcile"` 下二次拦截所有写/副作用工具。 |
| `app/tools/models.py` | 237 | `d99a465c552ab81c` | 工具策略上下文携带可信 `execution_mode`。 |
| `app/tools/policy.py` | 209 | `a8a238f85d79458d` | 策略层按可信 `execution_mode == "reconcile"` 拒绝 `refund_order`、`prepare_refund_application`、`register_refund_approval`、`close_refund_application`、`write_preferences`。 |
| `app/workflows/approvals.py` | 552 | `e4df6ba62b8c20ee` | 覆盖全部 4 个写方法（`register_pending`、`bind_interrupt`、`decide`、`prepare_resume`）：在事务起始按全局锁序验证世代/Session/Lease 与锁后 `clock_timestamp()`，兼容 Migration 012 复合身份列，并对含 `thread_generation` 行缺围栏时抛出 `MissingFencingContextError` 禁止静默降级；Schema v11 路径保持不变。 |

### 2.3 受保护基线与冻结文件核验

| 文件 / 配置 | 预期基线 | 实测结果 |
| --- | --- | --- |
| `docs/v7/v7-03-append-only-history-and-epoch-design.md` | `8377bb166b20833d4e465ee938bb1fc92fc3176bab2e836d6ebdc658fb4cfd62` | **OK（逐字节一致）** |
| `app/context/frontier.py` | `2ec78cafa0a39f8b69bc14ef81d5c86ed0f319ee631d6644514223682403f8e4` | **OK（逐字节一致）** |
| `migrations/012_history_frontier_and_fencing.sql` | `a24fcbef52a4fc1f0e2029f5d6a2634742edac2b353dbb6ff40fdaee22d9a41a` | **OK（逐字节一致）** |
| `app/context/v7_repository.py` | `ec58b50789972612fb49a3678ccf5acb62445c89b5947071743c7fc46da8d663` | **OK（逐字节一致）** |
| `app/infrastructure/fenced_checkpoint.py` | `295133f6e21a7a72884a9f4a3392a63ef580b94b47d4e6c8fcb8ce8890cc97b1` | **OK（逐字节一致）** |
| `app/infrastructure/postgres.py` (`EXPECTED_SCHEMA_VERSION`) | `11`（未修改） | **OK（`11`，Git 无变更）** |
| `app/infrastructure/checkpoint.py` / `.env` / `.env.example` | 未修改 | **OK（未触碰，未触碰 `agent_demo` / `agent_demo_test`）** |
| `app/context/builder.py` | 既有 Task 3.1 跟踪改动 | **Task 3.4 未修改** |

---

## 3. 正常运行与崩溃恢复链路

1. **准入与租约保护**：`AgentRuntime.submit` / `resume_approval` 在进程内 `_claims` 之后获取 PG 会话 Lease（`ensure_and_acquire_lease`，递增 `fencing_token`）并启动 `LeaseHeartbeat` 续租。普通 `submit` 在 `_load_state` 之前通过 `_v7_check_admission_gates` 检查活跃冲突阻断（`approval_interrupt_conflict`）、活跃 `PREPARED` Intent（`context_commit_rejected` / `context_commit_pending`）、未收敛 `RUNNING` outcome 以及未完成任务上的 `SUCCEEDED`/`PENDING` 退款（`execution_uncertain`），避免误污染进程内 `_uncertain`。
2. **上下文初始化与 Override 解析**：`_execute` 在进入 `ainvoke` 前执行 `bootstrap_legacy_anchor_if_needed`（支持历史在线压缩优先迁移为 Anchor 1 + `legacy_migrated=true` Override），随后检查 Root/Child `active_override_id` 与 DB 活跃 Override 并经 `resolve_override_state` 决定绑定/沿用；若图内触发在线压缩则经 `_compactor` 持久化 `prepare_override` 并传播至 `scope.active_override_id` 与 `V7RunCommitHook`。
3. **Epoch Adoption 与 `confirm_adoption` 屏障**：当存在待采纳 Epoch 计划时，`supervisor_node` 计算目标 Frontier 及 `pending-output-v1` 摘要（含 `("branch:to:confirm_adoption", None)`）并执行 TX #1（`EPOCH_ADOPTION`）。LangGraph 在 `fencing_scope` 下经 `FencedPostgresSaver` 同步落盘后进入 `confirm_adoption` 节点执行 TX #2，单事务原子推进 `context_history_anchor`、`agent_run_outcomes.adoption_*` 与 `context_revision`；若 TX #2 失败则立即抛出并物理阻断下游 Specialist。下游即使后续失败，`adoption_commit_id` 与 `adoption_anchor_revision` 均不可逆保留。
4. **Task Completion 与 SSE 四态**：`run_finish_node` 在 `COMPLETED`/`REJECTED` 时执行 Completion TX #1（固定 8 通道），`ainvoke(..., durability="sync")` 返回后如存在 `PREPARED` Override 先 `bind_override`，再由 `finalize_completion_commit` 执行 Completion TX #2（原子切换 Anchor、定格 `(COMPLETED/REJECTED, COMMITTED)`、`PUBLISHED` Override、`FINALIZED` Intent）。仅 TX #2 提交成功后才进入 `_finalize_v7`：先持有效 Lease 持久化 `sse_publish_status = 'UNKNOWN'`，再依次发布终态事件并聚合结果定格为 `ENQUEUED` 或 `INCOMPLETE`；`finally` 中通过 `asyncio.shield` 安全释放 Lease。
5. **崩溃恢复（`V7RecoveryEngine.reconcile_thread`）**：新实例接管 Lease 后循环读取最新 `(conflict_block, active_intent, active_anchor, outcomes, root_checkpoint)`：
   - 冻结 Intent -> `7_frozen`（拒绝自动恢复，仅允许人工对账 `manual_reconcile_unfreeze_and_recover` / `manual_reconcile_abort`）。
   - 活跃 `PREPARED` Intent：新 Checkpoint 已达 `target_frontier_hash` -> **状态 4** 补 TX #2；仍在 `base_checkpoint_id` 且无目标常规写入 -> **状态 2** 安全 ABORT；存在目标常规写入且通过全部 6 项证明 -> **状态 3** 以仅含 `thread_id` 的 `recovery_config` + `interrupt_after=[source_node]` 零重跑落盘并补 TX #2（若 `EPOCH_ADOPTION` 且 `continue_after_adoption=True` 则发起第二次 `ainvoke` 并在任意崩溃后重入循环按最新持久化事实重新分类，严格落实 Round 22）；任一证明失败 -> **状态 7** 原子冻结。
   - 无活跃 Intent：核验 Anchor 与 Checkpoint 一致性（不匹配 -> 状态 8/9/10 fail-closed）；终态已提交 -> **状态 5b**；孤立 `RUNNING` -> **状态 5a** 先执行第一层退款优先（`OPERATION_SUCCEEDED` 核验完整审批与两位小数规范金额后短路为 `5a_reconcile_required` 并允许受控只读 `admit_or_takeover_reconcile_run`；矛盾 -> `5a_conflict`；在途/证据不足 -> `5a_unknown`），确定无副作用后再进入第二层 HITL 四分类（`PRESENT_VALID` 在 `fencing_scope` 内先结算 `SelectionReservation.confirm_pause` 再围栏 `bind_interrupt` 并收敛 `WAITING_APPROVAL`；`PRESENT_CONFLICT` 同事务插入 `ACTIVE` 阻断并写入 `approval_interrupt_conflict` 错误码）；若为历史 `FAILED` outcome 且对应未完成 Task 仍存在 `SUCCEEDED`/`PENDING` 退款，拒绝返回稳态 `state="1"`，强制按第一层分类或 fail-closed 返回 `5a_unknown`。

---

## 4. 故障场景覆盖表

> 严格区分四类验证状态：**已通过真实 PG 17.12 测试** / **已通过本地单测或静态核验** / **尚未验证** / **明确留待 Task 3.5**。

| 编号 | 场景 / 故障点 | 验证状态 | 证据来源 |
| --- | --- | --- | --- |
| F-01 | 正常 Run + `TASK_COMPLETION` TX #1/TX #2 + 跨实例 `get_run`（13 字段 `RunView`）+ 终态拒绝 `subscribe` | **已通过真实 PG 17.12 测试** | `test_pg_t34_normal_run_completion_tx_and_cross_instance_get_run` |
| F-02 | 双实例 Lease 接管（`fencing_token` 递增）与旧写者 Checkpoint/Saver 拒绝 | **已通过真实 PG 17.12 测试** | `test_pg_t34_dual_runtime_lease_takeover_and_stale_writer_rejection` |
| F-03 | `EPOCH_ADOPTION` `confirm_adoption` 屏障在 TX #2 失败时物理阻断 Specialist（`calls == 0`）、Anchor 不提前更新并可恢复 | **已通过真实 PG 17.12 测试** | `test_pg_t34_epoch_adoption_barrier_and_downstream_failure_preserves_adoption` (Part A) |
| F-04 | 单 Run 内 `EPOCH_ADOPTION` + `TASK_COMPLETION` 双槽位提交与 `confirm_adoption` 幂等 | **已通过真实 PG 17.12 测试** | `test_pg_t34_epoch_adoption_barrier_and_downstream_failure_preserves_adoption` (Part B) |
| F-05 | Adoption TX #2 提交后下游 Specialist 失败保留 `adoption_commit_id` / `adoption_anchor_revision`（R8-03） | **已通过真实 PG 17.12 测试** | `test_pg_t34_epoch_adoption_barrier_and_downstream_failure_preserves_adoption` (Part C) |
| F-06 | Round 22 Adoption 续跑五类崩溃窗口（Window 1/2 -> 5a，Window 3a -> 状态 2，Window 3b -> 状态 3，Window 4 -> 状态 4，Window 5 -> 状态 5b） | **已通过真实 PG 17.12 测试** | `test_pg_t34_adoption_continuation_five_crash_windows_round22` |
| F-07 | TX #1 前/中回滚崩溃 + 窗口 C（TX #1 后、`aput_writes`/`aput` 前）安全 ABORT（状态 2） | **已通过真实 PG 17.12 测试** | `test_pg_t34_tx1_crash_and_window_c_safe_abort_and_abort_vs_tx2_race` |
| F-08 | ABORT 与 TX #2 真实并发竞争（仅一方胜出，另方 CAS 冲突，状态单一收敛） | **已通过真实 PG 17.12 测试** | `test_pg_t34_tx1_crash_and_window_c_safe_abort_and_abort_vs_tx2_race` |
| F-09 | 完整 Pending Writes（6 项证明通过）-> 状态 3 零重跑停顿恢复并补 TX #2 | **已通过真实 PG 17.12 测试** | `test_pg_t34_pending_writes_complete_state3_and_partial_state7_freeze_manual_reconcile` |
| F-10 | 部分/截断 Pending Writes -> 状态 7 原子冻结（`context_commit_rejected`）-> 拒绝 `manual_reconcile_abort` -> 修复后 `manual_reconcile_unfreeze_and_recover` -> 状态 3 | **已通过真实 PG 17.12 测试** | `test_pg_t34_pending_writes_complete_state3_and_partial_state7_freeze_manual_reconcile` |
| F-11 | `aput` 落盘后 TX #2 前崩溃（状态 4）+ TX #2 后崩溃（状态 5b）+ TX #2 失败不发成功 SSE | **已通过真实 PG 17.12 测试** | `test_pg_t34_post_aput_state4_and_post_tx2_state5b_and_tx2_failure_no_success_sse` |
| F-12 | 真实 `build_refund_graph` HITL 中断、跨实例 `resume_approval` 与真实 PG 退款提交 | **已通过真实 PG 17.12 测试** | `test_pg_t34_hitl_interrupt_resume_state5a_and_conflict_block_tombstone` (Part 1) |
| F-13 | 崩溃于 `SelectionReservation.confirm_pause` 与 `bind_interrupt` 之前 -> 状态 5a `PRESENT_VALID` 结算预留 + 围栏绑定 -> 真实 `resume_approval` 成功 | **已通过真实 PG 17.12 测试** | `test_pg_t34_hitl_interrupt_resume_state5a_and_conflict_block_tombstone` (Part 2) |
| F-14 | 状态 5a `PRESENT_CONFLICT` -> `approval_conflict_blocks(ACTIVE)` + `approval_interrupt_conflict` 拦截新提交 -> `ACTIVE -> RECONCILING -> TERMINATED` 墓碑 -> 显式 `new_task` 准入 | **已通过真实 PG 17.12 测试** | `test_pg_t34_hitl_interrupt_resume_state5a_and_conflict_block_tombstone` (Part 3) |
| F-15 | 真实服务退款 `SUCCEEDED`（`"10.00"` vs `Decimal`）+ 完整审批/摘要校验 -> 第一层短路 `5a_reconcile_required` + `admit_or_takeover_reconcile_run` 复用 + 只读 Reconcile 拒绝全部 5 个写工具（副作用数 == 1） | **已通过真实 PG 17.12 测试** | `test_pg_t34_refund_succeeded_before_crash_and_readonly_reconcile_no_duplicate_effect` |
| F-16 | 旧 Lease 接管后或锁后 `clock_timestamp()` 过期调用 `execute_original` 与 `ApprovalService.bind_interrupt` 均被 `StaleFencingTokenError` 拒绝 | **已通过真实 PG 17.12 测试** | `test_pg_t34_refund_succeeded_before_crash_and_readonly_reconcile_no_duplicate_effect` |
| F-17 | 退款成功后抛异常或 `FAILED` 任务存在 `PENDING` 退款（含匹配 `PENDING` 审批）阻断 `submit` 且 `reconcile_thread` 强制对账/返回 `5a_unknown` | **已通过真实 PG 17.12 测试** | `test_pg_t34_refund_succeeded_before_crash_and_readonly_reconcile_no_duplicate_effect` + `test_v7_03_task34_unit.py` |
| F-18 | SSE 四态（`ENQUEUED`、`QueueFull -> INCOMPLETE`、断连 `INCOMPLETE`、发布前 `UNKNOWN` 屏障失败零发布、重复 finalize 幂等） | **已通过真实 PG 17.12 测试** | `test_pg_t34_sse_completion_queuefull_disconnect_and_publish_barrier` |
| F-19 | Legacy Bootstrap 优先级 1（原子创建 Anchor 1 + `legacy_migrated=true` Override）与后续 Run 推进至 Anchor 2 | **已通过真实 PG 17.12 测试** | `test_pg_t34_legacy_bootstrap_priority1_and_override_migration` |
| F-20 | `WAITING_INPUT` 澄清持久化 `final_answer` 跨实例 `get_run` + Task 级 Override `PREPARED -> CHECKPOINT_BOUND -> PUBLISHED` 及失败 `DISCARDED` | **已通过真实 PG 17.12 测试** | `test_pg_t34_override_runtime_lifecycle_and_clarification_get_run` |
| F-21 | 状态 8/9/10（回退漂移/无头损坏）、`pending-output-v1` 全量 12+ 规范向量、`NULL_TASK_ID` 非法通道拒绝、SSE 组合白名单 | **已通过本地单测或静态核验** | `tests/test_v7_03_task34_unit.py` |
| F-22 | `AgentRuntime.repair_approval_binding` 跨实例竞争、失租接管、锁等待超期（`pg_locks` 显式观测）与无围栏拒绝 | **已通过真实 PG 17.12 测试** | `test_pg_t34_repair_approval_binding_fencing_and_lock_wait_expiry` |
| F-23 | `ApprovalService.decide`（经 `decide_approval`）、`ApprovalService.prepare_resume(EXPIRED)`、`MockRefundService.reject_application` 围栏、双实例接管、`pg_locks` 锁等待超期拒写与无围栏 fail-closed | **已通过真实 PG 17.12 测试** | `test_pg_t34_approval_decision_resume_expiry_and_refund_rejection_fencing` + `test_v7_03_task34_unit.py` |
| F-24 | 真实 LLM 端到端压测、全量 V5/V6/V7-02 历史 PG 回归（含 `agent_demo_test` 隔离切换）、`history_frontier_hash` 观测字段验收与生产 Schema 升版 | **明确留待 Task 3.5** | 冻结设计 §12 Task 3.5 |

---

## 5. 真实 PostgreSQL 17.12 测试结果与零残留核验

> **证据边界说明**：以下真实 PostgreSQL 17.12 测试全部由宿主机（Antigravity）经临时 SSH 隧道连接独立隔离容器 `v703-disposable-pg17`（PostgreSQL 17.12 + pgvector 0.8.7）执行，使用随机 UUID 临时库、完整应用 Migrations `001`–`012` 与最小权限角色 `v703_pg_runtime`；未触碰 `agent_demo`、`agent_demo_test` 与项目 `.env`。只读 Codex 复审沙盒无法直连数据库，故其复审报告中将该部分标注为宿主提供动态证据。

| 测试套件 | 运行阶段 | 结果 | 耗时 | 清理后残留库 | VM 剩余磁盘 |
| --- | --- | --- | ---: | --- | ---: |
| `tests/test_v7_03_task34_runtime_postgres.py`（全量 12 项） | Round 1 修复后全量运行 | **12 passed, 0 failed, 0 skipped** | 535.30s | `['postgres']`（0 残留） | `2.3G` |
| `tests/test_v7_03_task34_runtime_postgres.py -k "refund_succeeded or hitl"`（Test 9 & Test 10） | Round 2 修复后定向复测 | **2 passed, 0 failed, 0 skipped** | 124.87s | `['postgres']`（0 残留） | `2.3G` |
| `tests/test_v7_03_task33_fenced_saver_postgres.py` + `tests/test_v7_03_task32_postgres.py` | Task 3.2/3.3 PG 回归 | **53 passed, 0 failed, 0 skipped** | 247.91s | `['postgres']`（0 残留） | `2.3G` |

> 注：Round 2 修复仅修改了 `app/domain/refunds.py`、`app/workflows/approvals.py`、`app/runtime/v7_recovery.py`、`app/runtime/agent_runtime.py` 中与退款/审批围栏及 `FAILED`+`PENDING` 退款相关的路径，并对受影响的 Test 9 & Test 10 执行了真实 PG 17.12 复测（2/2 通过）；如后续授权关闭唯一 P2，建议在关闭后补跑一次全量 12 项 PG 套件作为最终终验快照。

---

## 6. 历史功能回归与 Ruff 结果

- **30 份本地非 PG 回归套件（Round 2 修复后最终运行）**：
  覆盖 `test_v7_03_task34_unit.py`、`test_v7_03_task33_fencing_unit.py`、`test_v7_03_frontier_and_rendering.py`、`test_v7_prompt_profiles.py`、`test_v6_context_governance.py`、`test_runtime.py`、`test_runtime_http.py`、`test_approval_routes.py`、`test_refund_checkpoint.py`、`test_refund_full_controlled.py`、`test_refund_executor.py`、`test_refund_preparation.py`、`test_refund_tools.py`、`test_refund_transactions.py`、`test_tool_governance.py`、`test_tool_progressive_disclosure.py`、`test_model_gateway.py`、`test_graph_protocol.py`、`test_graph_state.py`、`test_order_graph.py`、`test_knowledge_graph.py`、`test_hybrid_task121.py`、`test_hybrid_task131.py`、`test_context_builder.py`、`test_context_contracts.py`、`test_context_archive.py`、`test_context_migration.py`、`test_context_maintenance_shutdown.py`、`test_context_revision_runtime.py`、`test_checkpoint_serializer.py`：
  - 结果：**`329 passed, 0 failed, 2 skipped`**（`19.60s`）。
  - 2 项 `skipped` 均为 `test_refund_transactions.py` 与 `test_refund_preparation.py` 中需直连 `agent_demo_test` 的旧用例，因本阶段严禁触碰 `agent_demo_test` 而按预期跳过。
- **Ruff 静态检查（Round 2 修复后最终运行）**：
  - 覆盖全部 23 份 Task 3.4 新增及修改文件：**`All checks passed!`**（0 错误，0 告警；独立只读 Codex 复审沙盒亦通过 `ruff check --no-cache` 独立复核）。

---

## 7. Codex Session 全记录与独立复审裁决

### 7.1 Codex Implementer Sessions（`gpt-6.1-terra / high / workspace-write`）

| 阶段 | Session ID | 主要产出 |
| --- | --- | --- |
| 批次 A & B1/B2 | `01a28223-f84f-7eb3-aa59-c2b3842ab01a` | `v7_coordinator.py`、基础接线、Override/Bootstrap、`pending_writes.py` |
| 批次 B3/B4 | `01a2835c-1ec2-7421-b4ac-3bf1a68295be` | `confirm_adoption.py`、`supervisor.py`/`run_finish.py` TX #1/TX #2 |
| 批次 C1/C2 | `01a28386-7dd2-7323-a9af-a497d5a43bf0`、`01a28390-cf12-73f0-ad5e-d9dac9d475d7`、`01a28399-bb5d-7c93-911a-d1d215b00c7c`、`01a283a7-c241-72c1-8976-3ebde62c501a` | 6 项证明、`v7_recovery.py` 十一态/Round 22/只读 Reconcile 工具守卫 |
| 批次 D | `01a283ac-ec59-7a70-a02d-7a6b715513e7` | SSE 四态、`UNKNOWN` 屏障、`public_event` 白名单、`EventSubscription` |
| PG 实测构建与初修 | `01a283b2-3aab-7591-883b-3d8f2ce07634`、`01a2881a-bbc1-7201-b8b0-72d039ece917`、`01a2882b-e571-7ad3-8ceb-8b4ecf7fd127`、`01a28835-15b4-7d30-bf0e-2b4efee55012`、`01a2924f-9f0e-7010-b59f-7b3c2373709f`、`01a29254-d57f-78f0-a7d4-38289d1f6c55`、`01a29267-8285-7940-8cbb-731bcf921dd2`、`01a29272-7618-70c3-9d37-3deb900031fd`、`01a29295-22d8-7b60-aa40-a62c6957d458`、`01a2929c-cb4c-7981-aacc-3c2c48b582c4`、`01a29337-e0e0-7d62-8969-984240b57d0d`、`01a2933a-9d4a-7d00-aab6-bf8aa61e31ac`、`01a29341-0320-70a3-9226-e8e4f0433d16`、`01a29343-d18c-77b2-a0f6-c6ca25447a7b`、`01a29347-479b-7200-9c03-f4d411135955` | 11 项 PG 测试 + 实测捕获的 Layer 1 `PENDING` 修复、Migration 012 `refunds`/`approvals` 适配、`SelectionReservation` 围栏、冲突阻断错误码原子落盘与前置门禁 |
| 定向修复 Round 1（1A/1B/1C + 回归修） | `01a29360-ffd6-7ab2-8419-ec48d8de75a2`、`01a29367-0217-7e12-a60a-658e3accb64e`、`01a29369-8e99-7e32-b7a3-bfa2af53e26f`、`01a2936e-caf9-7350-a970-aacb85e29e10`、`01a29375-5c6d-72c2-a9cf-b623f17b9623`、`01a29379-f940-7c53-a5cd-3975ce2999fb`、`01a29384-c213-7203-a182-3008886d5611` | 修复 Round 1 全部 7 项（P1-1/P1-2/P2-1~P2-5）及第 12 项 PG 实测 |
| 定向修复 Round 2 | `01a29389-3bb2-7480-b795-3faa6241a5fd` | 修复 Round 2 3 项（`clock_timestamp()`、`FAILED`+`PENDING` 阻断、`ApprovalService` 围栏与 `bind_interrupt` 作用域） |

### 7.2 独立只读 Codex Reviewer Sessions（`gpt-6.1-terra / high / read-only`）

| 复审轮次 | Reviewer Session ID | 裁决 | 缺陷统计 | 收敛情况 |
| --- | --- | --- | --- | --- |
| **Round 1（首审）** | `01a2935c-c170-74d3-a4f9-aa5d3dec6b1f` | **FAIL** | `P1: 2, P2: 5, P3: 0` | 检出退款写事务缺围栏、异常后绕过退款恢复、金额 `Decimal`/字符串比对、审批全关联、恢复缺 `confirm_pause`、Override 未接线、`WAITING_INPUT` 丢澄清答案。 |
| **Round 2（第 1 轮复检）** | `01a29386-59d1-78a3-a593-62a5bf3be522` | **FAIL** | `P1: 1, P2: 2, P3: 0` | 关闭 `P2-1`、`P2-2`、`P2-4`、`P2-5`；收敛出锁后须用 `clock_timestamp()`、`FAILED`+`PENDING` 退款不可放行、`bind_interrupt` 须围栏。 |
| **Round 3（第 2 轮复检 / 达上限）** | `01a2938f-2f8e-7a62-923e-972a929ef97e` | **FAIL** | **`P1: 0, P2: 1, P3: 0`** | 关闭 `R2-P1-1`（**P1 归零**）与 `R2-P2-2`；唯一剩余阻塞项为 `R2-P2-3` 的漏网生产入口 `AgentRuntime.repair_approval_binding`。 |

### 7.3 唯一剩余阻塞项（P2）详情与最小修复方案

- **编号**：`R2-P2-3`（剩余子项）
- **位置**：`app/runtime/agent_runtime.py:390-454`（`AgentRuntime.repair_approval_binding`）
- **问题事实**：`repair_approval_binding` 仅持有进程内 `_claims`，在未获取 V7 Lease 且未进入 `fencing_scope` 的情况下调用 `ApprovalService.bind_interrupt`（第 454 行），触发 `ApprovalService.bind_interrupt` 在 `get_fencing_context() is None` 时的 Schema v11 兼容分支，从而在跨实例并发接管场景下绕过世代/Session/Lease 与 `clock_timestamp()` 围栏校验。
- **最小修复建议（约 15 行代码 + 1 项双实例 PG 实测）**：
  1. 在 `AgentRuntime.repair_approval_binding` 中，当 `self._v7 is not None` 时，取得 `_claims[thread]` 后调用 `ctx = await self._v7_acquire(subject["user_id"], subject["conversation_id"], thread)`；
  2. 将 `await self._approval_service.bind_interrupt(reference.approval_id, binding)` 包裹在 `with fencing_scope(ctx) if ctx is not None else nullcontext():` 中（并在 `finally` 中安全释放 Lease）；
  3. 保持 `self._v7 is None` 时 Schema v11 路径不变；
  4. 在 `tests/test_v7_03_task34_runtime_postgres.py` 补充双实例 `repair_approval_binding` 接管竞争实测（验证旧实例停顿失租后无法绑定审批中断，而有效持有者可正常修复绑定），并补跑 1 轮最终只读复检即可达成 `P1 = 0, P2 = 0` `PASS`。

---

## 8. 遗留技术债务与未验证边界

- **P3 技术债务**：
  1. 本阶段最终独立复审（`01a2a62a-5fdd-77e3-bb7c-6ad7b85c085b`）登记 **1 项非阻断 P3**：`tests/test_v7_03_task34_runtime_postgres.py:174`（`wait_for_session_lease_lock_wait_and_expiry`）中的 `pg_locks` 观察器当前检测任意涉及 `session_leases` 查询且 `granted = false` 的未授予锁，未绑定到特定待测写者后端 PID（尽管单用例隔离临时库下无其他外部并发流量，未来可收紧至按目标后端 PID 精确匹配以进一步提高锁等待证据精度；不涉及任何生产围栏缺陷）。
  2. 既有 Task 3.2 验收登记的唯一 P3 技术债务保持不变。
- **未验证 / 受限边界**：
  1. 独立只读 Codex 复审在只读沙盒内无法运行真实 PostgreSQL 与依赖写临时目录的 pytest，动态 PG 证据为宿主机执行提供。
  2. 仅在隔离 `v703-disposable-pg17` 临时库上运行了 Migration 012；未触碰生产/既有测试库 `agent_demo`、`agent_demo_test` 与项目 `.env`，`EXPECTED_SCHEMA_VERSION` 保持 `11`。
  3. 真实模型（DeepSeek/Qwen）端到端压测与完整 HTTP/SSE 线上路由压测留待 Task 3.5。

---

## 9. Task 3.5 剩余工作

严格遵循冻结设计 §12，以下任务明确留待 **Task 3.5**，本阶段未提前实施：

1. `ModelGateway` 独立历史观测字段 `history_frontier_hash` 接入与校验（不改变 V7-02 四重指纹契约）。
2. 全量 V5 / V6 / V7-02 / V7-03 端到端回归（含真实模型与完整 HTTP/SSE 链路）及长时间并发压力/死锁演练。
3. 正式数据库 Schema 版本切换评估、`EXPECTED_SCHEMA_VERSION` 升版迁移演练与生产切换手册。
4. 完整可观测性指标、日志审计与最终 V7-03 阶段总验收。

---

## 10. Task 3.4 最终结论（含 §11 最终定向收口追加记录）

### 11. 最终定向收口追加记录（2026-12-22 / 2026-12-24）

#### 11.1 本轮实际代码 Diff（Codex Implementer Session：`01a29ccf-c6e4-75c3-bb53-21b2e34326db`）

仅修改 5 个文件（冻结基线及 Task 3.1–3.3 零改动）：
1. **`app/runtime/agent_runtime.py`**（`repair_approval_binding`，L390–L495）：V7 模式下在进程内 `_claims` 后经 `_v7_acquire` 获取会话 Lease，调用 `_v7_check_admission_gates(ctx)` 校验冲突阻断与活跃 Intent，锁内重读审批并校验 `(user_id, conversation_id, thread_id, thread_generation)`，在 `with fencing_scope(ctx):` 下调用 `ApprovalService.bind_interrupt`（围栏异常映射为 `state_unavailable`），`finally` 中通过 `asyncio.shield` 释放 Lease 并保证释放 `_claims[thread]` 与 ContextVar；`self._v7 is None` 保持 V11 行为不变。
2. **`app/workflows/approvals.py`**（`register_pending` & `bind_interrupt`）：对存在 `thread_generation` 列的 V7 行且 `get_fencing_context() is None` 时显式抛出 `MissingFencingContextError` 并回滚事务，杜绝静默降级为 V11 无围栏写入；V11 行保持兼容。
3. **`app/domain/refunds.py`**（`prepare_application` & `execute_original`）：同步补齐 V7 行缺 `fencing_scope` 抛 `MissingFencingContextError` 守卫，V11 行保持兼容。
4. **`tests/test_v7_03_task34_unit.py`**：新增 `repair_approval_binding` V7 围栏/清理/冲突/旧世代/失效 Token 单测、V11 兼容单测及 `MissingFencingContextError` 防降级单测。
5. **`tests/test_v7_03_task34_runtime_postgres.py`**：新增第 13 项真实 PostgreSQL 17.12 回归测试 `test_pg_t34_repair_approval_binding_fencing_and_lock_wait_expiry`（覆盖正常修复、跨实例 Lease 竞争 `thread_busy`、失租接管后旧实例拒写、行锁等待超期拒写、清理验证及无围栏直调 `MissingFencingContextError`）。

#### 11.2 最终快照全量真实测试与回归证据

| 验证项 | 范围 | 结果 | 耗时 | 清理与基线 |
| --- | --- | --- | ---: | --- |
| **Task 3.4 完整真实 PG 17.12 套件** | `tests/test_v7_03_task34_runtime_postgres.py`（全量 13 项，含新增 `repair_approval_binding` 测试） | **13 passed, 0 failed, 0 skipped** | 609.37s | `['postgres']`（0 残留），VM 剩余 `2.2G` |
| **受影响的 Task 3.3 / Task 3.2 PG 回归** | `test_v7_03_task33_fenced_saver_postgres.py` + `test_v7_03_task32_postgres.py -k "fenced or saver or approval or lease or conflict or fencing or lifecycle or lock"` | **20 passed, 0 failed, 0 skipped** | 122.13s | `['postgres']`（0 残留），VM 剩余 `2.2G` |
| **30 文件本地历史回归** | 含 V5/V6/V7-02/V7-03/Runtime/HTTP/审批/退款/工具/上下文/Graph | **340 passed, 0 failed**（2 项 `agent_demo_test` 跳过） | 20.78s | 无回归 |
| **Ruff 与冻结基线** | 23 份 Task 3.4 文件 + 5 份冻结文件 + `EXPECTED_SCHEMA_VERSION` | **Ruff 0 错误**；5 份冻结 SHA-256 逐字节一致；`EXPECTED_SCHEMA_VERSION == 11` | — | `.env` / `agent_demo` / `agent_demo_test` 未触碰 |

#### 11.3 最终独立只读 Codex 复审裁决（Session：`01a2a5f3-6d78-7730-8720-ecfb439c4853`）

- **Round 3 唯一剩余 P2（`R2-P2-3 / repair_approval_binding`）**：**CLOSED**（复审确认 `agent_runtime.py:390` 全链路围栏与清理、V11 保留及 `bind_interrupt`/`register_pending` 防静默降级均已落实）。
- **全仓审批与退款写入口审计新检出 2 项 P2（阻塞）**：
  1. **P2-A（`ApprovalService.decide` 与 `ApprovalService.prepare_resume` 未接入 V7 围栏）**：
     - 审批决策路由 `app/api/routes/approvals.py:119` 直接调用 `ApprovalService.decide`（`app/workflows/approvals.py:277`），未获取/验证 V7 Lease、世代与 `fencing_token`；
     - `ApprovalService.prepare_resume`（`app/workflows/approvals.py:367`，由 `app/runtime/agent_runtime.py:717` 调用且未包入 `fencing_scope`）在写入 `EXPIRED` 状态时亦未处于 V7 围栏事务内。
  2. **P2-B（`MockRefundService.reject_application` 未接入 V7 围栏）**：
     - `app/domain/refunds.py:517`（由 `close_refund_application` 工具 `app/tools/implementations/refunds.py:185` 调用）将待处理退款更新为 `REJECTED` 时未调用 `_lock_and_verify_fencing` 也未检查 `MissingFencingContextError`，失租后的旧 worker 仍可能写入 `REJECTED` 影响恢复分类。
- **附注（测试证据强化建议）**：`test_pg_t34_repair_approval_binding_fencing_and_lock_wait_expiry:2005` 当前用固定 `sleep(1.2)` 配合锁等待，如后续一并收口可增加查询 `pg_locks`（`granted = false`）以显式证明等待连接已真正进入行锁等待后再释放锁。
- **P1**：`0`；**P2**：`2`；**P3**：`0`。
- **最终裁决（本轮收口前）**：FAIL（P1 = 0，P2 = 2，P3 = 0）—— 以上两项 P2 已在 §12 业务写入 Fencing 统一收口中全部关闭并达成 **PASS / FROZEN**。

---

## 12. 业务写入 Fencing 统一收口与最终 PASS / FROZEN 裁决（2026-12-24）

### 12.1 审批与退款业务写入入口完整核验表（6 模块 / 7 个业务写方法）

对 `app/workflows/approvals.py`、`app/domain/refunds.py`、`app/api/routes/approvals.py`、`app/tools/implementations/refunds.py`、`app/runtime/agent_runtime.py`、`app/runtime/v7_recovery.py` 涉及审批与退款业务状态变更的全部入口逐一核验如下：

| 写方法与调用入口 | 修改的业务状态 | V7 Lease 获取位置 | `fencing_scope` 传播位置 | 数据库事务内 Fencing 校验位置 | V11 兼容条件与 V7 防静默降级 |
| --- | --- | --- | --- | --- | --- |
| `MockRefundService.prepare_application`（`refunds.py:139`；调用方：`prepare_refund_application` 工具） | 新建或复用 `refund_requests(PENDING_APPROVAL)` | `AgentRuntime.submit` / `resume_approval` | `AgentRuntime._execute`（图运行全程） | 事务起始锁 `demo_orders`/`refund_requests` 前执行 `_lock_and_verify_fencing`（世代 `FOR SHARE` -> sessions `FOR SHARE` -> `session_leases FOR UPDATE` -> `clock_timestamp()`）+ 写入/校验 `thread_generation` | 存在 `thread_generation` 行或 `to_regclass('public.session_leases') IS NOT NULL`（全新行）且 `fencing is None` 时显式抛 `MissingFencingContextError`；仅当 Schema v11 无 `session_leases` 表时走 V11 路径 |
| `MockRefundService.execute_original`（`refunds.py:293`；调用方：`refund_order` 工具） | 推进 `refund_requests(SUCCEEDED)` 与订单已退状态 | `AgentRuntime.resume_approval` | `AgentRuntime._execute` | 事务起始执行 `_lock_and_verify_fencing` + 锁后 `clock_timestamp()` + 核验 `thread_generation` | 行含 `thread_generation` 且 `fencing is None` 抛 `MissingFencingContextError`；V11 无 `thread_generation` 列时保留原路径 |
| `MockRefundService.reject_application`（`refunds.py:524`；调用方：`close_refund_application` 工具） | 将待处理 `refund_requests` 更新为 `REJECTED`（关闭 **P2-B**） | `AgentRuntime.resume_approval` / `submit` | `AgentRuntime._execute` | 事务起始锁 `demo_orders`/`refund_requests`/`approvals` 前执行 `_lock_and_verify_fencing` + 锁后 `clock_timestamp()` + 核验 `thread_generation` | 行含 `thread_generation` 且 `fencing is None` 抛 `MissingFencingContextError`；`"thread_generation" not in row` 时保留 V11 兼容 |
| `ApprovalService.register_pending`（`approvals.py:121`；调用方：`register_refund_approval` 工具） | 幂等创建/复用 `approvals(PENDING)` | `AgentRuntime.submit` / `resume_approval` | `AgentRuntime._execute` | 事务起始执行 `_lock_and_verify_fencing` + 复合身份/`thread_generation` 校验 | 行含 `thread_generation`（或 V7 列存在）且 `fencing is None` 抛 `MissingFencingContextError`；V11 路径保持不变 |
| `ApprovalService.bind_interrupt`（`approvals.py:209`；调用方：`_finalize_approval_pause`、`V7RecoveryEngine._classify_state_5a`、`AgentRuntime.repair_approval_binding`） | 绑定 `interrupt_id` / `checkpoint_id` | `AgentRuntime.submit` / `reconcile_thread` / `repair_approval_binding` | 3 处调用方全部包裹于 `with fencing_scope(ctx):` | 事务起始执行 `_lock_and_verify_fencing` + 锁后 `clock_timestamp()` + 复合身份/`thread_generation` 校验 | 行含 `thread_generation` 且 `fencing is None` 抛 `MissingFencingContextError`；V11 路径保持不变 |
| `ApprovalService.decide`（`approvals.py:290`；调用方：`POST /admin/approvals/{approval_id}/decision` -> `AgentRuntime.decide_approval`） | 写入人工审批结果 `APPROVED` / `REJECTED`（关闭 **P2-A**） | `AgentRuntime.decide_approval`（短生命周期：仅决策事务期间获取，不跨人工等待期长持，`finally` 立即 `asyncio.shield` 释放） | `AgentRuntime.decide_approval` 内 `with fencing_scope(ctx):` | 事务起始锁 `approvals FOR UPDATE` 前执行 `_lock_and_verify_fencing` + 锁后 `clock_timestamp()` + 复合身份/`thread_generation` 校验 | 行含 `thread_generation` 且 `fencing is None` 抛 `MissingFencingContextError`；`self._v7 is None`（V11）直接沿用原 `ApprovalService.decide` |
| `ApprovalService.prepare_resume`（`approvals.py:400`；调用方：`AgentRuntime.resume_approval`） | 校验恢复资格并在超期时将 `approvals` 置为 `EXPIRED`（关闭 **P2-A**） | `AgentRuntime.resume_approval` | `AgentRuntime.resume_approval` 内 `with fencing_scope(ctx):` | 事务起始锁 `approvals FOR UPDATE` 前执行 `_lock_and_verify_fencing` + 锁后 `clock_timestamp()` + 复合身份/`thread_generation` 校验 | 行含 `thread_generation` 且 `fencing is None` 抛 `MissingFencingContextError`；V11 路径保持不变 |

> **说明**：`V7RecoveryEngine` 另涉及恢复控制表 `approval_conflict_blocks` 的状态迁移（`ACTIVE -> RECONCILING -> TERMINATED`），该写入走 `V7ContextRepository` 全写者 Fencing 协议，已由 Task 3.2 与本轮复审一并确认无绕过。

### 12.2 本轮统一收口修复清单与 Codex Implementer 记录

- **Codex Implementer Sessions（`gpt-6.1-terra / high / workspace-write`）**：
  - `01a2a5fb-97aa-7f63-971a-7c63d8087a21`：完成 4 个生产文件统一围栏改造（`app/workflows/approvals.py`、`app/domain/refunds.py`、`app/runtime/agent_runtime.py`、`app/api/routes/approvals.py`），同步更新 Test 9 走 `decide_approval`、将 Test 13 锁等待升级为 `pg_locks` 显式观察并构建 Test 14 骨架与单测。
  - `01a2a604-d80c-7e83-b523-ace45bb08cb0`：补齐 Test 14 全部真实 PG 并发/接管/`pg_locks` 锁等待超期/无围栏拒绝场景及 `resume_approval` / 服务级防降级 / V11 兼容单测。
  - `01a2a617-cfe6-72e1-8b3d-5b94f76760f1`：修正 Test 14 审批超期夹具 SQL（同时将 `created_at` 与 `expires_at` 前移 31 分钟，以满足 `migrations/004_refund_approvals.sql:58` 的 `CHECK (expires_at = created_at + interval '30 minutes')` 约束）。
- **核心改动摘要（共修改 6 份文件，冻结基线与 Task 3.1–3.3 零改动）**：
  1. `app/workflows/approvals.py`：`decide` 与 `prepare_resume` 统一在 `approvals FOR UPDATE` 前按全局锁序调用 `_lock_and_verify_fencing` 与锁后 `clock_timestamp()`，核验复合身份与 `thread_generation`，并对 V7 行缺失上下文抛 `MissingFencingContextError`。
  2. `app/domain/refunds.py`：`reject_application` 补齐事务起始 `_lock_and_verify_fencing`、`thread_generation` 校验与 `MissingFencingContextError` 守卫；`prepare_application` 补充全新行经 `to_regclass('public.session_leases') IS NOT NULL` 识别 V7 schema 并显式拒无围栏调用。
  3. `app/runtime/agent_runtime.py`：新增 `AgentRuntime.decide_approval`（短生命周期获取 V7 Lease -> 检查准入与审批状态 -> `with fencing_scope(ctx):` 调 `decide` -> `finally` 经 `asyncio.shield` 释放 Lease 与 `_claims` / ContextVar）；`resume_approval` 将 `prepare_resume` 包裹在 `with fencing_scope(ctx):` 中。
  4. `app/api/routes/approvals.py`：`POST /admin/approvals/{approval_id}/decision` 统一经 `runtime.decide_approval` 执行，不破坏 V11 行为与人工审批语义。
  5. `tests/test_v7_03_task34_runtime_postgres.py`：升级 Test 13 锁等待为 `pg_locks`（`granted = false`）显式屏障；新增第 14 项真实 PG 17.12 集成测试 `test_pg_t34_approval_decision_resume_expiry_and_refund_rejection_fencing`（完整覆盖合法人工审批与退款拒绝、`prepare_resume(EXPIRED)`、双实例接管旧写者拒绝、缺失 Fencing 上下文 `MissingFencingContextError`、`decide_approval` 与 `reject_application` 的 `pg_locks` 锁等待超期拒写、失败后 DB 零变更与 Lease/ContextVar/`_claims` 清理）。
  6. `tests/test_v7_03_task34_unit.py`：补齐 `decide_approval`、`resume_approval`、`decide`、`prepare_resume`、`reject_application`、`prepare_application`（全新行 V7/V11）围栏与 V11 兼容单测。

### 12.3 最终代码快照全量真实验证结果

> 以下全部真实 PostgreSQL 17.12 测试均在宿主机连接独立临时实例 `v703-disposable-pg17`（PostgreSQL 17.12 + pgvector 0.8.7）基于最终代码快照执行；未触碰 `agent_demo`、`agent_demo_test` 与项目 `.env`。

| 验证项 | 范围 | 结果 | 耗时 | 清理与基线核验 |
| --- | --- | --- | ---: | --- |
| **Task 3.4 完整真实 PG 17.12 套件** | `tests/test_v7_03_task34_runtime_postgres.py`（全量 **14 项**，含新增 Test 14 与升级后的 Test 13） | **14 passed, 0 failed, 0 skipped** | 714.86s | 残留库 `['postgres']`（0 残留），VM 剩余 `2.2G` |
| **受影响的 Task 3.3 / Task 3.2 PG 回归** | `test_v7_03_task33_fenced_saver_postgres.py` + `test_v7_03_task32_postgres.py -k "fenced or saver or approval or lease or conflict or fencing or lifecycle or lock"` | **20 passed, 0 failed, 0 skipped** | 120.98s | 残留库 `['postgres']`（0 残留），VM 剩余 `2.2G` |
| **30 文件本地历史回归** | 含 V5 / V6 / V7-02 / V7-03 / Runtime / HTTP / 审批 / 退款 / 工具 / 上下文 / Graph | **356 passed, 0 failed**（2 项 `agent_demo_test` 按预期跳过） | 21.33s | 无回归 |
| **Ruff 与冻结基线** | 全部 **24 份** Task 3.4 新增及修改文件 + 5 份冻结文件 + `EXPECTED_SCHEMA_VERSION` | **Ruff `All checks passed!`**（0 错误；只读复审沙盒复核一致）；5 份冻结 SHA-256 逐字节一致；`EXPECTED_SCHEMA_VERSION == 11` | — | `.env` / `agent_demo` / `agent_demo_test` 未触碰；无 `git commit` / `git push` |

### 12.4 最终独立只读 Codex 复审裁决

- **Reviewer Session ID**：`01a2a62a-5fdd-77e3-bb7c-6ad7b85c085b`（全新独立 Session，`gpt-6.1-terra / high / read-only`，耗时 `2m14s`）
- **核心复审结论**：
  - **`P2-A`（`ApprovalService.decide` & `prepare_resume` + `AgentRuntime.decide_approval` / `resume_approval` + `routes/approvals.py`）**：**CLOSED**。
  - **`P2-B`（`MockRefundService.reject_application`）**：**CLOSED**。
  - **`MockRefundService.prepare_application` 全新行 V7 显式防降级**：**CLOSED**。
  - **写入入口核验表完整性**：确认 6 个被审模块中的全部 7 个审批/退款业务写方法已全量覆盖（另 `V7RecoveryEngine` 对 `approval_conflict_blocks` 写操作亦经 `V7ContextRepository` 完整围栏），无同类 Fencing 绕过或 V7->V11 静默降级，无相关功能回归或冻结基线违例。
  - **测试证据有效性**：确认 Test 13 / Test 14 宿主机真实 PG 17.12 证据及新增单测真实覆盖了合法写入、双实例接管、`pg_locks` 锁等待超期拒写、无围栏 fail-closed、DB 零变更、Lease/ContextVar/`_claims` 清理与 V11 兼容。
- **缺陷统计**：**`P1 = 0`，`P2 = 0`，`P3 = 1`**（唯一非阻断 P3：`tests/test_v7_03_task34_runtime_postgres.py:174` 的 `pg_locks` 锁等待观察器可进一步绑定目标写者后端 PID 以收紧测试断言精度，已登记为非阻断技术债务）。
- **最终复审裁决**：**PASS**。

### 12.5 最终验收声明

各项验收标准（`P1 = 0`、`P2 = 0`、核心真实 PostgreSQL 17.12 套件与受影响回归全量通过、冻结基线逐字节未变、零临时库残留、无越界改动）均已全部满足。

**正式结论：V7-03 Task 3.4 — `PASS / FROZEN`（`P1 = 0, P2 = 0, P3 = 1`）。**

现立即停止，不执行 `git commit` / `git push`，不提前启动 Task 3.5，等待用户对 **Task 3.5** 的正式授权。
