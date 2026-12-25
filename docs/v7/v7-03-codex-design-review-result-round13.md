# V7-03 第十三轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **第一阶段实施 Session ID**：`01a26e10-df29-7440-9b93-67c32936084c`（前置因 PowerShell 5.1 编码中断并回滚的尝试 Session：`01a26e0c-3b84-7fe0-81f2-bb9944987200`）
- **第二阶段独立复审 Session ID**：`01a26e16-a839-7e53-acb0-c86147a2a520`（与第一阶段完全隔离）
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round13.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

**最终冻结门禁：FAIL。** R12-01 原报告指出的状态冲突已修正：冻结时 Intent 保持 `PREPARED`，指针保留，聚合状态为 `PENDING`；未再使用不存在的 Intent `REJECTED` 状态。**R12-01 的原始问题可以关闭，但人工解除冻结后的对外状态契约仍有一项 P2 缺口**，因此不能通过整体冻结门禁。

### 发现

**P2｜人工对账可将已对外呈现为失败的 Run 恢复运行，但未定义客户端可观察语义**

- **触发条件：**窗口 A 证明失败，Run 持久化为 `(FAILED, PENDING, failed)`；客户端通过 `get_run` 看到 `FAILED`，或已收到失败类终止事件。之后人工对账证明通过。
- **证据：**[§2.5 的 RunView 映射](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:279)将冻结状态投影为 `FAILED / FAILED`；[§5.3 人工对账成功](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:473)要求同一 Run 恢复为 `RUNNING` 或 `COMMIT_PENDING`，清除错误及失败时间，再继续恢复。文档没有规定已发出 `done(FAILED)` 或客户端已观察到失败时，如何识别和解释后续同一 Run 的非终态及成功结果；[§4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:358)也未覆盖此冻结解除场景。
- **影响：**数据库状态可以完成恢复，但将 `FAILED` 当作终态的客户端可能停止查询或重试；同一 Run 从失败变回运行中，再变为成功的行为缺少明确契约。SSE 是否再次发布及重复请求应返回什么也无法从现有条款确定。
- **最小修复：**明确冻结期间 `FAILED` 是可对账的保守投影及其对客户端的可见语义；补充解除后 `get_run`、已结束 SSE 的处理、是否允许重新发布终态以及客户端应以何种查询结果为准。同步给出解除后崩溃和重复人工请求的判定与返回值。

**P3｜正常时序图遗漏业务拒绝终态**

- **触发条件：**`run_finish` 对业务拒绝结果执行 `TASK_COMPLETION`。
- **证据：**[§9 时序图](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:620)的条件包括 `COMPLETED, REJECTED`，但 TX #2 消息只写 `outcome(COMPLETED/COMMITTED)`；[§3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:303)允许 `REJECTED/COMMITTED`。
- **影响：**图与状态表不完全一致，可能误导按图实现的读者。
- **最小修复：**图中写为 `COMPLETED 或 REJECTED / COMMITTED`。

未发现 P1。

### R12-01 专项结论

方案 B 在现有三态 Intent 上增加冻结标记，保留 `PREPARED` 局部唯一索引和活跃指针；相较方案 A，无需新增 Intent 终态并扩大活跃索引的状态范围，**在当前设计中是约束面较小的选择**。它的数据库内部状态组合基本闭合，但上述对外 Run 状态转换尚未闭合，不能据此认定整个方案已可冻结。

| 检查项 | 结论与证据 |
| --- | --- |
| 正常等待和证明成功 | adoption 为 `RUNNING/PENDING`，completion 为 `COMMIT_PENDING/PENDING`；成功重放后由 TX #2 终结，见 [§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:464)。 |
| 证明失败及 adoption 保留 | 两种情况都冻结为 `FAILED/PENDING`，保留活跃指针；已提交 adoption 的两个字段及 Anchor 保留，见 [§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:470)。 |
| 禁止绕过 | 冻结后拒绝自动恢复、新 Run 和新 Commit；`PREPARED` 局部唯一索引覆盖冻结行，见 [§2.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:119)、[§4.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:356)。 |
| 指针及组合 | 活跃 Intent 与 `active_commit_id`、`PENDING` 相对应；终结后清空指针。冻结的 `FAILED/PENDING` 有专门映射，见 [§2.5](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:258)。 |
| 人工进入、成功和重复请求 | 无额外持久进入态；成功需验证父链、base、身份、目标及六项证明，解除冻结与状态恢复同事务；冻结期间重复请求返回同一错误。**解除后的客户端与重复操作语义仍有上述 P2。** |
| 人工终止 | 放弃时保持冻结；仅权威确认 base 未变、无目标常规写入且 `NULL_TASK_ID` 合规才可 `ABORTED`。窗口 A 已观察到目标写入，因此对真实存在且持久不变的异常写入，这个终止分支通常不可达；设计允许持续冻结，不允许通过删除写入制造条件。 |
| Lease、并发、重启 | 文本规定 Lease → Intent → Anchor → outcome 锁序、fencing、CAS、行数断言及失败回滚，见 [§4.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:341)、[§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:477)。这些是设计约束，尚无本次并发或重启实测证据。 |
| 历史保护 | 人工对账要求核验完整父链，禁止修改或删除历史 Checkpoint、Pending Writes、Anchor 来掩盖不一致；已提交 adoption 不回滚，见 [§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:477)。 |

### 十二项回归检查

以下均为**设计文本结论**，不是实现或故障注入通过结论。

| 项目 | 证据与结论 |
| --- | --- |
| ① Append-only / epoch | [§1](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:10)区分正式 Anchor 与任务级临时视图；epoch 经采纳推进。 |
| ② Frontier / 摘要 | [§8](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:552)规定规范序列化、向量及低信任摘要渲染；本次未复算全部向量。 |
| ③ Anchor 单头与父链 | [§2.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:130)有单头和父链唯一索引，[§4.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:341)有基准校验与原子推进。 |
| ④ Intent 与事务 | TX #1、TX #2 和冻结事务规定锁序、条件及回滚；人工解除后的对外语义受 P2 影响。 |
| ⑤ Adoption 屏障 | [§4.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:327)在下游前确认 adoption，TX #2 失败阻断继续执行。 |
| ⑥ Pending Writes | [§5.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:434)列出六项证明；[§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:490)仅对窗口 A 要求全部证明。 |
| ⑦ Lease / fencing / saver | [§6](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:499)规定同事务校验 token 与 saver 兼容；尚需真实双实例故障注入。 |
| ⑧ Override / 迁移 | [§7](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:528)规定任务作用域、旧数据迁移及 Root/Child 七态矩阵。 |
| ⑨ HITL | [§5.3 四分类](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:479)区分确认不存在、有效、冲突和未知；未知禁止推进。 |
| ⑩ Run outcome / 幂等 | [§2.5](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:256)分离 adoption 与 completion 槽位；冻结解除后的对外状态及重复请求存在 P2。 |
| ⑪ SSE | [§4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:358)区分服务端入队与客户端收到，发布前记录 `UNKNOWN`；冻结解除场景尚缺契约。 |
| ⑫ V6 / V7-02 / V7-05 | [§8.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:590)保留四重指纹并独立观测历史 hash；[§13](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:722)将主动压缩调度及量化验收留给 V7-05。 |

头部与 [§14、§15](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:735)已标明第十三轮待复审及历史条款的追溯地位；本次未发现仍有效的旧 Intent `REJECTED` 枚举。

**检查限制：**本次仅做只读文本复审，未修改文件、数据库或 Git 状态；未运行应用、数据库、并发、故障注入或实现测试，也未逐项验证文中的源码事实和向量。Mermaid 分支及嵌套做了文本检查，**未经过实际解析或渲染**：当前环境未发现可用 Mermaid 解析器。当前会话的隔离启动元数据不可见，因此无法独立证实其满足“全新、隔离的 Codex Session”要求。
