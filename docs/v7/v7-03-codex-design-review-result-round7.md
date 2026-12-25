# V7-03 第七轮 Codex 独立只读审查结果

- **审查时间**：2026-12-12
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **Session ID**：`01a269c4-fe6a-7eb1-b5a5-c993d5babdc6`
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round7.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

## 1. 总体结论

**FAIL：1 项 P1、4 项 P2、0 项 P3。**

第七轮对恢复配置和同一 Superstep 的任务集合增加了必要约束，但 Pending Writes 的完整性证明仍不足：仅比较公开历史的 frontier hash，无法证明节点输出中的路由及其他状态写入完整。新增 Run 终态表也尚不能完整重建现有 `RunView`，其事务条件、异常恢复和内存缓存权威关系仍有缺口。

本次为**只读静态审查**；未修改或创建文件，未执行 Git 或数据库写操作，也未运行故障注入。以下涉及规划行为的判断是对设计契约的审查，不代表已完成运行验证。

## 2. 第六轮 3 项问题关闭核验表

| 第六轮问题 | 判定 | 依据 |
| --- | --- | --- |
| R6 P1-01：恢复配置显式寻址导致重跑 | **关闭配置构造问题** | 设计 §5.1 仅允许 `thread_id`，明确禁止复用 `saved.config` 及携带寻址键，见[设计文档:306](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:306)。实际 `_addressed`、`is_replaying` 与 pending writes 重用逻辑见 [_loop.py:417](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:417)、[_loop.py:960](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:960)、[_loop.py:830](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:830)。恢复整体安全性仍受下述新问题影响。 |
| R6 P2-01：未检查整个 Superstep 的任务 | **任务集合范围问题已关闭；完整写入验证仍未关闭** | §5.2 要求完整 `next_tasks` 数量为 1、Root pull 与 `source_node` 匹配，见[设计文档:325](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:325)。`main.py` 确实先执行无写入任务，再 `after_tick()`，见 [main.py:3529](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3529)、[main.py:3546](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3546)。但 §5.2 未证明目标任务的**全部输出**完整，见新问题 R7-01。 |
| R6 P2-02：Run 终态无跨重启权威来源 | **未关闭** | §2.5 新增按 `run_id` 查询的持久化表及归属规则，见[设计文档:191](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:191)；现有 `get_run` 确实仅查内存，见[agent_runtime.py:1617](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1617)。但表字段、公开状态映射、事务和缓存对账尚不闭环，见 R7-02～R7-04。 |

## 3. 九项核查详细评审

1. **恢复配置：通过配置层核验。** §5.1 的新配置排除了指定键，且禁止复用 `saved.config`。在普通 Root 调用、无外层注入配置且持有有效单写者租约的前提下，`_addressed` 为假；异步入口没有显式 ID 时读取最新 checkpoint，见 [_loop.py:2097](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:2097)、[aio.py:200](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:200)。调用前校验最新头见[设计文档:317](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:317)。该证明依赖所有写入者遵守 fencing、校验到调用期间租约有效，且实际进入的是 Root 图；源码本身不把预检和后续最新头读取合并为一个原子操作。

2. **完整任务集合：部分通过。** §5.2 的单任务 Root pull 规则能拒绝额外 push 或并行任务；任务由 `prepare_next_tasks` 重建，见 [_algo.py:392](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_algo.py:392)、[main.py:1374](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:1374)。不过，唯一任务有部分输出不等于其输出完整；`not t.writes` 只判断是否为空，不核验业务输出集合，见 [main.py:3529](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3529)。判定为 **FAIL，见 R7-01**。

3. **Run 终态跨重启：未闭环。** §2.5 增加了权威表与归属过滤，但 `RunView` 的必要字段及状态无法由该表完整重建，见[设计文档:195](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:195)、[models.py:41](/D:/py/agent-project/agent/app/runtime/models.py:41)、[models.py:50](/D:/py/agent-project/agent/app/runtime/models.py:50)。`get_state` 是当前 Task 的 checkpoint 视图，不能代替任意历史 Run 查询，见[agent_runtime.py:1640](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1640)。判定为 **FAIL，见 R7-02～R7-04**。

4. **恢复配置与 `_loop.py`：条件成立时逻辑正确。** 最小配置避免显式时间旅行，pending writes 可重用；checkpoint 写入和 `interrupt_after` 的顺序见 [_loop.py:702](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:702)、[_loop.py:766](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:766)。但“零节点重跑、零下游执行”还依赖任务和写入证明，不能单凭配置推出；见 R7-01、R7-05。

5. **Superstep 验证机制：未充分证明。** 单任务限制是保守且有价值的，但 §5.2 只以 frontier 验证目标任务输出，并笼统排除 `NULL_TASK_ID` 写入；源码会将此类写入应用于通道，见 [main.py:1421](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:1421)。不能仅凭任务 ID 或 frontier 相等证明调度状态相等。判定为 **FAIL，见 R7-01、R7-05**。

6. **Run 持久化权威性与原子性：未通过。** §4.3 将 outcome 更新放入 TX #2，是正确方向；但 SQL 未要求更新恰好一行，也未完整规定缺失行、状态冲突、数据库写入失败及重启后 `RUNNING` 的对账。现有 `RunStatus` 包含 `PAUSED`，而新表的状态集合没有该状态，见[设计文档:202](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:202)、[models.py:41](/D:/py/agent-project/agent/app/runtime/models.py:41)。见 R7-02、R7-03。

7. **Execution / Commit / Delivery：概念分离成立，接口语义未闭环。** §4.4 A～E 将数据库提交与 SSE 交付分开，未宣称跨系统 Exactly-Once，见[设计文档:287](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:287)。但失败 SSE 后内存记录仍是 `FAILED`，而文档规定 `get_run` 先查内存，可能遮住后来已提交的成功结果；`COMMIT_PENDING` 也没有现有 `RunStatus` 映射。见 R7-02、R7-04。

8. **新增冲突：存在。** 新表与当前 `RunView`、`RunStatus` 不完整匹配；TX #2 未约束 outcome 更新行数；恢复写入验证也不足以支持其安全结论。现有 supervisor 将 adoption 与路由更新一并返回，见[supervisor.py:202](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:202)；现有图连接见[builder.py:24](/D:/py/agent-project/agent/app/graph/builder.py:24)。这些问题列于第 4 节。

9. **全篇一致性：未通过。** §15 已明确将旧恢复条款归档，见[设计文档:584](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:584)；但状态矩阵第 3 态和时序图把 frontier 匹配直接等同于完整恢复安全，见[设计文档:346](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:346)、[设计文档:501](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:501)。另外，状态机未覆盖 `PAUSED`，与现有模型不一致。不能判定整篇已完全一致。

## 4. 新发现问题清单

### R7-01 — P1：Frontier 相等不能证明 Pending Writes 完整

**证据：** §5.2 只要求目标任务无错误/中断，并用其输出计算的公开历史 frontier 与 Intent 目标一致，见[设计文档:331](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:331)。LangGraph 依据已恢复的输出是否为空来跳过任务，见 [_loop.py:835](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:835)、[main.py:3529](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3529)。

**根因与影响：** frontier 只覆盖公开历史，不能证明 supervisor 的路由、状态更新或图内部通道写入齐全。若写入集合异常地只包含足以匹配 frontier 的部分，节点可能被认作已有写入而不再运行，随后生成不完整 checkpoint；即使实际 Saver 正常事务通常会整体提交，也不能把设计对异常写入的完整性校验等同于已证明。§5.3 的“完整写入”和“零下游风险”结论因此过强。

**最小修复：** 明确定义并验证节点一次完整输出的可验证凭据或原子写入不变量，覆盖路由与所有必需通道；无法证明完整时拒绝自动恢复。结合已安装 Saver 的 `aput_writes` 事务语义及异常/部分记录故障注入验证。

### R7-02 — P2：持久化表不能重建现有 `RunView`

**证据：** 新表字段见[设计文档:195](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:195)；现有 `RunView` 要求 `task_status`、`workflow_id`、模型和运行用量、`usage_complete` 等，见[models.py:50](/D:/py/agent-project/agent/app/runtime/models.py:50)。`RunStatus` 没有 `COMMIT_PENDING` 或 `REJECTED`，但有 `PAUSED`，见[models.py:41](/D:/py/agent-project/agent/app/runtime/models.py:41)。

**根因与影响：** 表结构与状态转移表没有提供这些字段的可靠来源及全部映射，重启后的“权威 RunView”无法按既有契约完整返回；`COMMIT_PENDING` 的公开表示也未定义。

**最小修复：** 持久化必要字段或逐项指定可验证、按原 `run_id` 重建的权威来源；冻结数据库状态到现有 Run/Task 状态的完整映射，补齐 `PAUSED` 及 pending 的 API 表示，并明确兼容策略。

### R7-03 — P2：TX #2 未保证 outcome 行实际同步推进

**证据：** §4.3 的条件 `UPDATE agent_run_outcomes ... WHERE run_id = ... AND execution_status = 'COMMIT_PENDING'` 未要求影响一行，见[设计文档:276](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:276)。状态机见[设计文档:239](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:239)。

**根因与影响：** SQL 更新零行不会自动报错。若行缺失或状态不匹配，Anchor 与 Intent 仍可能提交，违反三者原子推进的承诺；`RUNNING` 创建、写入失败和崩溃后的对账规则也不足以排除悬挂记录。

**最小修复：** 在事务中锁定并核验 outcome 的身份、task、commit、预期状态，要求更新恰好一行，否则回滚；定义行创建与 Intent 绑定的事务边界，以及缺失、冲突和重启遗留 `RUNNING` 的对账处理。

### R7-04 — P2：内存优先查询可能遮蔽权威结果

**证据：** §2.5 指定先查内存、未命中才查表，见[设计文档:229](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:229)；§4.4 允许首次失败把内存记录置 `FAILED`，之后对账成功，见[设计文档:291](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:291)。当前 `_find` 确实读取 `_records`，见[agent_runtime.py:1617](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1617)。

**根因与影响：** 同进程对账成功或另一实例对账成功后，原进程仍可能返回缓存的 `FAILED`，与表的 `COMPLETED` 冲突；场景 C 所承诺的回查结果无法保证。

**最小修复：** 对已结束或提交不确定的 Run 以持久化表为查询权威；明确活跃缓存何时可用、如何刷新或失效，并覆盖跨实例对账。

### R7-05 — P2：`NULL_TASK_ID` 写入被无条件视为非 Frontier

**证据：** §5.2 将 `NULL_TASK_ID` 写入排除在任务归属限制之外，并称其为内部非 Frontier 写入，见[设计文档:331](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:331)。但状态快照源码会将这些写入交给 `apply_writes`，见[main.py:1421](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:1421)；输入映射也可生成此类通道写入，见 [_io.py:67](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_io.py:67)。

**根因与影响：** 不能仅凭特殊 task ID 判断写入与 frontier 或调度无关；若预检忽略其实际效果，恢复判断与 LangGraph 所应用的状态可能不一致。

**最小修复：** 按已安装版本的真实语义将相关 `NULL_TASK_ID` 写入纳入状态与任务重建，或定义严格允许集合并对其他情况拒绝自动恢复；用包含此类写入的恢复用例验证。

## 5. 最终进入开发门禁判定

**不建议冻结 V7-03 设计，也不建议进入 V7-03 开发阶段。** 应先修复并复审上述 1 项 P1、4 项 P2；随后在已安装的 LangGraph 版本和真实持久化 Saver 上，以受控故障注入验证恢复、事务回滚、跨重启查询和跨实例对账。第六轮报告同样要求保留相关故障验证，见[第六轮报告:65](/D:/py/agent-project/agent/docs/v7/v7-03-codex-design-review-result-round6.md:65)。
