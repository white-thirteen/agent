# V7-03 第八轮 Codex 独立只读审查结果

- **审查时间**：2026-12-12
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **Session ID**：`01a26a10-fd96-79b2-baa3-61b11643c571`
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round8.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

## 1. 总体结论

**FAIL：P1 0 项，P2 4 项，P3 0 项。**

第八轮修订补充了重要的事务、状态映射和 Pending Writes 校验，但仍有阻断编码正确性的缺口：完整输出摘要的规范化契约不完整；adoption 提交后的崩溃窗口与恢复矩阵冲突；失败路径的持久化状态不闭合；SSE 交付状态的含义超过现有实现所能证明的范围。

本次为静态、只读审查：未修改文件、执行 Git 写操作或数据库操作，也未运行真实 PG 故障注入。以下“关闭”指设计层面针对原问题的处理成立，**不代表实现或动态验证已完成**。V7-02/V6 契约的完整端到端兼容性尚不能仅凭本次核对判定通过。

## 2. 第七轮问题关闭核验表

| 问题 | 判定 | 依据 |
|---|---|---|
| R7-01 Pending Writes 完整性 | **未关闭** | 已增加通道集合、摘要、索引连续性和事务约束，见[设计:384](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:384)。但业务输出包含 `RemoveMessage`、Pydantic 对象及消息列表，见[supervisor.py:238](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:238)、[state.py:21](/D:/py/agent-project/agent/app/graph/state.py:21)；设计未冻结这些类型的规范化和往返规则。另见新问题 R8-01。 |
| R7-02 RunView 重建 | **部分关闭** | 表已列出 13 字段的数据来源和状态映射，见[设计:202](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:202)、[设计:243](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:243)，对照[models.py:50](/D:/py/agent-project/agent/app/runtime/models.py:50)。但部分崩溃和失败转换仍缺明确落盘结果，见 R8-02、R8-03。 |
| R7-03 TX #2 原子推进 | **部分关闭** | 正常 TX #2 已要求锁定、身份及状态核验和 `rowcount == 1`，见[设计:320](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:320)。adoption 已提交但 Run 尚未结束的恢复状态没有闭环，见 R8-02。 |
| R7-04 内存遮蔽数据库 | **核心问题已关闭，交付状态仍有缺口** | 已规定仅本进程活跃执行读内存，其余按身份查 PG，见[设计:257](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:257)；当前 `_fail_uncertain` 确实设置结束时间，见[agent_runtime.py:1482](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1482)。SSE “已交付”表述见 R8-04。 |
| R7-05 NULL_TASK_ID | **关闭，限于设计的拒绝策略** | 白名单允许零写入或特定恢复路径的 `RESUME`，其他通道拒绝，见[设计:389](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:389)。这比将所有空任务 ID 写入直接忽略安全；真实恢复仍需验证。 |

## 3. 十项核查详细评审

1. **第七轮遗留：未全部关闭。** R7-01、R7-02、R7-03 仍有上述阻断缺口；R7-04 的缓存权威规则有明确修订；R7-05 的白名单采取了保守拒绝策略。

2. **Pending Writes：未证明完整成立。** 已安装 Saver 在 [aio.py:312](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312) 按控制写入选择 UPSERT 或 INSERT，`executemany` 经 `_cursor` 执行；控制通道使用负索引，见[checkpoint/base:824](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/base/__init__.py:824)，主键包含 task 与 idx，见[postgres/base.py:78](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/base.py:78)。因此检查非负 idx 连续性有意义，但不能代替规范化摘要协议和完整写入序列验证。

   图边名称经源码核对：`attach_edge` 对非 `END` 目标写 `branch:to:<node>`，对 `END` 不添加该边写入，见[LangGraph state.py:1551](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/graph/state.py:1551)。因此设计所述 `branch:to:confirm_adoption` 和 `run_finish → END` 的通道命名方向正确；当前项目尚未有该屏障边，见[builder.py:38](/D:/py/agent-project/agent/app/graph/builder.py:38)。

   单事务 `FencedPostgresSaver` 是**计划实现的不变量**，不是现有 Saver 已经满足的事实：[aio.py:418](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:418) 有 pipeline 分支。实现后须验证租约检查与所有行写入确在同一显式事务中。

3. **NULL_TASK_ID：白名单方向成立。** `map_command` 可生成 `TASKS`、图边、`RESUME` 和状态更新，见[_io.py:56](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_io.py:56)；它们在状态恢复时被应用，见[_loop.py:1094](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:1094)、[main.py:1422](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:1422)。`RESUME` 在普通通道应用时被跳过，但仍参与中断恢复，见[_algo.py:298](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_algo.py:298)、[_algo.py:1292](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_algo.py:1292)。设计只在特定 `run_finish` 路径允许它，其余未知写入拒绝；不能因此宣称所有审批恢复均已动态验证。

4. **RunView：字段清单基本齐全，完整重建未闭环。** 原类型的 13 项是 `run_id`、`task_id`、`workflow_id`、`run_status`、`task_status`、`final_answer`、`sources`、`error`、`model_call_usage`、`run_usage`、`usage_complete`、`started_at`、`ended_at`，见[models.py:50](/D:/py/agent-project/agent/app/runtime/models.py:50)。设计覆盖 `PAUSED`、`COMMIT_PENDING` 的有损 FAILED 投影与业务 `REJECTED` 的 COMPLETED/REJECTED 投影；重建时还必须将 JSON 用量转回现有 `ModelCallUsage`、`RunUsage` 类型。对失败和崩溃后的权威值，见 R8-02、R8-03。

5. **TX #1/TX #2：正常原子提交规则改善，状态矩阵未完全闭合。** [设计:280](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:280) 要求创建 `RUNNING` 失败时不启动 Graph；[设计:328](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:328) 要求 TX #2 校验身份、任务、提交 ID 和状态并在影响行数异常时回滚。但 adoption 的 TX #2 保持 `RUNNING`，与恢复矩阵的终态假设冲突，见 R8-02。

6. **缓存权威：已规定终态绕过缓存。** 当前实现的 `get_run` 只查 `_records`，见[agent_runtime.py:1617](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1617)；新设计改为活跃执行才允许内存查询，其他按用户和会话直查 PG。首次 TX #2 失败后 `_fail_uncertain` 会结束内存记录，因而该规则能避免旧 FAILED 挡住后续 PG 结果。**SSE 标志不等于客户端收到**，见 R8-04。

7. **崩溃窗口：未全部闭合。** `after_tick` 先应用写入、安排 checkpoint，再检查 `interrupt_after`，见[_loop.py:702](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:702)；恢复时已有成功输出可让执行器跳过节点，见[_loop.py:835](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:835)、[main.py:3529](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3529)。这些是受控恢复的必要条件，而非独立的完整性证明。矩阵第 5 态将两种 TX #2 混为一谈，见 R8-02。

8. **新问题：有 4 项 P2。** 详见下一节。

9. **V7-02/V6 冻结契约：尚不能给出全面 PASS。** 主设计明确保留四重指纹和 `TrustedContext`，见[设计:12](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:12)、[设计:22](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:22)；当前 Supervisor 使用 `TrustedContext`，见[supervisor.py:93](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:93)。`docs/STATE.md` 记录了 V6 的 observation 权威源及轻量回执边界，见[STATE.md:49](/D:/py/agent-project/agent/docs/STATE.md:49)。本次未完成对所有相关实现和跨恢复路径的逐项源码追踪，故只能确认设计声明，不能确认端到端兼容。

10. **编码门禁：不通过。** 先修订下列 P2 并进行新一轮独立复审，再决定是否冻结。

## 4. 新发现问题清单

### R8-01 — P2：完整输出摘要缺少可执行的规范化和序列契约

**证据与根因：** [设计:387](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:387) 要求 `sha256(canonical_json(node_output))`，但当前 adoption 输出包含 `RemoveMessage`，而状态包含消息、`RouteDecision`、`PendingTask` 等对象，见[supervisor.py:238](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:238)、[state.py:21](/D:/py/agent-project/agent/app/graph/state.py:21)。设计未定义类型标签、序列化往返、字典顺序及节点输出与 Saver 反序列化值如何获得同一规范表示。证明 4 又只比较通道**集合**，未明确拒绝重复通道；摘要仅覆盖业务通道，未明确核验确定性边写入的值。

**影响：** 无法从设计证明正常写入一定可重算匹配，或异常写入一定被拒绝；错误实现可能导致正常恢复被拒绝，或将不符合预期的写入序列视为完整。

**最小修复：** 冻结版本化规范编码与支持类型、异常拒绝规则；比较完整有序写入或明确检查每通道恰好一次，并校验图边的预期值。用真实 Saver 往返和异常写入验证。

### R8-02 — P2：adoption TX #2 后崩溃被误判为 Run 已终结

**证据与根因：** [设计:282](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:282) 明确 adoption TX #2 后 outcome 仍为 `RUNNING`，后续 Specialist 尚需执行；但[恢复矩阵第 5 态](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:411) 对 TX #2 后崩溃一概称 outcome 已是权威终态。[设计:291](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:291) 仅规定“无该 run_id 提交”的孤立 `RUNNING`，没有规定 adoption checkpoint 已提交时继续还是终止。

**影响：** 崩溃后无法按冻结矩阵确定是否续跑，可能留下永久 `RUNNING`，或错误声称 Run 已完成。

**最小修复：** 按 `commit_kind` 分开矩阵：adoption 已提交且任务未终止时，根据已提交 checkpoint、租约及副作用边界明确续跑或保守失败；completion 已提交才返回终态。明确再次崩溃和幂等重入规则。

### R8-03 — P2：失败转换与 adoption 已提交状态不一致

**证据与根因：** adoption 后合法状态为 `RUNNING / COMMITTED`，见[设计:282](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:282)。但节点、模型或预算失败时，[设计:290](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:290) 一律写 `FAILED / NONE`；映射表的 FAILED 行也只列 `NONE / ABORTED / REJECTED`，见[设计:255](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:255)。

**影响：** Specialist 在 adoption 后失败时，若改写为 `NONE`，会丢失已提交事实；若保留 `COMMITTED`，则没有规定的 RunView 投影。完整重建和对账语义均不明确。

**最小修复：** 保留已提交的 adoption 状态，并补齐 `FAILED / COMMITTED` 的转换、错误和公开映射；区分后续 completion Intent 的状态，避免覆盖前一提交事实。

### R8-04 — P2：`DELIVERED_FAILED_BEFORE_RECONCILE` 超过可证明的 SSE 语义

**证据与根因：** [设计:266](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:266) 在发送失败 SSE 后最佳努力记录 `DELIVERED_FAILED_BEFORE_RECONCILE`；现有 `_finalize` 调用 `_publish` 写事件，见[agent_runtime.py:1495](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1495)，并没有客户端接收确认。设计同时承认断连与数据库更新可能失败。

**影响：** `DELIVERED` 容易被理解为客户端收到，而实际最多证明服务端已尝试发布或放入订阅通道；崩溃窗口也可能留下 `UNKNOWN`。

**最小修复：** 将状态命名和契约限定为服务端可观察的“已发布/尝试发布”，保留 `UNKNOWN`；若确需证明客户端接收，另行设计明确的确认协议，不能由当前 SSE 推断。

## 5. 最终进入编码实施门禁判定

**不建议冻结 V7-03 第八轮设计，也不建议进入编码实施。**

先关闭 R8-01～R8-04，尤其是补齐 adoption 后崩溃和失败状态，以及可执行的输出摘要协议。修订后应再次进行独立只读复审；设计获通过后，编码阶段仍需用真实 PostgreSQL 和已安装 LangGraph 验证 Saver 原子性、恢复停顿、审批恢复及跨实例对账。
