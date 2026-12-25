# V7-03 第十二轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **独立复审 Session ID**：`01a26e01-048a-7341-a8ce-1a6ab21cd9cf`（与第一阶段修订 Session `01a26df8-1ef4-76a3-b6a8-8b2bdccc8a72` 完全隔离）
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round12.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

**冻结门禁：FAIL。** 第十一轮的三个定向问题在本轮文档中均已修订，但恢复窗口 A 的证明失败路径仍有一处 P2 状态冲突：Intent 保持 `PREPARED` 时，Run outcome 被要求写成 `FAILED / FAILED`，与文档自身的活跃 Intent 和聚合状态不变量冲突。

本次未发现 P1 问题；发现 **1 项 P2**，未发现新增 P3 问题。以下结论是对设计文本的只读复审，不代表计划中的机制已经实现。

### 新发现

**R12-01｜P2｜Pending Writes 证明失败后的 Intent 与 outcome 状态冲突**

- **触发条件：**活跃 `PREPARED` Intent 的 Checkpoint 仍为 base，存在目标常规 Pending Writes，但六项证明之一失败，例如摘要不匹配、通道重复或任务集冲突。
- **证据：**[§5.2 证明失败规则](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:428)和[§5.3 状态 7](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:448)要求 outcome 记为 `FAILED / FAILED`，同时禁止将 Intent 置为 `ABORTED`。但 [§2.5 多 Commit 契约](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:253)规定活跃 `PREPARED` Intent 时 `active_commit_id` 指向它，且 `PENDING` 对应活跃 Intent；`FAILED` 则对应最近一次 Intent 已被 `ABORTED` 或 `REJECTED`。Intent 表的状态枚举只有 `PREPARED / FINALIZED / ABORTED`，没有 `REJECTED`，见 [§2.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:84)。
- **影响：**保留 `PREPARED` 和 `active_commit_id` 会与 `FAILED` 聚合状态冲突；清空 `active_commit_id` 又会违反活跃 Intent 指针契约。实现者无法同时满足这些规则，对账重入和人工处理入口也缺少一致的权威状态。
- **最小修复：**明确完整性不可证明时的持久化状态组合及人工对账转换：要么保留 `PREPARED`、`active_commit_id` 和 `PENDING`，另以明确状态或错误标记阻止自动推进；要么设计与约束一致的终止态。同步修订 §2.2、§2.5、§3、§5.2、§5.3 和 §10，并规定重入及已提交 adoption 字段的保留。不能把未经证明的写入当作安全未写而直接 `ABORTED`。

### 第十一轮问题关闭情况

| 问题 | 结论 | 本轮证据 |
| --- | --- | --- |
| **R11-01** | **关闭** | [§5.3 四分类](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:456)以权威查询区分确认不存在、存在且有效、明确冲突、未知；未知保持旧 Run 状态并禁止新 Run。有效审批分支规定关联核验、绑定、fencing、旧 Run 收敛与明确 resume 前置条件；[§3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:307)和[§10](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:640)与此方向一致。 |
| **R11-02** | **关闭其原始问题** | [§5.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:428)和[窗口映射](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:463)将六项证明限定于窗口 A；[§10](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:620)在分支前只读取并分类，B、C、D、5b 和异常窗口各有对应校验。证明失败后的持久化冲突另列为 R12-01。 |
| **R11-03** | **关闭** | [头部](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:3)、[§14](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:707)及[§15](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:744)均指向第十二轮待复审，历史记录保留。 |

### 全局架构回归

| 检查项 | 设计文本复核结果 |
| --- | --- |
| ① Append-only / epoch | Canonical Anchor 与任务级临时视图分离；epoch 采纳通过 Intent 和 Anchor 推进，见 [§1](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:14)。 |
| ② Frontier / 摘要 | 规定分组、NFC、规范 JSON、摘要及拒绝向量；摘要只在渲染边界作为低信任内容封装，见 [§8](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:529)。 |
| ③ Anchor 单头与父链 | 唯一头、父链索引及 TX #2 基准校验均有规定，见 [§2.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:127)、[§4.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:337)。 |
| ④ Intent 与事务 | TX #1 写 Intent 和绑定 outcome；TX #2 原子推进 Anchor、相关记录及 outcome。异常状态存在 **R12-01**。 |
| ⑤ Adoption 屏障 | 计划在 Supervisor 后设置确定性屏障，TX #2 失败阻断下游，见 [§4.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:323)。 |
| ⑥ Pending Writes | 完整通道、摘要、任务归属、图边及 Frontier 纳入证明；失败后的状态冲突见 **R12-01**。 |
| ⑦ Lease / fencing / saver | 计划同连接事务内锁 Lease、校验 token，并保留 saver 两种写入分支；外部模型调用明确为至少一次，见 [§6](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:476)。 |
| ⑧ Override / 迁移 | 以 Task 为作用域，规定旧数据迁移和 Root / Child 七态矩阵，见 [§7](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:505)。 |
| ⑨ HITL | 状态 5a 规定身份、任务、审批绑定及恢复前置条件；UNKNOWN 不提前收敛，见 [§5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:456)。 |
| ⑩ Run outcome / 幂等 | Adoption 与 Completion 分槽，TX #2 校验 outcome 并支持已终结的幂等确认；异常聚合状态仍受 **R12-01** 阻塞。 |
| ⑪ SSE | 规定终态发布前持久化 `UNKNOWN`，区分本地入队与客户端接收，见 [§4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:352)。 |
| ⑫ V6 / V7-02 与后续职责 | 文档保留四重指纹与低信任边界，历史 hash 独立观测；V7-05 负责调度和量化验收，见 [§8.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:567)、[§13](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:694)。 |

本次检查了目标设计全文、第十一轮报告及相关章节间的文本一致性。Mermaid 的嵌套按文本检查配对；**未使用解析器或渲染器验证语法**。未运行应用、数据库、并发、故障注入或实现测试，也未独立复核文档中全部源码事实和测试向量；这些内容不能据此视为已实现或已通过验证。

目标设计文件当前未被 Git 跟踪，无法据此核验完整修订前后 diff。只读 `git status` 显示现有未跟踪文件，并出现用户级 Git ignore 文件访问警告；本次未修改文件、数据库或 Git 状态。当前答复基于本会话的只读检查，**无法证实它是在用户所要求的全新隔离 Codex Session 中运行**。
