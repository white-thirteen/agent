# V7-03 第二十轮独立只读架构复审归档（双 Session 原生运行证据 + 原始复审报告）

## 0. 外部宿主原生运行元数据（Antigravity 宿主实采）

### 第一阶段：Codex 定向设计修订 Session（`workspace-write`）
- **CLI 版本**：`OpenAI Codex v0.175.0`
- **Session ID**：`01a2744e-71ab-7aa2-827f-3778500c4d6a`
- **Model**：`gpt-6.1-terra`（provider: `custom`）
- **Reasoning Effort**：`high`（`--strict-config`）
- **Approval Policy**：`never`
- **Sandbox**：`workspace-write [workdir, /tmp, $TMPDIR]`
- **Workdir**：`D:\py\agent-project\agent`
- **执行回合**：9 个连续回合（全部 Exit Code `0`）：`task-2725`（3m44s）、`task-2733`（4m07s）、`task-2742`（3m45s）、`task-2753`（3m05s）、`task-2765`（3m04s）、`task-2774`（3m07s）、`task-2787`（2m51s）、`task-2800`（5m04s）、`task-2813`（2m30s）
- **修订前主设计快照**：`1,183` 行，`151,023` bytes，`SHA-256 = 3776e5dcdd395812f9307a4777a5e789fb7dc0510aa70029cc0851e34ac81e5f`
- **修订后主设计文件**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`，`1,454` 行，`SHA-256 = 9602145f58f7519219a01ed697ef5d69bd67cca47be9ff5e1a4deefa1c4e5e1e`
- **复审提示词文件**：`docs/v7/v7-03-codex-design-review-prompt-round20.md`，`126` 行，`SHA-256 = b674a900eaa105408e6ddcb7789abf47184052b5956ae11ea2cada7655e1a009`

### 第二阶段：全新独立只读架构复审 Session（`read-only`）
- **CLI 版本**：`OpenAI Codex v0.175.0`
- **Session ID**：`01a27471-2a9e-7cb0-98a3-34bd223b8d7d`（与第一阶段完全独立进程与 Session）
- **Model**：`gpt-6.1-terra`（provider: `custom`）
- **Reasoning Effort**：`high`（`--strict-config`）
- **Approval Policy**：`never`
- **Sandbox**：`read-only`
- **Workdir**：`D:\py\agent-project\agent`
- **执行回合**：15 个连续只读回合（全部 Exit Code `0`，零派生子 Agent，零截断）：
  - Turn 1（`task-2822`, 2m45s）：设计 1–50、1401–1425，`app/streaming/subscription.py` 1–64
  - Turn 2（`task-2830`, 4m18s）：设计 51–550（20 段 × 25 行）
  - Turn 3（`task-2838`, 4m27s）：设计 551–1050（20 段 × 25 行）
  - Turn 4（`task-2850`, 4m04s）：设计 1051–1400、1426–1454（16 段，达成 1–1454 100% 覆盖）
  - Turn 5（`task-2879`, 4m56s）：`app/runtime/agent_runtime.py` 1–1855（24 段）
  - Turn 6（`task-2885`, 4m34s）：`models.py`、`context.py`、`refund_checkpoint.py`、`state.py`、`refund/builder.py`（20 段）
  - Turn 7（`task-2892`, 2m13s）：`domain/refunds.py`、`tools/implementations/refunds.py`、`tools/policy.py`、`workflows/approvals.py`、`infrastructure/checkpoint.py`、`infrastructure/sessions.py`（22 段）
  - Turn 8（`task-2898`, 2m07s）：`app/tools/executor.py` 及 `migrations/001..011`（21 段）
  - Turn 9（`task-2904`, 1m51s）：LangGraph Postgres `aio.py`、`__init__.py`（19 段）
  - Turn 10（`task-2910`, 1m49s）：`streaming/events.py`、`formatter.py`、`response.py`、`api/routes/agent.py`、`services/agent_service.py`、`knowledge/{embedding,fusion,retriever,reranker}.py`（18 段）
  - Turn 11（`task-2916`, 2m18s）：`knowledge/{context_builder,builder}.py`、`context/{profiles,builder,models}.py`（22 段）
  - Turn 12（`task-2922`, 2m22s）：`model_gateway.py`、`supervisor.py`、`docs/v7/v7-01-prompt-profile-and-kv-cache-design.md`（24 段）
  - Turn 13（`task-2928`, 1m58s）：`context/{archive_store,compaction,maintenance,manager,migration}.py`（20 段）
  - Turn 14（`task-2934`, 2m29s）：`context/repository.py`、`docs/STATE.md`（24 段，达成 51/51 100% 覆盖）
  - Turn 15（`task-2940`, 3m01s）：只读自动化校验 + 最终独立裁决报告
- **工作区边界校验**：`git diff --name-only` 为空（零已跟踪文件变更）；仅新增/更新本轮允许的 3 个 `docs/v7/` 文档，未改动业务代码、Schema、Migration、数据库、历史报告或 Git 历史。

---

## 以下为第二阶段 Codex CLI 原文输出（未改动一字）

# V7-03 第二十轮独立只读架构复审报告

## 1. 总体裁决

**静态设计冻结门禁未通过；当前不建议进入 V7-03 编码阶段。** 发现一项 SSE 多事件发布状态契约缺口，以及两项影响实施理解或源码追溯的文档问题。

| 审查维度 | 结果 | 范围 |
|---|---|---|
| `STATIC_DESIGN_VERIFIED` | **FAIL** | 存在下列未闭合设计问题 |
| `SOURCE_CONTRACT_VERIFIED` | **PASS（所审源码事实）** | 已核读指定 51 个文件；PASS 表示下表所列基线事实有源码依据，不表示规划实现已存在 |
| P1 | **0** |  |
| P2 | **1** | SSE 两事件发布结果缺少明确聚合语义 |
| P3 | **2** | 恢复调用措辞不一致；Saver 源码定位错误 |
| `IMPLEMENTATION_NOT_VERIFIED` | **未验证** | 包括真实 PostgreSQL 012 迁移、触发器、双实例和故障注入 |

本轮未执行数据库迁移、应用测试或真实双实例故障注入；未修改文件。静态复审和源码核对不能替代实施期验证。

## 2. 发现清单

### R20-P2-01：失败 SSE 的两个终态事件缺少可恢复的发布结果聚合规则

**证据：** [设计 §4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:794)要求可对账失败的 `error` 和 `done(FAILED)` 均携带标识；[第 801–804 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:801)却只规定单个 `sse_publish_status` 从 `UNKNOWN` 更新为入队、未入队或失败前已入队。现有 [_finalize](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1495) 分别发布 `error` 和 `done`；[subscription.close](/D:/py/agent-project/agent/app/streaming/subscription.py:27) 会清空队列。

**触发路径：** `error` 已入队后，`done` 发布前崩溃；或 `error` 入队后队列满，`done` 发布使订阅关闭并清空队列。设计没有说明单个持久状态究竟记录哪一个事件、何时更新，以及如何表示两次尝试的部分成功。

**影响：** 不会回滚已提交 Anchor，但服务端诊断状态可能把不同发布事实映射成同一结果，或在两次发布之间过早从 `UNKNOWN` 转为已知状态。客户端是否最终收到事件仍不可证明。

**最小修复：** 明确单字段只代表哪个事件，或定义两事件的持久化结果与聚合规则；明确两个事件之间崩溃、队列满清空和结果更新失败时的状态，以及何时允许离开 `UNKNOWN`。实施期覆盖这些窗口。

### R20-P3-01：受控恢复的“同一调用”与时序图的续跑描述不一致

**证据：** [恢复矩阵第 890 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:890)称停顿后执行 TX #2，再“同一恢复调用内”继续原 Graph；[时序图第 1245–1249 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1245)则描述 `ainvoke` 停顿返回、TX #2 后再次向 LangGraph 发起续跑。

**影响：** 实施者可能将同一 *Run 身份*误解为同一个尚未返回的 `ainvoke` 调用。当前证据不足以断言框架无法支持某种实现，但文档表达本身不一致。

**最小修复：** 统一为明确的调用序列，区分同一 Run 与调用次数，并说明第二次调用的输入、配置和上下文。实际 `interrupt_after` 行为仍须实施测试。

### R20-P3-02：异步 Saver `_cursor` 源码行号定位错误

[设计第 1081 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1081)将 `_cursor` 指向 `aio.py:345–380`；实际该范围是 `adelete_thread` 和 `aprune` 的开头，`_cursor` 位于 [aio.py:417](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:417)。

**影响：** 不改变设计语义，但妨碍实施者核对连接、pipeline 和事务行为。

**最小修复：** 更正源码定位，并检查同段其他定位是否仍对应当前安装版本。

### 已记录疑点的闭环

| 待复核点 | 结论与证据 |
|---|---|
| Outcome→Intent 外键未包含 `run_id` | **不能仅凭缺列认定缺陷。** [设计第 993 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:993)明确允许新 reconcile Run 引用已验证的原 Run adoption；正常 TX #2 又按 `intent.run_id` 锁定并核验 Outcome、Task、指针和状态，[第 760–768 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:760)。跨 Run 引用的运行时权威校验及触发器仍须实施验证。 |
| `interrupt_after` 后的续跑 | **文档措辞未闭合**，见 R20-P3-01；不能据此声称已验证框架行为。 |
| Reconcile 跨 Run 继承 adoption | **设计有明确意图和身份校验要求**：[第 993 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:993)与[第 661–663 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:661)。不意味着触发器或数据库实现已验证。 |
| Archive 排序索引未见替换 SQL | [设计第 128 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:128)明确要求排序索引带 generation；给出的 SQL 是迁移契约的一部分，实施任务还要求完成全部索引。现阶段记录为**实施验收项**，不能将现有旧索引当成已满足该要求。 |
| 当前 reconcile Guard 和工具只读边界 | **规划与现状已区分。** 当前 Guard 允许 `not_executed` 恢复路径；[设计第 946–950 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:946)要求新成功对账路径在多层执行入口实施只读限制。尚未实现，非已实现能力。 |

## 3. Round 19 遗留问题核验

| 遗留项 | 本轮结论 |
|---|---|
| **R19-P2-01：世代与迁移** | 设计补充了停写、孤儿及引用预检、父子回填、复合唯一键/FK、旧约束切换与失败回滚要求；还规定历史退款存在时保留 Session，重建前清空 Saver 三表并递增 generation。见[设计第 111–132 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:111)、[第 134–278 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:134)、[第 331 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:331)。**静态契约已补充；不能关闭真实 PG 实施验证。** Archive 数组触发器及禁止被引用 Archive 删除/身份变更的权限还须验证。 |
| **R19-P2-02：SSE 七跳与白名单** | 七跳顺序及 `error`/`done` 白名单变更已有设计，当前源码白名单确实尚无两个新字段；新旧客户端需回查 `get_run`。但两事件的发布状态聚合存在 **R20-P2-01**，因此本轮不能完整关闭发布契约。 |
| **R19-P3-01：三元组与 Archive 发布** | 总图及恢复图使用 `(thread_id, generation, fencing_token)`；源码使用 `os.link`。扫描命中的旧二元组与 `os.replace` 均在历史废弃记录中。文本层面已修正。 |
| **Saver 全方法** | 反射枚举的 24 个名称均出现在 §6.2；分类见下表。**名称覆盖不证明运行角色和继承旁路已被实际封堵。** |

Saver 方法逐项分类：

| 分类 | 方法 |
|---|---|
| 同事务 fencing 后允许写 | `aput`、`aput_writes` |
| 隔离边界内允许读 | `aget`、`aget_tuple`、`alist`、`aget_delta_channel_history`、`get`、`get_tuple`、`list`、`get_delta_channel_history` |
| 纯辅助 | `get_next_version` |
| 拒绝危险写入或破坏性操作 | `put`、`put_writes`、`delete_thread`、`adelete_thread`、`prune`、`aprune`、`copy_thread`、`acopy_thread`、`delete_for_runs`、`adelete_for_runs` |
| 受限或防旁路 | `setup`、`from_conn_string`、`with_allowlist` |

## 4. 故障场景设计核验

文档明确将第 1051–1064 行称为**新增 12 类**，与既有 **27 类**并列，合计 39；这与请求中“原 33 类 + 新增 6 类”的分组口径不同。本报告按文档可核对的 **15 + 12 + 12** 列出；另有十类 HITL 矩阵，不将其误称为已执行测试。

| 类别 | 逐类静态核验 | 证据 |
|---|---|---|
| 既有 15 类：reconcile | 1 创建前；2 创建后；3 查询前；4 查询后；5 TX #1 后；6 TX #2 后；7 双实例；8 模式不可读；9 绑定异常；10 伪装模式；11 再调退款；12 跨 Task 审批；13 已完成重试；14 旧 Run FAILED；15 有/无 Adoption。均列明复用、Graph、退款工具和对账预期。 | [设计第 954 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:954) |
| 既有 12 类：生命周期与 ABORT | 1 删除前 token；2 Lease 已删除；3 同 ID 重建；4 Outcome 竞争；5 Checkpoint 竞争；6 删除与续租；7 并发重建；8 Saver 独立连接；9 TX #1 后；10 ABORT 后；11 ABORT 与 TX #2 竞争；12 ABORT 后重发。均给出世代、token、锁序及允许写入预期。 | [设计第 974 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:974) |
| 新增 12 类 | 1 退款后重建；2 审批并发；3 Summary 归属不明；4 回填崩溃；5 复合 FK 孤儿；6 关闭与递增竞争；7 引用旧 Summary；8 error 事件；9 done 格式化；10 队列满；11 客户端混淆；12 Saver 旁路。8–10 的多事件状态仍受 R20-P2-01 影响。 | [设计第 1049 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1049) |

上述为**设计预期的逐类检查，39 项均未作真实故障注入**。文档另列退款优先十二类及 HITL 十类矩阵，见[第 1017 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1017)和[第 1032 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1032)；它们不得因上表编号相似而视为已测试。

## 5. 十二项全局架构回归验证表

| 核验项 | 设计章节 | 关键源码 | 读取范围 | 核心不变量 | 证据 | 结果 | 遗留问题 |
|---|---|---|---|---|---|---|---|
| 1. State/Checkpoint 与 V6 | §1、§7 | [state.py](/D:/py/agent-project/agent/app/graph/state.py:21)、[knowledge/builder.py](/D:/py/agent-project/agent/app/graph/specialists/knowledge/builder.py:82) | 1–127；1–655 | 公共历史与子图私有检索状态分离 | `retrieval_observation` 与引用恢复 | 源码契约 PASS | 实施后回归未运行 |
| 2. V7-02 Profile/TrustedContext/指纹 | §1、§8 | [profiles.py](/D:/py/agent-project/agent/app/context/profiles.py:66)、[model_gateway.py](/D:/py/agent-project/agent/app/runtime/model_gateway.py:185) | 1–449；1–605 | 四重应用层指纹与可信上下文边界保留 | Gateway 消费 `history_scope`，输入哈希覆盖最终消息和绑定 | 源码契约 PASS | V7-03 接线未实现 |
| 3. Append-only 与 Epoch | §1、§7、§8 | [agent_runtime.py](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:967) | 1–1855 | 已完成公开交互按 Task 分组，摘要低信任 | 设计向量及角色约束 | 静态检查通过 | Frontier 实现与向量测试未运行 |
| 4. Intent 与 TX #1/#2 | §2–§4 | [supervisor.py](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:201) | 1–257 | Intent、Anchor、Outcome 在规定事务中一致推进 | [设计第 724 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:724) | 静态契约已定义 | 事务、锁和 CAS 未实现验证 |
| 5. Pending Writes 与恢复 | §5 | [aio.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312) | 1–791 | 六项证明通过才受控恢复 | [设计第 876 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:876) | **FAIL** | R20-P3-01；框架恢复流未实测 |
| 6. Lease/Fencing/Generation | §2.1、§6 | [checkpoint.py](/D:/py/agent-project/agent/app/infrastructure/checkpoint.py:47) | 1–81 | 每次受保护写同事务验证三元组 | 现有池为 autocommit，设计要求新受控池 | 静态契约已定义 | 双实例与 ContextVar 未验证 |
| 7. 跨世代迁移 | §2.1 | [008](/D:/py/agent-project/agent/migrations/008_context_archive.sql:1)、[009](/D:/py/agent-project/agent/migrations/009_context_compaction.sql:1)、[010](/D:/py/agent-project/agent/migrations/010_context_revision.sql:1) | 1–19；1–38；1–15 | 停写、可证明回填、复合键隔离 | [设计第 128–132 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:128) | 静态契约已补充 | 012 SQL、索引及触发器待真实 PG |
| 8. Session 关闭与重建 | §2.1 | [sessions.py](/D:/py/agent-project/agent/app/infrastructure/sessions.py:39)、[004](/D:/py/agent-project/agent/migrations/004_refund_approvals.sql:25) | 1–59；1–59 | 审计保留、旧 Saver 清理、世代递增 | [设计第 111 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:111) | 静态契约已定义 | 删除、重建和竞争未实测 |
| 9. HITL/退款/Reconcile | §2.6–§2.7、§5.3 | [refunds.py](/D:/py/agent-project/agent/app/domain/refunds.py:311)、[refund builder](/D:/py/agent-project/agent/app/graph/specialists/refund/builder.py:152) | 1–437；1–919 | 成功副作用优先对账，旧 Run 不改写 | 订单与申请成功同事务；设计要求只读 reconcile | 源码及静态契约核对 | 只读入口与双实例未验证 |
| 10. SSE 七跳与客户端 | §4.4 | [events.py](/D:/py/agent-project/agent/app/streaming/events.py:26)、[subscription.py](/D:/py/agent-project/agent/app/streaming/subscription.py:18) | 1–44；1–64 | 先持久 UNKNOWN；标识贯穿事件与回查 | 当前白名单未含规划字段 | **FAIL** | R20-P2-01 |
| 11. Saver 方法边界 | §6.2 | [aio.py](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:237)、[同步 Saver](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/__init__.py:268) | 1–791；1–677 | 公开写入口受控，危险方法拒绝 | 两类各 24 个名称均列出 | 名称覆盖 PASS | R20-P3-02；封堵未实现验证 |
| 12. V5 RAG 与专业 Agent | §13 | [retriever.py](/D:/py/agent-project/agent/app/knowledge/retriever.py:128)、[refund builder](/D:/py/agent-project/agent/app/graph/specialists/refund/builder.py:69) | 1–260；1–919 | 保留 Hybrid/RRF/BGE 和退款边界 | 已核读现有调用与结果契约 | 源码契约核对 | Order Specialist 未列入本次 51 文件全文清单；端到端回归未运行 |

## 6. 只读自动化校验

- **Mermaid：** §9、§10、§11 嵌套均归零，无不匹配 `else`/`and`/`option` 或多余 `end`；最大深度分别为 **1、4、0**。这是块嵌套检查，**不是 Mermaid 渲染或完整语法验证**。
- **文本扫描：** 指定二元组、`os.replace` 仅命中[历史废弃记录第 1427、1429 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1427)；未命中指定“草案”“修订中”、Unicode replacement character 或所列乱码模式。扫描不能证明不存在所有可能形式的乱码。
- **`reconcile-binding-v1`：** 实算 SHA-256 为 `290bd220bd20d01798ba1b3a271c76c564cba2ed2980506b0e7dcbd8a2ffeca0`，与[文档声明](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:656)一致。只复算该单组向量，未做跨实现验证。
- **Saver 反射：** `AsyncPostgresSaver` 和 `PostgresSaver` 各有 **24** 个公开可调用名称，集合相同；§6.2 均逐名列出，遗漏 **0**。这不验证权限、覆盖方法或继承旁路的实际执行效果。

## 7. 阅读覆盖率

主设计 [V7-03](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:1) 已按 25 行以内的连续区间读取 **1–1454，共 59 段**，零跳读、零截断。

指定 **51/51 文件**均已按连续区间完整读取，范围如下：

1. `app/runtime/agent_runtime.py` 1–1855；2. `app/runtime/models.py` 1–115；3. `app/runtime/context.py` 1–71；4. `app/runtime/refund_checkpoint.py` 1–185；5. `app/graph/state.py` 1–127。
2. `app/graph/specialists/refund/builder.py` 1–919；7. `app/domain/refunds.py` 1–437；8. `app/tools/implementations/refunds.py` 1–250；9. `app/tools/policy.py` 1–200；10. `app/tools/executor.py` 1–798；11. `app/workflows/approvals.py` 1–406；12. `app/infrastructure/checkpoint.py` 1–81。
3. `migrations/001_sessions.sql` 1–7；`002_deferred_thread_uniqueness.sql` 1–5；`003_demo_orders.sql` 1–12；`004_refund_approvals.sql` 1–59；`005_approval_subject_constraint.sql` 1–6；`006_knowledge_vectors.sql` 1–34；`007_knowledge_sparse.sql` 1–12；`008_context_archive.sql` 1–19；`009_context_compaction.sql` 1–38；`010_context_revision.sql` 1–15；`011_preference_control.sql` 1–14。
4. `app/infrastructure/sessions.py` 1–59；LangGraph Postgres `aio.py` 1–791、`__init__.py` 1–677；`app/streaming/subscription.py` 1–64、`events.py` 1–44、`formatter.py` 1–20、`response.py` 1–19。
5. `app/api/routes/agent.py` 1–97；`app/services/agent_service.py` 1–104；`app/knowledge/embedding.py` 1–228、`fusion.py` 1–91、`retriever.py` 1–260、`reranker.py` 1–136。
6. `app/graph/specialists/knowledge/context_builder.py` 1–189、`builder.py` 1–655；`app/context/profiles.py` 1–449、`builder.py` 1–142、`models.py` 1–146；`app/runtime/model_gateway.py` 1–605；`app/graph/nodes/supervisor.py` 1–257。
7. `docs/v7/v7-01-prompt-profile-and-kv-cache-design.md` 1–293；`docs/STATE.md` 1–277；`app/context/archive_store.py` 1–105、`compaction.py` 1–212、`maintenance.py` 1–473、`manager.py` 1–599、`migration.py` 1–65、`repository.py` 1–781。

## 8. `IMPLEMENTATION_NOT_VERIFIED`

以下均须留待设计问题修订后，在编码和隔离环境中验证：

- PostgreSQL **012 完整迁移**：停写预检、单生命周期身份证明、回填、旧约束切换、复合键/FK、索引及失败回滚。
- `archive_refs` 触发器、被引用 Archive 的删除/身份变更限制、双向延迟触发器及运行角色权限。
- 受控 Session 删除、保留审计、同 ID 重建、generation 递增、Saver 三表清理和旧写者苏醒。
- Fenced Saver 的全部写路径、24 个公开方法实际封堵、Root/Child `ContextVar` 传播、锁序及真实 PG 死锁测试。
- Pending Writes 六项证明、`interrupt_after` 停顿与续接、冻结解除、ABORT/TX #2 竞争及幂等重入。
- 退款成功优先对账、只读 reconcile 的所有工具和 Domain 入口、审批绑定及跨 Run/Task/Generation 拒绝。
- SSE 七跳端到端、白名单、两事件部分发布、断连、队列满、旧客户端回查和 R20-P2-01 修复后的状态持久化。
- 文档中的 **39 类双实例故障推演**及另外列出的 HITL/退款矩阵；V5/V6/V7-02 完整回归、真实模型及供应商缓存观测。
