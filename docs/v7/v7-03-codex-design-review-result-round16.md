# V7-03 第十六轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`（两次完全独立的外部 OS 进程调用）
- **第一阶段（第十六轮修订）运行元数据（`steps/2192/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`workspace-write`
  - Session ID：`01a26e74-cb0f-7e12-97b3-3eb24c71de61` | Duration：`5m14s` | Exit Code：`0`
- **第二阶段（第十六轮独立复审）运行元数据（`steps/2205/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`（`approval: never`，`--strict-config`）
  - Session ID：`01a26e7a-44d7-7c91-ae45-6afec7e2dcf7` | Duration：`3m22s` | Exit Code：`0`
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round16.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

**冻结门禁：FAIL。** 第十六轮已针对 R15-P2-01 补充无 Adoption 的四分类恢复路径，但成功退款后的分类和收敛仍有一处 P2 冲突；加上本次读取发生截断、指定范围尚未全部核实，不能确认 R15-P2-01 完整关闭或批准冻结。

**P2-01：退款已成功后的四分类与结果对账规则重叠。**

- **位置：**[设计 §5.3，548–555 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:548)及[故障场景 9](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:582)。
- **触发条件：**原 `operation_id` 已权威显示退款成功，Interrupt 已消费，但对应 Run outcome 尚未落盘。
- **问题和影响：**四分类被定义为互斥且穷尽；其中 `ABSENT_CONFIRMED` 仅要求无有效待审批 Interrupt、无未知或未结算退款副作用，文字上包括已成功退款，并要求将旧 Run CAS 为 `FAILED`。但紧接着又要求已成功退款复用结果、走原 Task 结果对账。两条规则对同一情形可能导向不同收敛，场景 9 也未明确成功结果如何形成权威终态。这可能造成成功副作用对应失败 outcome，或使实现者自行决定是否继续恢复原 Task。
- **最小修正：**明确成功退款优先于 `ABSENT_CONFIRMED`，从该分类的普通失败条件中排除已成功操作；定义成功结果对账的恢复位置、原 Run 与新 Run 的状态转换、原 Task/operation 身份校验、CAS 和崩溃重入规则。证据不足时继续保持 `UNKNOWN`。将相同规则同步到四分类、场景 9 和时序图。

源码证据支持这个窗口需要单独处理：退款子图在 `reconcile_operation` 中按原 `operation_id` 查询成功结果，并核对申请、订单、金额和币种后复用结果；不能确认时保持不确定，见 [refund/builder.py](/D:/py/agent-project/agent/app/graph/specialists/refund/builder.py:535)。

**P1、P3：**在已检查范围内未发现；由于检查不完整，这不是全文无其他问题的结论。

R15-P2-01 的定向修订已经覆盖原报告指出的主要缺口：[设计 §5.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:548)将 `RUNNING/NONE` 和 `RUNNING/COMMITTED` 纳入四分类，规定有效中断收敛至对应 `WAITING_APPROVAL`、明确冲突持久阻断、未知保持原态；[阻断表](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:300)也增加 Adoption 两字段可空配对约束和关联核验。上面的成功退款歧义仍影响该恢复协议，因此本次不判定其完整关闭。

已亲自核查的恢复语义包括：`_inspect_refund_checkpoint` 展开 Root/Child 快照并进行分类；`_finalize_approval_pause` 读取真实 Interrupt、核验身份后确认暂停并绑定，见 [agent_runtime.py](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:120)。LangGraph 的 `StateSnapshot.next` 来自待执行任务，Interrupt 则来自 tasks，见 [pregel/main.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:1322)；`Command(resume=...)` 恢复时从节点开头重新执行，见 [types.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/types.py:913)。因此普通待执行节点、实际待审批 Interrupt、已消费 Interrupt 和不完整快照不能混为一谈。

对其余要求，本次只能给出**检查进度，不能当作通过结论**：

| 回归项 | 本次可确认的范围与限制 |
|---|---|
| ① Append-only / epoch | 读到组件边界及部分数据模型；未完成全文交叉核对。 |
| ② Frontier / 摘要 | 未完整核对编码规范及测试向量。 |
| ③ Anchor 单头 / 父链 | 看到唯一索引、父链约束；未完整验证全部推进路径。 |
| ④ Intent / 两事务 | 看到状态与事务契约；未完整检查所有窗口。 |
| ⑤ Adoption 屏障 | 看到屏障及 TX #2 设计；未完成源码调用链核对。 |
| ⑥ Pending Writes | 看到恢复窗口和六项证明引用；未完整核对证明内容及源码。 |
| ⑦ Lease / fencing / saver | 看到 Lease 和同事务 fencing 设计；未完成所有写入路径及锁序核查。 |
| ⑧ Override / 迁移 | 看到数据模型和任务描述；未完整核对恢复矩阵。 |
| ⑨ HITL | 四分类已覆盖两条 Adoption 路径；成功退款收敛存在上述 P2。 |
| ⑩ Run outcome / 幂等 | 看到双槽位、CAS 和原 operation 查询；成功结果与普通失败分类冲突。 |
| ⑪ SSE | 看到入队与客户端收到的区别；未完整核对全部发布路径。 |
| ⑫ V6 / V7-02 / V7-05 | 看到设计中的职责边界；未核对相关基线实现。 |

§5.3 十类场景已读取，均有文字处理规则，但本次只对成功退款场景定位到上述冲突，**不能宣称其余九类已逐项闭合**。§9、§10 的完整 Mermaid 嵌套及全文历史条款也未完成独立核对。

实际读取了第十五轮报告、目标文档的部分片段，以及上述运行时、退款子图和 LangGraph 片段；批量读取曾发生截断，尚未完整核查用户指定的全部文件和目标设计全文。本次没有修改文件、数据库或 Git，也没有运行测试、故障注入或 Mermaid 渲染。
