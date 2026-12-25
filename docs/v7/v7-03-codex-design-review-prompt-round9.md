# V7-03 第九轮架构设计独立只读审查任务

你担任本项目的独立架构 QA（只读审查），请基于当前仓库实际源码与已安装的 `.venv` 依赖版本，对 V7-03 第九轮修订后的唯一权威设计文档进行严格复审。

## 一、审查范围与必读文件

### 设计与历史审查文档
1. `docs/v7/v7-03-append-only-history-and-epoch-design.md`（第九轮修订后的主设计文档）
2. `docs/v7/v7-03-codex-design-review-result-round8.md`（第八轮审查报告：0 P1 + 4 P2）
3. `docs/STATE.md`

### 实际源码（必须直接核对，不依赖文档转述）
1. `.venv/Lib/site-packages/langgraph/graph/state.py`（核对 `attach_edge` 通道命名与值，如 `state.py:1551-1559`）
2. `.venv/Lib/site-packages/langgraph/checkpoint/serde/jsonplus.py`（核对 `RemoveMessage`、Pydantic Model、`Enum`、`datetime` 序列化与反序列化）
3. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py`、`base.py`
4. `.venv/Lib/site-packages/langgraph/pregel/_loop.py`、`_algo.py`、`_io.py`、`main.py`
5. `app/graph/contracts.py`（核对 `RouteDecision`、`PendingTask`、`PublicCitation`、`FailureDetails`、`SpecialistResult`、`ExecutionContext`）
6. `app/graph/nodes/supervisor.py`、`app/graph/nodes/run_finish.py`、`app/graph/state.py`、`app/graph/builder.py`
7. `app/runtime/models.py`、`app/runtime/agent_runtime.py`、`app/streaming/subscription.py`

## 二、只读与客观性约束

1. 严格只读模式，禁止修改、创建、删除任何文件，禁止执行任何 Git 写操作或数据库写操作。
2. 所有关键结论必须引用实际源码路径、`file:line` 及执行路径。
3. 存在任何未解决 P1 或阻断实现正确性/恢复/数据一致性的 P2，必须明确判定 `FAIL`；不得为放行而降低安全标准。

## 三、本轮必须逐项核查的 12 项问题

1. **`pending-output-v1` 规范序列化是否确定且可复现（R8-01）**：检查类型白名单、NFC、`Enum`、UTC 微秒 `datetime`、`dict` 键排序、`list`/`tuple` 归一化及未知类型拒绝规则是否无歧义？
2. **`RemoveMessage` 和 Pydantic 对象是否支持稳定往返（R8-01）**：结合 `.venv` `JsonPlusSerializer` 行为，验证 `RemoveMessage`、`HumanMessage`、`AIMessage`、`RouteDecision`、`PendingTask` 等在 Checkpoint 往返后重算 `pending-output-v1` 摘要是否一致？
3. **Channel 重复、顺序及图边值校验是否完整（R8-01）**：结合 `langgraph/graph/state.py:1551-1559`，验证零重复通道检查、非负 `idx` 连续性、以及 `("branch:to:confirm_adoption", None)` / `run_finish → END` 零边写入值校验是否严密？
4. **`EPOCH_ADOPTION` 提交后崩溃是否有明确恢复路径（R8-02）**：核查恢复矩阵状态 5a vs 5b 的拆分、`old_run_id` 保守收敛为 `(FAILED, COMMITTED)`、不重复 Adoption、保留 HITL 审批恢复契约及再次崩溃幂等性是否闭环？
5. **是否正确区分 `run_id`、`task_id`、`thread_id`（R8-02）**：核查旧 `old_run_id` 终止、新 `new_run_id` 重试、原 `task_id` 在 HITL 恢复中保持不变以及 Lease/Fencing 防双写是否无混淆？
6. **多 Commit 是否可以被正确表达（R8-03）**：核查 `agent_run_outcomes` 的 `adoption_commit_id`/`adoption_anchor_revision`、`completion_commit_id`/`completion_anchor_revision`、`active_commit_id` 与 `context_commit_intent(idx_commit_intent_run_id)` 的关系是否清晰无冲突？
7. **`(FAILED, COMMITTED)` 是否可以正确持久化与查询（R8-03）**：核查 Adoption 已提交后下游 Specialist/模型/预算失败或进程崩溃时，状态转移、数据库字段与 `RunView` 映射是否完整一致？
8. **是否存在状态覆盖或丢失已提交事实的问题（R8-03）**：检查 TX #1、TX #2、挂起态、失败态、`ABORTED`/`REJECTED` 路径是否会覆盖已提交的 `adoption_commit_id`/`adoption_anchor_revision`？
9. **SSE 状态是否超出服务端实际可观测能力（R8-04）**：结合 `app/streaming/subscription.py:18-26` 与 `agent_runtime.py:1495-1542`，验证 `sse_publish_status`（`NOT_ATTEMPTED / PUBLISH_ATTEMPTED / PUBLISH_ENQUEUED / PUBLISH_ENQUEUED_FAILED_BEFORE_RECONCILE / UNKNOWN`）及 6 类场景是否严格限定在服务端可观测边界？
10. **是否破坏之前已经通过审查的设计**（Canonical Context、Run Override、Fencing Lease、FencedPostgresSaver、Append-only History、V6/V7-02 契约）？
11. **是否产生新的 P1/P2 问题**？
12. **是否具备正式进入编码阶段的条件**？

## 四、输出格式要求

请严格按以下结构输出审查报告：

1. **总体结论**：`PASS` 或 `FAIL`（附 P1/P2/P3 计数）
2. **第八轮 4 项问题（R8-01～R8-04）关闭核验表**（含 `file:line` 源码与文档依据）
3. **12 项核查逐项详细评审**（逐条给出源码路径、证据与判定）
4. **新发现问题清单**（如有，按 P1/P2/P3 分级，含 `file:line`、根因与最小修复建议；如无则明确写“无”）
5. **最终进入编码实施门禁判定**（明确是否达到冻结设计并进入 V7-03 编码阶段的条件）
