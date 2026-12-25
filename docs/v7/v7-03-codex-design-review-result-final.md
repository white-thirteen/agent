# V7-03 Final Verification：第三方独立架构复审结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`（三次完全独立的外部 OS 进程调用）
- **第一阶段（第十四轮修订）运行元数据（`steps/2100/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`workspace-write`
  - Session ID：`01a26e3a-3ed1-7522-a7d9-f64330d1f3b2` | Duration：`5m31s` | Exit Code：`0`
- **第二阶段（第十四轮复审）运行元数据（`steps/2113/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`
  - Session ID：`01a26e3f-fad7-78a2-9705-b95fecabd3ce` | Duration：`5m17s` | Exit Code：`0`
- **第三阶段（本轮第三方独立复审）运行元数据（`steps/2138/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`（`approval: never`，`--strict-config`）
  - Session ID：`01a26e55-1a2f-7720-8210-daafa8c4134b` | Duration：`4m00s` | Exit Code：`0`
- **目标设计文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`（SHA-256 审查前后完全一致：`FCB2E085A0B73D26601CCB723DCC02A757BF8197A786B1645E7B956F1EDC57F3`）

---

## 1. 最终设计冻结门禁判定

**FAIL：P1 0 项，P2 1 项，P3 0 项。**

设计对两事务、Pending Writes 和 SSE 的主要恢复边界已有较详细契约，但 **Adoption 后发现 HITL 关联冲突时，禁止重试与持久状态、通用客户端规则之间存在冲突，人工对账的退出路径也未闭合**。该问题涉及退款审批恢复和重复业务推进，修订并复审前不建议冻结。

本结论针对设计门禁；V7-03 尚未实施，设计中的事务、恢复和并发保证均不能作为现有运行能力或动态测试通过的证据。

## 2. 第十四轮外部 CLI 运行证据核验结论

用户提供的两段原始日志摘要在字段上完整，均包含工作目录、模型、推理强度、sandbox、退出码和 Session ID：

- 修订进程：`gpt-6.1-terra` / `high`，`workspace-write`。
- 第十四轮复审进程：`gpt-6.1-terra` / `high`，`read-only`。
- 两个 Session ID 不同，摘要支持它们是两个独立启动的会话。

第十四轮报告也记录了相同的两个 ID。该报告对设计文本给出零分级问题，但以当时无法自行核实 Session 元数据为由判 `FAIL`。本次遵照任务明确的职责边界，**不以无法查看自身启动横幅作为失败理由**。

上述判断基于用户提供的日志摘录与仓库报告交叉比对；本次未直接打开宿主的 `steps/2100/output.txt` 和 `steps/2113/output.txt` 原始文件，因此不将摘录的真实性描述为本沙盒独立验证的事实。

## 3. 六大领域逐项独立审查结论

### 事务与持久化不变量

设计将 Intent 的 `PREPARED / FINALIZED / ABORTED`、冻结仅允许 `PREPARED`、活跃 Intent 唯一索引，以及 TX #2 中 Anchor、Intent、Outcome 的原子更新写明；关键更新要求 `rowcount == 1`，失败整体回滚。[设计 §2.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:84)、[§4.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:347)

`active_commit_id` 的设置、保留和清除，以及冻结与人工解除的锁序、fencing 和 CAS 在文本中有对应规则。[§2.5](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:256)、[§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:472)

这些是**计划实现的事务契约**；数据库原子性、租约竞争与回滚尚待真实 PG 验证。

### Pending Writes 与恢复机制

规范规定 Enum 在基础类型前分派、NFC 键及通道碰撞拒绝、消息完整字段和 extra 拒绝，并列出至少 12 组编码验证向量。六项完整性证明明确限定于窗口 A；窗口 B、C、D、5b、8～10 有各自校验映射。[设计 §5.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:418)、[§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:508)

指定源码支持设计所依赖的几个关键事实：普通边写入 `branch:to:<node>`、指向 `END` 的边不写该通道；恢复时是否重新应用 Pending Writes 取决于 replay 状态；`NULL_TASK_ID` 可承载命令写入。[LangGraph state.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/graph/state.py:1551)、[_loop.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:673)、[_io.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_io.py:56)

设计已将非白名单 `NULL_TASK_ID`、部分写入、摘要不符等情况规定为失败关闭。**受控重放能否按预期停在目标节点之后，仍需真实运行和故障注入验证**，不能仅由静态源码确认。

### Adoption 与 HITL

双槽位分别记录 Adoption 与 Completion；后续失败不得抹除已提交 Adoption 的 ID、revision 和 Anchor。设计也列出 Interrupt 身份、namespace、subject digest、pending 状态校验，以及 `confirm_pause`、幂等绑定和恢复前置条件。[设计 §2.5](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:235)、[§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:501)

四分类对未知状态要求暂不推进，这是必要边界。但 `PRESENT_CONFLICT` 的持久化阻断和退出路径不完整，且与通用失败重试规则冲突，见下方 **P2-01**。

### RunOutcome 与客户端状态

现有 [RunView](/D:/py/agent-project/agent/app/runtime/models.py:51) 包含设计所列的 13 个字段；现有 [get_run](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1627) 仍以进程内记录为基础。PG 权威 Outcome、完整重建和人工对账期间跳过缓存均为计划实现。

设计明确将 `FAILED` 且 error 包含 `context_commit_status="PENDING"`、`reconcilable=true` 定义为可逆投影，并要求客户端继续权威轮询；普通失败与已中止 Intent 不可逆。人工解除后的五类崩溃和重复请求有单独矩阵。[设计 §2.5](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:281)、[§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:489)

该客户端语义需要客户端同步适配，尤其不能把带标识的失败永久缓存为终态。`PRESENT_CONFLICT` 则存在另一种未闭合的失败语义，见 P2-01。

### SSE 生命周期

设计要求发布前先持久化 `UNKNOWN`，区分已知未入队、已入队和未知；旧流结束后不重建订阅或重发历史事件，SSE 失败不回滚已提交 Anchor。[设计 §4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:366)

现有 [EventSubscription.publish](/D:/py/agent-project/agent/app/streaming/subscription.py:18) 只操作本地队列，无客户端 ACK。因此“队列接受”不能证明客户端收到；设计对此作了区分。发布窗口的崩溃顺序仍须动态验证。

### 全局回归与外部证据

十二项逐项结果见下表。源码、设计与第十四轮证据均按各自证据等级使用；静态审查不能替代后续实现门禁。

## 4. 十二项全局架构回归核验表

| 项目 | 静态结论 |
|---|---|
| ① Append-only / epoch | 设计区分正式历史与 Task 临时 Override；采纳通过 Anchor 推进。 |
| ② Frontier / 摘要 | 定义规范化、分组、摘要边界及正反向向量；本次未重新执行全部向量。 |
| ③ Anchor 单头 / 父链 | 定义唯一头、父链和 CAS；并发效果待 PG 验证。 |
| ④ Intent / 两事务 | TX #1、TX #2、冻结和回滚边界有规定。 |
| ⑤ Adoption 屏障 | 设计规定确认后才进入下游，已提交事实保留；真实图执行顺序待验证。 |
| ⑥ Pending Writes | 限定窗口 A 的六项证明与其他窗口映射；重放行为待故障注入。 |
| ⑦ Lease / fencing / saver | 规划同事务验 token 和受控 Saver 子类；僵尸写阻断待双实例实测。 |
| ⑧ Override / 迁移 | 规定七态恢复和旧 Checkpoint 单事务引导；兼容性待实测。 |
| ⑨ HITL | 身份和绑定校验有定义；**冲突阻断与人工退出存在 P2-01**。 |
| ⑩ Run outcome / 幂等 | 双槽位、原身份与大部分重复请求有定义；HITL 冲突状态存在 P2-01。 |
| ⑪ SSE | 区分入队和客户端收到，规定未知屏障和旧流不重发；待故障注入。 |
| ⑫ V6 / V7-02 / V7-05 | 设计保留既有指纹、摘要和 RAG 边界，将主动压缩调度留给 V7-05；回归待实现后运行。 |

## 5. P1 / P2 / P3 问题清单

### P2-01：HITL 冲突的禁止重试规则与持久状态及通用失败规则冲突

- **触发条件**：Adoption 已提交、旧 Run 崩溃后，在状态 5a 发现确实存在待处理 Interrupt，但 Task、Adoption 或审批绑定存在可验证冲突。
- **证据**：[§5.3 的 `PRESENT_CONFLICT`](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:505) 要求将 Outcome 收敛为 `FAILED / COMMITTED`、禁止普通新 Run 重试并进入人工对账；但 [§2.5 的通用映射](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:275) 对 `FAILED / COMMITTED` 明确允许客户端在已采纳 Epoch 上发起新 Run 重试。现有人工冻结和解除矩阵绑定的是**活跃 PREPARED Intent**，而状态 5a 明确要求无活跃 Intent；设计没有为此冲突给出等效的持久阻断标记、人工对账结果或解除条件。
- **影响**：实现者无法仅依通用 Outcome 状态可靠决定能否接收新 Run；跨进程或重启后可能绕过冲突阻断，或反过来永久阻断而无定义的解除路径。冲突涉及审批关联，不能靠普通失败重试语义裁决。
- **最小修复**：为 `approval_interrupt_conflict` 定义持久、跨实例可查询的会话或 Task 阻断契约，并让新 Run 接受路径明确优先检查它；补齐人工核验成功、确认不可恢复、证据未知及重复请求的状态转换和解除条件，同时明确普通 `FAILED / COMMITTED` 可重试规则不适用于该阻断状态。保留已提交 Adoption 和 Anchor。

**P1：无。P3：无。**

## 6. 审查边界与编码阶段必须执行的动态验证清单

本次未修改文件、数据库或 Git 状态；未运行实现测试或故障注入。工作区目标设计文件当前为未跟踪文件，当前只读查询的分支和 HEAD 分别为 `v2`、`c088f51ceb1132f3d2c7110da966a6d384e0f893`。源码核对说明现有实现与设计假设的相关部分；设计中的新表、Saver、恢复和客户端协议仍是计划。

P2-01 修订后，应先重新审查设计；即使设计冻结通过，编码阶段仍须至少验证：

1. 真实 PG 下 TX #1 / TX #2 各步骤失败回滚、CAS 不匹配、指针和槽位一致性。
2. 双实例 Lease 过期、token 递增、旧实例 Saver 与业务事务写入被阻断。
3. Pending Writes 全部编码向量、真实序列化往返、部分写入、重复通道、`NULL_TASK_ID` 白名单及窗口 A～D 的实际恢复。
4. Adoption 前后崩溃、HITL 四分类、冲突阻断及其人工处理、重复审批和跨实例恢复。
5. `get_run` 跨重启和对账期间的 PG 权威读取、13 字段重建、客户端可逆失败投影。
6. SSE 发布前后各崩溃点、未知状态、队列满或断连，以及不重发和不回滚 Anchor。
7. 旧 Checkpoint / Override 迁移、Frontier 向量及 V6、V7-02 受影响回归。
