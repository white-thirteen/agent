# V7-03 第十九轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`（两个完全隔离的外部 OS 进程会话；各自通过 `exec` / `exec resume` 在同一隔离会话内顺次推进，严格遵守 `model: gpt-6.1-terra`、`reasoning effort: high`、`approval: never`、`--strict-config`）
- **修订前后主设计文档校验**：
  - 修订前（第十八轮基线）：`1,081` 行，`138,322` 字节，`SHA-256 = ad1919e4637f7712992e359c658e2f82b43c4f2a0dab289995b0d65633166aea`
  - 修订后（第十九轮定稿）：`1,183` 行，`SHA-256 = 3776e5dcdd395812f9307a4777a5e789fb7dc0510aa70029cc0851e34ac81e5f`（467 行统一 Diff，UTF-8 无乱码、`草案 = 0`）
- **第一阶段（第十九轮定向修订）运行元数据**：
  - Session ID：`01a26f1c-ecf0-7d03-ba99-dcf724b63c6b`
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`workspace-write [workdir, /tmp, $TMPDIR]`（`approval: never`，`--strict-config`）
  - 同一会话内顺序回合记录（均 Exit Code `0`）：
    - Turn 1（`task-2559`，`4m08s`：根因复核、方案 A/B 对比、Saver/SSE/V7-05 核查）
    - Turn 2（`task-2569`，`5m23s`：§2.1–§2.3、§2.5、§2.7、§3、§4.2–§4.4、§5.3 与新增 12 类故障场景）
    - Turn 3（`task-2578`，`6m09s`：受控删除与重建、§6 Saver、§9–§15 同步）
    - Turn 4（`task-2593`，`4m06s`：`004` 外键逻辑关闭分支、世代复合外键、TX #2 Anchor 世代条件及第十九轮复审提示词生成）
- **第二阶段（第十九轮独立只读复审，全新隔离会话）运行元数据**：
  - Session ID：`01a26f32-cca9-7d20-8549-cadd1ca148fc`
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`（`approval: never`，`--strict-config`）
  - 同一只读会话内顺序回合记录（均 Exit Code `0`，全程零写入）：
    - Turn 1（`task-2605`，`3m33s`：核验 1183 行及 45 文件精确行数；实读设计 `476–500`、`701–775`、`004_refund_approvals.sql`、`events.py`）
    - Turn 2（`task-2613`，`4m54s`：主设计 `1–475`、`501–600`，23 段单段零截断）
    - Turn 3（`task-2621`，`4m41s`：主设计 `601–700`、`776–1183`，21 段单段零截断 → 主设计 `1–1183` 100%）
    - Turn 4（`task-2629`，`5m07s`：`agent_runtime.py` `1–1855` 100%）
    - Turn 5（`task-2637`，`4m46s`：`models.py`、`context.py`、`refund_checkpoint.py`、`graph/state.py`、`refund/builder.py` 100%）
    - Turn 6（`task-2645`，`4m56s`：`domain/refunds.py`、`workflows/approvals.py`、`tools/implementations/refunds.py`、`tools/policy.py`、`infrastructure/checkpoint.py`、`infrastructure/sessions.py` 100%）
    - Turn 7（`task-2653`，`4m59s`：`tools/executor.py` + 其余 10 份迁移 `001`–`011` 100%）
    - Turn 8（`task-2661`，`4m41s`：已安装 LangGraph Postgres Saver `aio.py` & `__init__.py` 100%）
    - Turn 9（`task-2669`，`4m23s`：SSE 剩余 5 文件 + V5 RAG 4 文件 100%）
    - Turn 10（`task-2677`，`5m22s`：V6 & V7-02 5 文件 100%）
    - Turn 11（`task-2685`，`5m19s`：`model_gateway.py`、`supervisor.py`、`v7-01-prompt-profile-and-kv-cache-design.md` 100%）
    - Turn 12（`task-2693`，`4m08s`：`docs/STATE.md` 100% → 45/45 指定文件 100% 覆盖）
    - Turn 13（`task-2701`，`3m47s`：Mermaid 嵌套与 SHA-256 向量复算及最终独立裁决）
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round19.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`（1,183 行）

---

**最终静态设计结论：FAIL。** 当前不建议批准 V7-03 正式设计冻结或进入编码。发现 **P1：0 项、P2：2 项、P3：1 项**；其中跨世代隔离和 SSE 对账标识需要补齐可执行设计。

本次 Mermaid 只检查控制块嵌套，不等同于 Mermaid 渲染测试；真实 PostgreSQL 迁移、并发与故障注入均未执行，状态为 **IMPLEMENTATION_NOT_VERIFIED**。

### 问题清单

**R19-P2-01｜保留旧审计记录及 008–010 表时，跨世代隔离缺少可执行的数据模型。**

- **证据：**[设计第 111–113 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:111)要求存在退款审计行时保留 Session、重建后旧审计按旧 generation 追溯，并要求活跃索引、读取、外键和冲突查询包含 generation。[004 迁移](/D:/py/agent-project/agent/migrations/004_refund_approvals.sql:3)的退款及审批记录没有 generation；[008](/D:/py/agent-project/agent/migrations/008_context_archive.sql:2)、[009](/D:/py/agent-project/agent/migrations/009_context_compaction.sql:2)、[010](/D:/py/agent-project/agent/migrations/010_context_revision.sql:1)的上下文表也以用户、会话及各自 ID 为键，没有 generation。规划 DDL 中 Intent、Anchor、Override 的 summary 外键仍指向 `(user_id, conversation_id, summary_id)`，例如[设计第 147 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:147)。
- **触发过程：**会话存在历史退款或上下文记录，生命周期逻辑关闭后以相同用户、会话及 thread 重建。旧记录仍存在，但现有表不能仅凭自身区分其所属世代；新记录、关联或查询也可能碰到旧世代的唯一键和外键。
- **影响：**“旧记录只读追溯、新世代不继承旧历史”目前是要求，尚无完整的回填、关联约束、查询和键冲突处理方案，不能据此关闭跨生命周期隔离问题。
- **最小修复：**明确选择并完整定义旧表的世代列与回填、复合键和外键迁移，或等价的隔离映射与数据库约束；列出退款审计、审批、Archive、Summary、Revision、Maintenance 及所有读写和唯一键的处理，并给出保留 Session 后重建的具体事务流程。

**R19-P2-02｜可对账失败 SSE 标识与现有公共事件白名单未闭合。**

- **证据：**[设计第 565 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:565)要求 `error` 和 `done(FAILED)` 各自携带 `context_commit_status="PENDING"`、`reconcilable=true`；[events.py 第 27–33 行](/D:/py/agent-project/agent/app/streaming/events.py:27)的 `error` 和 `done` 白名单均不包含这两个字段。[设计第 569 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:569)点名修改 `_attach`、`subscribe`、`_fail_uncertain`，但未明确修改该白名单及对应协议。
- **触发过程：**完成提交待对账时，Runtime 按设计把两个字段放入事件；事件经 `RuntimeEvent.public_event()` 后被过滤。
- **影响：**客户端可能将可逆的 `done(FAILED)` 当作普通不可逆失败，违反设计的 SSE 和轮询契约。
- **最小修复：**在设计中明确扩展 `error` 和 `done` 的公共字段白名单、序列化和客户端协议，并要求覆盖实际 Runtime → public event → formatter → SSE 路径及普通失败不携带标识的验证。

**R19-P3-01｜总架构图的 ContextVar 身份仍为二元组。**

- **证据：**[设计第 30 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:30)写 `(thread_id, fencing_token)`；[第 832–834 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:832)要求包含 `thread_generation` 的三元组。
- **触发过程与影响：**按总图实施或评审传播契约时可能遗漏 generation，无法区分重建前后相同 token。正文已有正确三元组要求，因此定为图文一致性问题。
- **最小修复：**将总图 ContextVar 及相关说明统一为 `(thread_id, thread_generation, fencing_token)`。

### 专项裁决

- **R18-P2-01：未关闭。** 方案 B、锁后 `clock_timestamp()`、十类写入口及完整锁序均有明确规划；004 外键下的逻辑关闭也已识别。但 R19-P2-01 的旧表身份与约束缺口使旧世代隔离尚未闭合。Saver 的 `aprune`／`prune` 确为可破坏历史的父类入口；设计第 830 行要求拒绝“其他破坏性写方法”并枚举公开方法，原则上覆盖它们，建议实施清单显式列名。`setup` 是 schema 初始化写入口，须受部署权限和运行边界控制；仅凭已读设计不能证明实际封堵，列为实施门禁，不另重复定级。
- **Adoption：静态状态机基本闭合。** TX #1 数据库回滚不产生协议 ABORT；提交后安全 ABORT 保留永久记录并清空 active 与未提交的成对槽位；TX #2 提交成对槽位。重复操作及竞争依锁与 CAS 收敛，重发须使用新 Run、新 commit ID 并重新准入。真实事务竞争未验证。
- **27 类场景：设计已列出，执行性未全部证实。** 原 15 类 Reconcile 与新增 12 类跨生命周期／ABORT 场景均有矩阵；受 R19-P2-01 影响，涉及保留旧数据重建和旧世代读取的场景尚不能判闭合。矩阵是预期，不是故障注入证据。
- **SSE 与兼容性：**当前订阅无客户端 ACK，队满关闭并清队列；入队不能证明送达。V5 的 Qwen 查询缓存、RRF 与局部 BGE，V6 的 `retrieval_observation` 权威及轻量引用，V7-02 的 Profile、`TrustedContext`、四重指纹和 `history_scope` 均已对照源码读取；设计声明保留这些契约，但 R19-P2-02 使 SSE 公共契约未闭合。V7-05 的 65%/30% 滞回、真实 PG Epoch 恢复与端到端量化仍保留。
- **只读计算：**§9、§10、§11 的 `alt`／`else`／`opt`／`end` 控制块栈均平衡；未运行 Mermaid 渲染器。§2.7 向量 SHA-256 复算为 `290bd220bd20d01798ba1b3a271c76c564cba2ed2980506b0e7dcbd8a2ffeca0`，与文档一致；本次仅对文档给出的规范 JSON 字节计算，未验证独立编码器或跨实现。

### 十二项全局架构回归

| 设计章节 | 关键源码 | 实际读取区间 | 不变量 | 验证证据 | 结果 | 未解决问题 |
|---|---|---|---|---|---|---|
| History：§1、§8 | `state.py`、`context/builder.py` | 设计 1–1183；源码各全文 | 公共历史按角色和完整任务投影 | 已读角色保留、任务分组及设计向量 | NOT_VERIFIED | 跨世代隔离见 R19-P2-01 |
| Frontier：§5、§8 | `agent_runtime.py`、Saver `aio.py` | 全文 | 恢复前证明目标输出和历史一致 | 六项证明及写入路径已读取 | NOT_VERIFIED | 规范编码实现与真实快照未验证 |
| Anchor：§2.3、§4.3 | 迁移 009–010 | 全文 | 唯一头、线性父链、原子推进 | DDL 和 TX #2 已读取 | NOT_VERIFIED | 旧世代 summary 引用见 R19-P2-01 |
| Intent 与 Adoption：§2.2、§3–4 | `supervisor.py`、`agent_runtime.py` | 全文 | 回滚、ABORT、FINALIZE 可区分且槽位配对 | 状态表及 CAS 已读取 | 静态通过 | 真实竞争待测 |
| 六项证明：§5.2–5.3 | Saver `aio.py` | 全文 | 仅完整写入可自动恢复 | 六项证明、窗口 A/B/C 已读取 | 静态通过 | 框架恢复与故障注入待测 |
| Fencing：§2.1、§4.3、§6 | Saver 两文件、`sessions.py` | 全文 | 旧世代及失效 token 不得写入 | 三元组、锁序和十类入口已读取 | FAIL | R19-P2-01；旁路与隐式锁待实测 |
| Override：§2.4、§7.3 | `state.py`、`agent_runtime.py` | 全文 | 单 Task 权威视图及 Root/Child 一致 | 七态矩阵已读取 | NOT_VERIFIED | 跨世代 summary 关联与迁移待闭合 |
| 迁移：§2、§7.2 | 001–011 | 每份全文 | 保留旧数据、约束和身份 | 已读 004 外键及 008–010 键 | FAIL | R19-P2-01 |
| Outcome 与身份：§2.5、§2.7 | `models.py`、`context.py`、`agent_runtime.py` | 全文 | Run 不覆写，Task 顺序及绑定可信 | 13 字段、复合绑定和状态表已读取 | NOT_VERIFIED | 约束触发器、并发与旧世代关联待验证 |
| SSE：§4.4 | streaming 四文件、Route、Service、Runtime | 每份全文 | 标识可达客户端；入队不等于送达 | 公共字段白名单与设计冲突 | FAIL | R19-P2-02 |
| 审批阻断及只读恢复：§4.3.1、§5.3 | `approvals.py`、退款 Domain、Policy、Executor、退款图 | 各全文 | 成功操作先对账，只读恢复不产生副作用 | 当前 Guard、审批及执行入口已读取 | NOT_VERIFIED | 规划中的模式强制和故障竞争未实施验证 |
| V5/V6/V7-02 与 V7-05：§13 | RAG、Knowledge、Profile、Gateway、V7-01、STATE | 指定文件各全文 | 原有契约及后续验收边界保留 | 源码与规划已对照 | 静态通过 | 实施后全量兼容回归待测 |

### IMPLEMENTATION_NOT_VERIFIED

实施阶段至少需要验证：真实 PostgreSQL 012 迁移与历史回填；复合外键、不可变及双向延迟触发器；保留退款审计的逻辑关闭与同 ID 重建；Saver 同连接同事务 fencing、同步及删除／prune 旁路；锁后时钟、隐式锁和全路径死锁；Adoption ABORT 与 TX #2 竞争；全部 **27 类**双实例故障场景；真实 SSE 字段与客户端轮询；V5/V6/V7-02 回归及 V7-05 原规划验收。

覆盖记录：主设计已按 48 段读取 **1–1183**；用户指定 **45/45 文件**均按此前各回合列出的实际区间完整读取。此次会话仅执行文件读取和上述只读 Python 计算，未执行文件、数据库或 Git 修改命令；未独立比较复审前后的文件或 Git 快照。
