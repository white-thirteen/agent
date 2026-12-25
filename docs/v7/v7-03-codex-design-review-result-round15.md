# V7-03 第十五轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`（两次完全独立的外部 OS 进程调用）
- **第一阶段（第十五轮修订）运行元数据（`steps/2159/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`workspace-write`
  - Session ID：`01a26e68-f5f4-7362-86a8-6a9925873ebc` | Duration：`5m47s` | Exit Code：`0`
- **第二阶段（第十五轮独立复审）运行元数据（`steps/2172/output.txt`）**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`（`approval: never`，`--strict-config`）
  - Session ID：`01a26e6e-de3c-78f2-b673-d109c3786f14` | Duration：`3m20s` | Exit Code：`0`
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round15.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

**冻结门禁：FAIL。** 发现 1 项 P2：设计对已提交 Adoption 后的审批中断规定了四分类恢复，但未覆盖没有发生 Adoption 的同类崩溃窗口。上一份第三方报告中的 P2-01 已有针对性修订；本次发现的问题位于另一条恢复路径。

本次为只读静态复审，没有修改文件、数据库或 Git，也没有运行故障注入。审查受输出截断影响，未能逐行核完设计全文及全部指定源码，因此以下不能视为对全文无其他问题的保证；FAIL 有下述明确证据。

**P1：未发现。**

**P2-01：无 Adoption 的 Run 崩溃后，可能把待审批任务当作普通失败收敛。**

- **证据位置：**[设计 §3 状态机](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:348) 允许挂起时 `context_commit_status=NONE`；[同节孤立 RUNNING 规则](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:352) 则规定无提交、无活跃 Intent 的 `(RUNNING, NONE)` 在检查最新 Checkpoint 无提交后置为 `FAILED/NONE`。[§5.3 四分类](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:547) 的前提却是 Adoption 已提交，适用 `RUNNING/COMMITTED`。
- **触发条件：**本次 Run 不需要在线压缩，因此没有 Adoption Intent；退款子图已持久化待处理 Interrupt，但进程在将 outcome 更新为 `WAITING_APPROVAL` 前崩溃。
- **影响：**“没有上下文提交”不能证明“没有待处理审批”。按现有文字实现可能错误收敛旧 Run，进而使准入与待处理审批状态发生冲突，或使恢复行为取决于实现者额外推断。现有源码在发布等待审批前确实读取真实 Interrupt 并绑定审批，见 [agent_runtime.py](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1409)。
- **最小修复：**将权威 Interrupt 四分类推广到无 Adoption 的孤立 `RUNNING/NONE`，按其实际 Anchor、Task、Checkpoint 和审批身份校验；有效中断收敛为 `WAITING_APPROVAL/NONE`，明确冲突持久阻断，未知保持 RUNNING 并拒绝新 Run。只有权威确认无待处理中断及未知副作用后才允许收敛为普通失败。补充该分支的并发与故障注入验收。

**P3：未发现。**

源码与计划的主要区别：当前 `submit` 同时处理普通输入和 continue，`resume_approval` 是独立执行入口；`repair_approval_binding` 可绑定 Interrupt，[`reconcile_context_receipt`](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:929) 只修复回执，不启动图。当前 `_claims` 是进程内占位，`get_run` 依赖进程内记录；PG Lease、持久 Run outcome、冲突阻断表与 fenced saver 是设计计划。`thread_id` 绑定会话，`task_id` 标识逻辑任务，continue 和审批恢复沿用原 Task、创建新的 Run；`workflow_id` 是 task_id 的同值别名。Interrupt 以 Root/Child Checkpoint 为准，审批决定及其绑定以数据库审批和退款记录为准，不能仅以绑定动作或聊天内容替代。

对新增并发契约的静态推演如下：

- **明确冲突与写入窗口：**设计要求持 Lease，在同一事务重验身份、Anchor、旧 outcome，插入 ACTIVE 阻断并 CAS 旧 outcome；写入前崩溃仍保留 RUNNING，由接管者重新分类。Lease 行锁意在串行化准入与阻断创建。
- **UNKNOWN、PG 不可用、对账中：**设计要求保持 RUNNING 或活动阻断并拒绝新 Run；恢复可读后重新分类。人工核验需重新读取 Checkpoint、审批、退款和原 Task，不能仅凭操作员点击。
- **核验成功与解除后崩溃：**设计要求持久化 RESOLVED，显式审批 resume 时沿用原 Task 并重新核验；解除后崩溃从持久状态恢复，不重发旧 SSE。
- **不可恢复、重复请求、换 ID：**设计规定安全终止需确认无待执行或未知副作用，保留禁止原 Task、审批和 Interrupt 恢复的墓碑；重复操作经 Lease 和版本 CAS 后读回权威结果。审批不能跨 Task 绑定。
- **退款未知结果：**设计要求先按原 `operation_id` 核对，未知不重发，已执行复用结果；未执行才经原有策略和幂等入口执行。这些均为计划契约，尚无本轮动态证据。
- **双实例与重启：**设计依赖数据库时间、Lease token 和同事务 fencing 防止旧实例写入；是否覆盖所有写入路径及锁竞争，仍须真实 PG 验证。

十二项回归的静态结论：

| 项目 | 结论 |
|---|---|
| ① Append-only / epoch | 有正式历史与 Task Override 的边界；未动态验证。 |
| ② Frontier / 摘要 | 有规范化、摘要信任边界和测试向量；本轮未执行向量。 |
| ③ Anchor 单头 / 父链 | 设计有唯一索引和 CAS；并发约束待真实 PG 验证。 |
| ④ Intent / 两事务 | 有 PREPARED 唯一约束、冻结与原子终结契约；回滚待验证。 |
| ⑤ Adoption 屏障 | 规定确认后进入下游；实际图执行顺序待验证。 |
| ⑥ Pending Writes | 规定窗口 A 的六项证明和受控重放；待故障注入。 |
| ⑦ Lease / fencing / saver | 规定同事务验 token；僵尸写阻断待双实例验证。 |
| ⑧ Override / 迁移 | 有恢复和旧数据引导设计；兼容性待验证。 |
| ⑨ HITL | **FAIL：无 Adoption 的崩溃窗口存在 P2-01。** |
| ⑩ Run outcome / 幂等 | Adoption 双槽位及冲突 CAS 有规定；`RUNNING/NONE` 恢复受 P2-01 影响。 |
| ⑪ SSE | 区分服务端入队与客户端收到，并规定 UNKNOWN；待崩溃测试。 |
| ⑫ V6 / V7-02 / V7-05 | 文本保留既有指纹与摘要边界，主动压缩调度留给 V7-05；未运行兼容回归。 |

§9、§10 的 Mermaid `opt` / `alt` / `end` 嵌套从文本检查是配对的；未运行 Mermaid 渲染器。历史附录明确废弃上一轮“无持久阻断即可普通重试”的旧规则，第三方报告保留为历史审查事实。以上均不构成实现或动态验证通过。
