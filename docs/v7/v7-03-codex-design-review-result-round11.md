# V7-03 第十一轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **独立复审 Session ID**：`01a26de8-58fd-7af1-89b1-33f2dad42c20`（与第一阶段修订 Session `01a26de3-b666-7762-8ced-8a09505204bb` 完全隔离）
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round11.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

**FAIL：V7-03 设计实施门禁未通过。** 第十轮指出的动作放错分支问题已修正，但 **R10-01 尚不能关闭**：现有 D1、D2 的条件仍有交集，且恢复时序图把仅适用于特定 Pending Writes 窗口的六项证明放在所有分支之前。

本轮发现两个 P2 和一个 P3；未发现新的 P1。

1. **R11-01｜P2｜D1 与 D2 条件重叠，冲突或未知状态可能被当作普通失败处理**

   **触发条件：** Adoption 已提交，存在待校验的 child Interrupt，但其关联尚未证实、明确冲突，或存储暂时不可用。

   **证据：** [设计 §10 D1](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:616>) 的条件是“无合法 HITL Interrupt”；[D2](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:619>) 的条件是“存在待校验 HITL child Interrupt”。待校验对象尚不能确定合法，因此文字条件存在交集；[§5.3 状态 5a-1/5a-2](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:445>) 末尾的“without a valid interrupt”也有同样歧义。

   **影响：** 若按 D1 处理，可能把尚未查明的状态收敛为普通 `FAILED / COMMITTED` 并允许新 Run 重试，绕过 D2 对明确冲突要求的人工对账，或把存储未知误判为无合法 Interrupt。

   **最小修复：** 先分类并写成互斥条件：**经可用存储确认不存在待处理 child Interrupt** 才进入 D1；**存在候选 Interrupt** 一律进入 D2，再区分合法、明确冲突和状态未知。同步修改矩阵及状态机措辞，明确未知不得触发 D1 或新 Run 重试。

2. **R11-02｜P2｜恢复时序图在分支前无条件执行六项证明**

   **触发条件：** 恢复进入无活跃 Intent 的 Adoption 已提交窗口 D1/D2，或 `aput` 已提交窗口 B、尚无目标写入窗口 C。

   **证据：** [§10 第 4 步](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:602>) 在 `alt` 前要求执行 §5.2 全部六项证明；但[证明定义](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:428>)依赖活跃 Intent 的 base、目标节点和完整 pending writes。它与[恢复矩阵](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:440>)中仅对完整 pending-writes 窗口要求全部证明的分类不一致。

   **影响：** 按图实施可能在进入正确恢复分支前就因 Intent 缺失、Checkpoint 不等于 base 或目标写入不存在而拒绝恢复，甚至错误套用证明失败后的 `FAILED / FAILED` 处理。

   **最小修复：** 将共同步骤限定为读取和分类状态；仅在存在 `PREPARED` Intent、Checkpoint 为 base 且有目标常规 pending writes 的候选窗口执行六项证明。其他窗口按各自矩阵条件校验；最终异常分支按具体情形处理 outcome，并继续保留已提交 Adoption 字段。

3. **R11-03｜P3｜文档头部轮次与现行修订记录不一致**

   **触发条件：** 读者依据文档头部判断当前审查轮次和范围。

   **证据：** [文档头部](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:3>)仍称第九轮并等待第九轮复审；[§14](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:681>)已有第十轮修订记录。

   **影响：** 容易误认当前权威版本及待审问题，增加后续审查和实施交接风险。

   **最小修复：** 更新头部轮次、修订范围和审查状态，与实际当前文档一致；保留历史记录。

对 R10-01 原始问题的定向核查结果是：现在 [D1](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:616>) 已包含 `FAILED / COMMITTED`、新 Epoch 上新 Run 重试及 Adoption 字段保留；[D2](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:619>) 已列出关联校验、reservation、绑定、fencing、`WAITING_APPROVAL / COMMITTED` 收敛和明确 resume 前置条件，也区分了冲突与存储未知。最终异常分支明确保留已提交的两个 Adoption 字段。上述内容改善了原问题，但 R11-01 和 R11-02 阻止其完整关闭。

Mermaid 的 `alt / else / end` 和嵌套经文本结构检查是配对的；**未使用 Mermaid 解析器或渲染器验证**。

本次只读检查了设计全文、第十轮报告、状态机、恢复矩阵、时序图与历史条款。主设计文件未被 Git 跟踪，未找到可用的修订前副本，因此**无法生成或核验完整修订 Diff**；对 R10-01 的变化是依据第十轮报告对照当前内容作出的判断。未运行数据库、应用、并发或故障注入测试；设计中的机制仍是计划，不能据此视为已实现。未修改文件、数据库或 Git 状态。
