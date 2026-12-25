# V7-03 第二十一轮独立只读架构复审归档（双 Session 原生运行证据 + 原始复审报告）

## 0. 外部宿主原生运行元数据（Antigravity 宿主实采）

### 第一阶段：Codex 定向最小修订 Session（`workspace-write`）
- **CLI 版本**：`OpenAI Codex v0.175.0`
- **Session ID**：`01a274a9-1eff-7e72-bc27-c71576a98ea7`
- **Model**：`gpt-6.1-terra`（provider: `custom`）
- **Reasoning Effort**：`high`（`--strict-config`）
- **Approval Policy**：`never`
- **Sandbox**：`workspace-write [workdir, /tmp, $TMPDIR]`
- **Workdir**：`D:\py\agent-project\agent`
- **执行回合与退出码**：`task-2968`（5m35s），Exit Code `0`，零派生子 Agent
- **修订前主设计快照（Round 20 基线）**：`1,454` 行，`SHA-256 = 9602145f58f7519219a01ed697ef5d69bd67cca47be9ff5e1a4deefa1c4e5e1e`（宿主备份路径：`scratch/v7-03-design-before-round21.md`）
- **修订后主设计文件**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`，`1,463` 行，`SHA-256 = 1af5c6df727b44285de133fda42c89c727550769d4ffc3849aaa7723944a9dce`（精确 Diff 共 `124` 行，`scratch/v7-03-round21-diff.patch`）
- **复审提示词文件**：`docs/v7/v7-03-codex-design-review-prompt-round21.md`，`18` 行，`SHA-256 = feff13273466b86912cf7da3bc1085a40a7410fa03ea2c53dd214900d40ca3fc`

### 第二阶段：全新独立只读架构复审 Session（`read-only`）
- **CLI 版本**：`OpenAI Codex v0.175.0`
- **Session ID**：`01a274af-2db4-7133-be7a-581573dc9c7e`（与第一阶段完全独立进程与 Session）
- **Model**：`gpt-6.1-terra`（provider: `custom`）
- **Reasoning Effort**：`high`（`--strict-config`）
- **Approval Policy**：`never`
- **Sandbox**：`read-only`
- **Workdir**：`D:\py\agent-project\agent`
- **执行回合与退出码**：`task-2984`（3m22s），Exit Code `0`，零派生子 Agent
- **宿主工作区边界校验**：`git diff --name-only` 为空（0 个已跟踪文件修改）；宿主基于 Round 20 快照确认本轮仅变更允许的 3 个 `docs/v7/` 文件（主设计文档 + Round 21 提示词 + 本归档报告），未修改任何 Python 业务代码、State/Checkpoint Schema、Migration、数据库、历史轮次报告或 Git 历史。

---

## 以下为第二阶段 Codex CLI 原文输出（未改动一字）

# V7-03 第二十一轮独立只读架构复审报告

## 1. 总体裁决

| 项目 | 结论 |
|---|---|
| **STATIC_DESIGN_VERIFIED** | **FAIL** |
| **SOURCE_CONTRACT_VERIFIED** | **PASS**：本轮所核对的现有源码行为及修订后的 Saver 定位相符；这不代表计划实现已验证 |
| **发现数量** | **P1 = 0，P2 = 1，P3 = 0** |
| **静态设计冻结候选门禁** | **不满足**：续跑途中崩溃的分类存在真实矛盾 |
| **IMPLEMENTATION_NOT_VERIFIED** | 本轮未验证，详见第 7 节 |

三个上轮问题的定向修订中，SSE 聚合规则和 Saver 源码定位已闭合；两次外部调用的措辞已统一，但新增的续跑崩溃分类与既有 Completion 提交路径冲突，因此 R20-P3-01 **不能整体关闭**。

此外，主设计是未跟踪文件，未取得可独立校验的 Round 20 完整快照。本报告只能核对当前文件、其哈希及宿主提供的精确 Diff，**不能独立证明整个文件的修改边界**。

## 2. 三个遗留问题关闭核验

| 问题 | 结论 | 证据 |
|---|---|---|
| **R20-P2-01：失败 SSE 序列聚合** | **关闭**。四态、发布前屏障、`error → done(FAILED)` 序列、部分成功与满队清空、结果条件回写均已明确。 | [DDL](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:488)、[发布契约](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:801)、[场景 8–10](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1064)、[订阅队列源码](D:/py/agent-project/agent/app/streaming/subscription.py:18) |
| **R20-P3-01：停顿后的调用序列** | **部分修复，不能关闭**。第一次调用返回、TX #2、必要时第二次独立调用已统一；但“续跑途中崩溃均按状态 5a”与后续 Completion Intent 冲突，见 R21-P2-01。 | [调用及崩溃分类](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:836)、[Completion TX #1](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:732)、[恢复矩阵](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:892) |
| **R20-P3-02：Saver 源码行号** | **关闭**。`_cursor`、`aput`、`aput_writes`、`adelete_thread`、`aprune` 的定位与本机安装源码一致。 | [设计 §6.1](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1083)、[已安装 aio.py](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:417) |

## 3. 十项必查清单

| # | 核验结论与证据 | 未验证的实施边界 |
|---|---|---|
| 1 | **PASS**。DDL、状态机、发布契约、状态 5b 和场景 8–10 使用四态；旧枚举仅见历史记录及废弃说明。[DDL](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:488)、[状态机](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:665)、[5b](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:898) | 未执行数据库约束或状态迁移测试。 |
| 2 | **PASS**。普通终态及可对账失败均要求有效 Lease 下持久确认 `UNKNOWN`；未确认须回读，仍无法确认则不发布。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:801) | 屏障提交、读回及 Lease 失效时的实际发布阻断未测试。 |
| 3 | **PASS**。成功序列为 `done`，失败序列为 `error` 后 `done(FAILED)`；全部尝试完才更新结果，事件间崩溃及回写歧义保留未知或按权威回读。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:802) | 未注入事件间崩溃或回写失败。 |
| 4 | **PASS**。聚合覆盖全入队、无订阅、关闭和后一个事件满队；现有 `publish` 返回 `None`，`QueueFull` 会调用 `close` 清队列。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:803)、[源码](D:/py/agent-project/agent/app/streaming/subscription.py:18) | 返回入队结果及聚合判断均为计划改动，未运行 SSE 测试。 |
| 5 | **PASS**。七项不变量、历史诊断保留、重复 finalize、13 字段 RunView 与权威读取规则均有明确规定。[不变量](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:806)、[读取顺序](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:556) | 未验证数据库投影、缓存切换和 finalize 幂等。 |
| 6 | **源码契约 PASS；计划实现未验证**。源码恢复已完成任务的 writes，跳过已有 writes 的任务，在 `after_tick` 提交 checkpoint 后检查 `interrupt_after`；异步退出会等待后台任务。[重放](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:835)、[停顿](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:763)、[runner](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3525)、[退出等待](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_executor.py:194) | 实际图、Fenced Saver 与 TX #2 的组合行为未实测；源码证据不替代故障注入。 |
| 7 | **PASS**。仅 Adoption 且需要继续时，在 TX #2 后以无 `checkpoint_id`、无该 `interrupt_after` 的新调用续跑；Completion 不续跑，沿用 Run/Task 身份。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:836)、[时序图](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1249) | 新调用的实际 checkpoint 选择、身份与 ContextVar 传播未测试。 |
| 8 | **FAIL**。Lease 衔接、重新取得递增 token、状态 6/4 以及无活跃 Intent 时先退款再 HITL 的规定存在；但第二次调用**途中**出现新的 Completion Intent 时不能一律归状态 5a。见 R21-P2-01。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[状态矩阵](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:892)、[退款优先](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:937) | Lease 过期、换实例和各崩溃窗口未注入验证。 |
| 9 | **PASS**。`_cursor` 在 417–457 行、定义行 418；`aput` 在 237–310，`aput_writes` 在 312–344，`adelete_thread` 在 345，`aprune` 在 368；SQL 选择与返回配置的描述相符。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1083)、[aput](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:237)、[aput_writes](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312)、[_cursor](D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:417) | Fenced Saver 覆盖、事务原子性和危险入口封堵尚未实施验证。 |
| 10 | **FAIL**。§5.1 与 §5.3 对续跑中再次崩溃的无条件状态 5a 描述，和正常时序中的 Completion TX #1 冲突；§9–§11 的 Mermaid 控制块嵌套扫描通过。历史旧枚举及旧措辞已标明废弃。[§5.1](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)、[§5.3](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:894)、[§9](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1216)、[历史说明](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1432) | 嵌套扫描不是 Mermaid 渲染验证，也不是执行时序验证。 |

## 4. Findings

### R21-P2-01：第二次续跑途中的崩溃被无条件归为状态 5a

**证据与触发路径：** [§5.1](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)称 Adoption TX #2 后，续跑发起前**或途中**崩溃时为 `FINALIZED`、无活跃 Intent、旧 Run `(RUNNING, COMMITTED)`，按状态 5a 处理；[§5.3 状态 3](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:894)也将再次崩溃概括为状态 5a。

但第二次调用会继续运行至 `run_finish`。[§4.2](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:732)规定该节点可执行新的 `TASK_COMPLETION` TX #1，将新 Intent 置为 `PREPARED`，并使 outcome 成为 `COMMIT_PENDING/PENDING`；[§9 时序图](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1216)也包含该步骤。此后若在 `aput_writes` 前、完整 pending writes 后或 checkpoint 后崩溃，应依据持久事实进入相应状态 2、3、4 等分类，而不是满足“无活跃 Intent”的状态 5a。完成 TX #2 后又可能进入状态 5b。

**影响：** 文档向恢复实现者提供了互相冲突的分类指令，可能导致绕过新 Completion Intent 的检查，或在正确实现拒绝 5a 前提时无法按文档恢复。该问题属于恢复与提交边界的 **P2** 架构缺陷。

**建议的最小修订：** 将状态 5a 限定为 Adoption 已终结、**当前无活跃 Intent 且旧 outcome 满足状态 5a 前提**的窗口；第二次调用途中崩溃时先重新读取权威 Intent、Checkpoint、Anchor 和 outcome，再按完整恢复矩阵分类。保留“不得重做已提交 Adoption”和退款层先于 HITL 分类的约束。

## 5. 直接关联的既有设计核查

- **TX #1/#2、Anchor 与 Adoption：** 保持了 Adoption 先完成 TX #2，再允许下游生成 Completion Intent 的设计；但续跑崩溃分类与后者冲突，不能确认这一关联设计完全未受破坏。
- **业务对账：** 对于满足状态 5a 前提的旧 Run，先退款对账、再视结果进入 HITL 分类的规则仍在。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:937)
- **Lease fencing：** 同一有效三元组可衔接调用；崩溃、过期或换实例须重新取得 Lease 并递增 token。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:838)
- **身份与 SSE 白名单：** 两次调用沿用原 Run/Task；规划中的两个可对账字段须贯穿 `error` 和 `done`，当前源码白名单尚不含它们。[设计](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:794)、[当前源码](D:/py/agent-project/agent/app/streaming/events.py:26)

以上是对当前文本和所给 Diff 的关联复核；由于缺少可验证的修订前完整快照，不能证明主设计其余内容在本轮完全未变化。

## 6. 只读自动化校验与 Diff/Git 边界

| 检查 | 结果 |
|---|---|
| 主设计 SHA-256 | `1af5c6df727b44285de133fda42c89c727550769d4ffc3849aaa7723944a9dce`，UTF-8 解码成功，1,463 行；与宿主给定值一致 |
| Round 21 提示词 SHA-256 | `feff13273466b86912cf7da3bc1085a40a7410fa03ea2c53dd214900d40ca3fc`，UTF-8 解码成功，18 行；与宿主给定值一致 |
| 旧枚举、旧续跑措辞、错误 `_cursor` 行号 | 命中历史记录 [第 1424 行](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1424)和废弃说明 [第 1434 行](D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1434)，未发现非历史正文残留 |
| §9、§10、§11 Mermaid | 三个时序图的 `alt`、`opt` 等控制块嵌套平衡；未运行渲染器 |
| `git diff --name-only` | 空；主设计和 Round 21 提示词均为未跟踪文件，空结果**不能**证明修改范围 |
| `git status --short` | 显示主设计、多个 V7-03 提示词与报告，以及其他未跟踪源码/脚本；Git 对用户全局 ignore 文件提示权限不足 |
| 精确 Diff 边界 | 当前主设计哈希与宿主提供的修订后哈希一致，所核查修订片段与当前文本相符；**未取得完整修订前快照，也未独立验证其 SHA-256 或重建完整 Diff**。因此“仅允许的两个文件发生变化”和“主设计所有变更严格限于三个问题”均未能独立验证。工作区存在其他未跟踪文件，无法仅凭当前状态判定它们是否属于本轮新增。 |

本轮未修改文件、未运行迁移，也未派生子 Agent。

## 7. IMPLEMENTATION_NOT_VERIFIED

以下均留待编码及相应环境验证，不能由本次静态复审推导为已通过：

- 真实 PostgreSQL 中 TX #1/#2、Anchor/Intent 原子更新、约束、锁序及并发死锁行为。
- Pending Writes 六项证明、首次 `ainvoke` 停顿、Checkpoint 持久化、TX #2 后第二次调用，以及各崩溃窗口的实际恢复。
- Fenced Saver 的所有写入口、Lease/ContextVar 传播、过期和双实例接管、旧 token 拒绝。
- Adoption 后续跑进入 Completion 的各持久窗口，包括 R21-P2-01 修订后的重新分类。
- 退款权威对账、HITL 四分类、原 Run/Task 身份与业务副作用幂等。
- SSE `UNKNOWN` 屏障、两事件聚合、队列满清空、断连、结果回写不确定、白名单及客户端 `get_run` 回查。
- 13 字段 RunView、缓存与 PostgreSQL 权威读取切换、重复 finalize 和历史发布诊断保留。
- Mermaid 图的实际渲染，以及真实 PostgreSQL、SSE 和双实例故障注入。
