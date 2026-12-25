# V7-03 第二十二轮独立只读定向复审归档（双 Session 原生运行证据 + 原始复审报告）

## 0. 外部宿主原生运行元数据（Antigravity 宿主实采）

### 第一阶段：Codex 单点最小修订 Session（`workspace-write`）
- **CLI 版本**：`OpenAI Codex v0.175.0`
- **Session ID**：`01a274b8-a593-77a1-83b2-c87106505b21`
- **Model**：`gpt-6.1-terra`（provider: `custom`）
- **Reasoning Effort**：`high`（`--strict-config`）
- **Approval Policy**：`never`
- **Sandbox**：`workspace-write [workdir, /tmp, $TMPDIR]`
- **Workdir**：`D:\py\agent-project\agent`
- **执行回合与退出码**：`task-3003`（2m37s），Exit Code `0`，零派生子 Agent
- **修订前主设计快照（Round 21 基线）**：`1,463` 行，`SHA-256 = 1af5c6df727b44285de133fda42c89c727550769d4ffc3849aaa7723944a9dce`（宿主备份路径：`scratch/v7-03-design-before-round22.md`）
- **修订后主设计文件**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`，`1,468` 行，`SHA-256 = 8377bb166b20833d4e465ee938bb1fc92fc3176bab2e836d6ebdc658fb4cfd62`（精确 Diff 共 `33` 行，`scratch/v7-03-round22-diff.patch`）
- **复审提示词文件**：`docs/v7/v7-03-codex-design-review-prompt-round22.md`，`15` 行，`SHA-256 = fa6ffdefee3a20a51b2d59a88443b84747fca4062bffe5ba045cf800fedb96a6`

### 第二阶段：全新独立只读定向复审 Session（`read-only`）
- **CLI 版本**：`OpenAI Codex v0.175.0`
- **Session ID**：`01a274bc-4945-7be2-8a58-88bfc12583fa`（与第一阶段完全独立进程与 Session）
- **Model**：`gpt-6.1-terra`（provider: `custom`）
- **Reasoning Effort**：`high`（`--strict-config`）
- **Approval Policy**：`never`
- **Sandbox**：`read-only`
- **Workdir**：`D:\py\agent-project\agent`
- **执行回合与退出码**：`task-3018`（3m23s），Exit Code `0`，零派生子 Agent
- **宿主工作区边界校验**：`git diff --name-only` 为空（0 个已跟踪文件改动）；宿主基于 Round 21 快照确认本轮仅变更允许的 3 个 `docs/v7/` 文件（主设计文档 33 行 Diff + Round 22 提示词 + 本归档报告），未修改任何 Python 业务代码、State/Checkpoint Schema、Migration、数据库、历史轮次报告或 Git 历史。

---

## 以下为第二阶段 Codex CLI 原文输出（未改动一字）

# V7-03 第二十二轮独立只读定向复审报告

## 总体裁决

**STATIC_DESIGN_VERIFIED：PASS。** 本轮范围内发现 **P1 = 0、P2 = 0、P3 = 0**。R21-P2-01 在静态设计层面已关闭：Adoption 后续跑崩溃不再无条件归入状态 5a，而是重新读取权威持久事实并按完整恢复矩阵分类。

在继承 Round 20 / Round 21 已通过基线的前提下，**可以宣布 V7-03 静态设计冻结**。该结论不代表实现已完成，也不代表运行时行为已经验证。

- **SOURCE_CONTRACT_VERIFIED：继承既有基线。** 本轮未重新核验全部源码。
- **IMPLEMENTATION_NOT_VERIFIED：** 本轮未运行代码、数据库迁移或故障注入。

## 五项崩溃场景核验

| 崩溃位置 | 持久化事实前提及恢复状态 | 证据与结论 |
| --- | --- | --- |
| 1. Adoption TX #2 后、续跑前 | Adoption 已 `FINALIZED`，无活跃 Intent，原 outcome、Anchor 等满足全部前提，进入 **5a**；先对账退款，再在确认无副作用时进入 HITL 分类。事实异常则拒绝推进。 | [§5.1：838](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[§5.3：896](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:896)、[§10：1255](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1255)。**通过**。 |
| 2. 续跑中、Completion TX #1 提交前 | 尚无活跃 Completion Intent，且 Adoption、旧 outcome 与 Anchor 满足 5a 前提时进入 **5a**；不能仅凭崩溃位置推定事实。 | [§5.1：838](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[§5.3：896](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:896)、[§10：1265](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1265)。**通过**。 |
| 3. Completion TX #1 后、Checkpoint 落盘前 | Completion 为活跃 `PREPARED`，Checkpoint 为 base：无目标常规写入且其他条件合规则 **2**；完整证明通过则 **3**；部分、异常或证明失败则 **7**。 | [§5.1：838](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[§5.3：893](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:893)、[§10：1245](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1245)。**通过**。 |
| 4. Checkpoint 落盘后、Completion TX #2 前 | Completion `PREPARED`，Checkpoint 为 Intent target，Anchor 仍为 base：进入 **4**，核验关联事实后以有效新 token 执行 TX #2，不重放节点。 | [§5.1：838](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[§5.3：895](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:895)、[§10：1261](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1261)。**通过**。 |
| 5. Completion TX #2 后 | Completion 已 `FINALIZED`、无活跃 Intent、Anchor 和 outcome 均为对应权威终态：进入 **5b**，不重复提交或重发事件。SSE 发布状态按持久事实处理。 | [§5.1：838](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[§5.3：898](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:898)、[§10：1255](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1255)。**通过**。 |

接管时须重新获取有效 Lease、递增 fencing token、校验 thread generation，并读取活跃 Intent、最新 Checkpoint 和适用 Pending Writes、Canonical Anchor 与 RunOutcome。未知、漂移或不一致按状态 8 / 9 / 10 或 UNKNOWN 契约拒绝推进。

## 核心不变量及恢复矩阵

设计明确保留已提交的 Adoption 标识与 Anchor，禁止重复 Adoption、重复退款和绕过 Lease / Fencing；两次原恢复调用沿用原 Run / Task 身份。见[调用与接管契约](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:836)。

退款权威成功后的独立对账路径允许受控创建绑定的 Reconcile Run；它沿用原 Task，旧 Run 不被改写为成功，退款执行仍被禁止。这是设计中明确区分的对账流程，见[成功对账契约](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:948)。

本轮复用的[完整恢复矩阵](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:888)保留状态 1、2、3、4、5a、5b、6、7、8、9、10 的既有分类；在本次定向检查范围内未发现修订破坏其他分支的证据。

## Findings

**无。** P1 = 0，P2 = 0，P3 = 0。R21-P2-01 的静态设计修订关闭；框架行为及实际持久化效果仍需实施验证。

## 只读自动化校验

- 主设计文件 UTF-8 严格解码成功，共 **1,468 行**，SHA-256 为 `8377bb166b20833d4e465ee938bb1fc92fc3176bab2e836d6ebdc658fb4cfd62`，与提供的 Round 22 基线一致。
- Round 22 提示词 UTF-8 严格解码成功，共 **15 行**，SHA-256 为 `fa6ffdefee3a20a51b2d59a88443b84747fca4062bffe5ba045cf800fedb96a6`，与提供的基线一致。Round 21 报告也通过 UTF-8 严格解码。
- §9、§10、§11 各一个 Mermaid 图的控制块嵌套检查通过，未发现未闭合或多余 `end`，也未发现不匹配的 `else` / `and`。这是结构检查，**不等同 Mermaid 渲染验证**。
- `git diff --name-only` 无输出；但主设计和多份评审文件在 `git status --short` 中显示为**未跟踪**，因此该命令不能证明这些文件相对历史版本没有变化，也不能独立重建 Round 21→22 的 diff。Git 读取用户级 ignore 配置时报告权限不足。本轮未修改文件。

## 实施阶段验收任务

以下仍须在编码完成后，通过真实 PostgreSQL、实际 FencedPostgresSaver 和故障注入验证：

- 五个崩溃窗口的持久事实与矩阵分类，包括 Completion Pending Writes 的无写入、完整及不完整情况。
- Lease 过期、实例接管、generation 校验和递增 fencing token，以及旧持有者写入被拒绝。
- LangGraph 的受控重放、同步 Checkpoint 落盘、停顿和第二次外部续跑行为。
- Adoption 标识及 Anchor 保留、Completion TX #2 的原子性和幂等收敛。
- 退款权威对账、HITL 中断与审批关联、重复副作用防护及身份保持。
- Completion 终态、SSE 发布状态和崩溃后查询结果；不得把服务端发布状态等同于客户端已收到。
