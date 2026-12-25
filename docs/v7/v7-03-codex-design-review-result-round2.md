# V7-03 第二轮架构设计独立复审报告（Codex CLI）

> **审查工具**：`codex-cli 0.175.0` | **模型**：`gpt-6.1-terra` | **推理等级**：`high` | **沙盒**：`read-only`  
> **审查基线**：`c088f51ceb1132f3d2c7110da966a6d384e0f893`  
> **审查日期**：2026-12-12

## 1. 总体裁决：FAIL

第二轮修订明确了 Canonical Context、临时 Override 和独立 Anchor 的方向，但**恢复和并发发布协议仍有 P1 问题**：检查点与锚点之间的正常崩溃窗口会被误判为损坏；现有的进程内锁加事后 CAS 也不能阻止多个实例先并发执行并写入检查点。

此外，Override 的绑定时机、续接身份和终态转换尚未闭合，序列化协议及旧检查点兼容声明也有 P2 缺口。当前设计**未达到 V7-03 开发门禁**。

复审基于实际 HEAD `c088f51ceb1132f3d2c7110da966a6d384e0f893`。目标设计文档在工作区中未被 Git 跟踪；本次审阅的是其当前内容。全程只读，未运行故障注入或并发实测，因此以下结论是对设计与源码的静态架构复审。

## 2. 十二项逐条结论

1. **Run Override 可恢复性：FAIL。** 设计要求节点检查点携带 `run_override_id` 后再绑定，但现有在线压缩是在模型调用内部发生，结果先写入进程内 `scope.context_history_override`；节点成功返回后才可能把结果写入图状态。[运行时压缩路径](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1132)、[Supervisor 返回更新](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:243)、[Knowledge 子图使用覆盖视图](/D:/py/agent-project/agent/app/graph/specialists/knowledge/builder.py:208)。设计承认模型调用可先消费 Override、随后才写检查点，却在未绑定时丢弃它；未定义调用已发生、节点尚未提交时的重放与用量语义。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:742)

   七类场景中，检查点已含 ID 但数据库仍为 `PREPARED` 的正向修复有方向；普通中断、子图中断、`continue`、HITL、发布失败及重复恢复则仍依赖未定义的图状态传播、恢复入口和跨 Run 身份。尤其 `continue` 创建新的 Run，却要求复用旧 Run 的 Override；单 Run 唯一键与终态重试规则没有说明如何协作。[运行时续接](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:805)、[设计七场景](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:648)

2. **Canonical 与临时 Context：RISK。** `context_ref`、`run_override_id` 和 `source_mode` 的概念区分清楚，但缺少两者同时存在、Override 已发布或丢弃而旧检查点仍引用它、以及检查点与数据库状态不一致时的完整判定表。[数据结构](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:458)、[状态机](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:630)

3. **Frontier 独立比较基准：RISK。** 独立 Anchor 确实提供了独立于检查点 blob 的比较基准；但合法追加和 Epoch 切换会使当前 frontier 与旧 Anchor 不同，设计又要求任何不一致立即拒绝，尚未定义如何先证明合法转换并补写 Anchor。[Anchor](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:435)、[拒绝规则](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:680)

4. **Frontier Hash 确定性：RISK。** JSON 编码、NFC 和非有限数字拒绝已有基础，但 `semantic_kwargs` 只给示例而非完整白名单；嵌套对象键的 NFC 规范化碰撞及数字表示边界也未规定，独立实现可能得到不同结果或丢失语义。[序列化协议](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:580)

5. **多实例并发发布：FAIL。** Anchor 单父唯一索引能防止**两条已提交 Anchor 分叉**，不能在图执行和 Saver 写入之前提供会话互斥。现有 `_claims` 是进程内状态；设计未给跨实例持锁、租约或 fencing 协议，故失败的 CAS 可能发生在模型调用、检查点写入或业务副作用之后。[设计并发策略](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:691)、[运行时本地互斥](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:929)、[Revision 约束](/D:/py/agent-project/agent/migrations/010_context_revision.sql:1)

6. **Summary 旧协议兼容：RISK。** 保留 `summary:{summary_id}` 与原始 `summary.text`、只在渲染边界包装，是正确方向，也符合当前恢复校验和父摘要移除方式。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:534)、[运行时](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1033)、[在线压缩](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1160)。但仅凭格式不能证明“所有旧 Checkpoint 零迁移兼容”：无 Anchor 的引导无法验证建立锚点之前的热历史未漂移，在线压缩遗留状态也需单独处理。[引导方案](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:703)

7. **工具调用历史配对：RISK。** 双向配对和整组预算原则合理，且明确不将工具调用送入现有摘要器；现有摘要器确实拒绝工具消息和带 `tool_calls` 的 AI 消息。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:520)、[摘要器](/D:/py/agent-project/agent/app/context/compaction.py:140)、[预算处理](/D:/py/agent-project/agent/app/context/builder.py:119)。仍需明确重复结果、同组顺序及无法压缩的前缀如何阻止跨组摘要，避免实现者各自解释。

8. **Checkpoint / Revision / Anchor / Override 一致性：FAIL。** 正常情况即可出现“检查点已采纳、Revision 仍 `PUBLISHED` 或已 `APPLIED`、Anchor 尚旧”；设计同时要求正向对账和对任何 Anchor 不匹配立即拒绝，没有规定先后及证明合法转移的依据。现有 `_confirm_context` 只确认 Revision，不执行新表对账。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:676)、[现有确认路径](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:900)

9. **V7-02 四重指纹、TrustedContext、Profile：RISK。** 分离摘要包装与可信上下文、继续以最终消息计算 `input_hash` 的方向兼容；但必须在渲染**之后**计算完整输入指纹，并保持 `history_scope="none"` 不触发历史压缩。现有 Gateway 对 Profile 和 `prevalidated_summary` 有不同路径，设计需逐条接线验证。[Gateway](/D:/py/agent-project/agent/app/runtime/model_gateway.py:221)、[Gateway 指纹](/D:/py/agent-project/agent/app/runtime/model_gateway.py:318)、[Profile](/D:/py/agent-project/agent/app/context/profiles.py:197)

10. **其他 P1/P2：FAIL。** 原文和第二轮仍同时保留相互冲突的规范：前文要求摘要 ID 改为 `epoch_summary:`、使用 v1 Hash，并声明不新增表；第二轮要求保留 `summary:`、使用 v2、新增两表。文档没有足够醒目的整体替代规则，容易按错误条款实施。[旧摘要协议](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:145)、[旧职责边界](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:300)、[第二轮边界](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:784)

11. **过度设计：RISK。** 给当前公共历史增加通用工具消息持久化、配对与摘要治理超出实际投影路径；当前公共历史过滤内部工具调用。[公共历史投影](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1005)。建议先限定公共 `HumanMessage` / 普通 `AIMessage`，保留明确拒绝边界。

12. **分阶段实施能力：RISK。** 有组件和验收清单，但没有按依赖冻结可独立验收的迁移、图状态传播、并发所有权和崩溃恢复任务；在上述协议冲突未解决前，不能安全直接拆任务实施。[验收清单](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:800)

## 3. 问题清单与最小修复建议

### P1

- **P1-01：合法提交窗口与漂移拒绝规则冲突。** 为每种可达组合定义对账顺序和可验证证据：先读取指定真实检查点及持久化 intent，验证旧 Anchor 到新状态的合法转换，幂等补齐 receipt/Anchor；只有不能证明转换时才判漂移。覆盖 Revision 已确认但 Anchor 未写等每个断点。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:680)

- **P1-02：事后 Anchor CAS 不能保证多实例单写者。** 在图执行、Saver 写入及可能的副作用之前，定义跨实例会话所有权与 fencing；明确其与现有 session 锁、租约失效及检查点写入的关系。保留 Anchor CAS 作为版本链防分叉的第二道约束。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:691)

### P2

- **P2-01：Override 绑定和恢复协议不完整。** 指定根图与各相关子图如何写入、传播和读取 ID；定义模型调用后、节点提交前崩溃时的重放和用量；定义 `continue` / `resume` 新 Run 如何关联原 Override，以及终态旧检查点如何处理。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:643)、[实际续接](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:805)

- **P2-02：Override 唯一键与丢弃后重试冲突。** `UNIQUE(user_id, conversation_id, run_id)` 包含 `DISCARDED`，而协议又允许同 Run 复用准备记录及未绑定时丢弃；需明确终态后能否重试、复用还是新建，并让唯一约束与状态机一致。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:481)、[恢复场景](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:648)

- **P2-03：Hash 协议未完全冻结。** 列出语义字段的完整名单、嵌套 JSON 类型和数字规则；定义 NFC 键碰撞拒绝行为，并给跨实现固定输入与摘要测试向量。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:605)

- **P2-04：旧 Checkpoint 兼容和引导保证表述过强。** 将 Anchor 1 定义为**建立时的可信起点**，不声称可检测此前热历史漂移；分别规定无摘要、有已采纳摘要及旧在线压缩遗留状态的加载和失败策略。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:703)、[旧 Summary 契约](/D:/py/agent-project/agent/app/context/models.py:39)、[既有存储约束](/D:/py/agent-project/agent/migrations/009_context_compaction.sql:2)

- **P2-05：正文与修订记录存在可执行规范冲突。** 在文首明确第二轮哪些章节整体取代旧规范，并同步修订或标注旧摘要 ID、Hash 版本、迁移和职责边界，避免实施时选择错误协议。[旧条款](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:145)、[第二轮条款](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:534)

### P3

- **P3-01：工具配对规则可进一步收窄。** 当前公共历史不包含工具消息，可先明确拒绝该类型；若未来开放，再规定一个调用对应一个结果、顺序与不可压缩前缀处理。[设计](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:520)

## 4. 简化建议与开发门禁

建议先以**现有公共文本历史**为范围，冻结跨实例单写者、检查点与 Anchor 的对账表，再完成 Override 的图状态传播与恢复表；通用工具历史扩展可以独立设计。保留现有 Summary 存储协议，并将低信任包装放在最终渲染边界。

修订后应以真实 PostgreSQL 和 Saver 覆盖关键断点及双实例竞争，再安排独立复审。**在 P1/P2 关闭前，V7-03 不具备直接进入开发的条件。**
