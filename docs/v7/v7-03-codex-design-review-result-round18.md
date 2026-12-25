# V7-03 第十八轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`（两个完全隔离的外部 OS 进程会话；各自通过 `exec` / `exec resume` 在同一隔离会话内顺次推进，严格遵守 `model: gpt-6.1-terra`、`reasoning effort: high`、`approval: never`、`--strict-config`）
- **修订前后主设计文档校验**：
  - 修订前（第十七轮基线）：`968` 行，`123,026` 字节，`SHA-256 = 1630b033d0cdf0939ffe6e14246be2a7fc65d8b56c37d0807b5794b136951748`
  - 修订后（第十八轮定稿）：`1,081` 行，`SHA-256 = ad1919e4637f7712992e359c658e2f82b43c4f2a0dab289995b0d65633166aea`（189 行统一 Diff，UTF-8 `??? = 0`、`\ufffd = 0`、`草案 = 0`）
- **第一阶段（第十八轮定向修订）运行元数据**：
  - Session ID：`01a26ea5-9ab2-7b31-b0ee-aa68d0714225`
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`workspace-write [workdir, /tmp, $TMPDIR]`（`approval: never`，`--strict-config`）
  - 同一会话内顺序回合记录（均 Exit Code `0`）：
    - Turn 1（`task-2334`，`2m45s`）→ Turn 2（`task-2346`，`2m46s`）→ Turn 3（`task-2355`，`2m47s`）→ Turn 4（`task-2364`，`3m11s`）→ Turn 5（`task-2375`，`3m44s`）→ Turn 6（`task-2384`，`2m49s`）→ Turn 7（`task-2393`，`3m14s`）→ Turn 8（`task-2408`，`3m19s`）→ Turn 9（`task-2422`，`2m15s`）→ Turn 10（`task-2435`，`1m38s`）→ Turn 11（`task-2448`，`1m29s`）→ Turn 12（`task-2461`，`1m44s`）
- **第二阶段（第十八轮独立只读复审，全新隔离会话）运行元数据**：
  - Session ID：`01a26ec9-7721-7a50-9f19-96a891b120b6`
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`（`approval: never`，`--strict-config`）
  - 同一只读会话内顺序回合记录（均 Exit Code `0`，全程零写入）：
    - Turn 1（`task-2475`，`1m38s`：主设计 `1–50`、`1026–1081`）
    - Turn 2（`task-2483`，`4m18s`：主设计 `51–550`，20 段单段零截断）
    - Turn 3（`task-2491`，`4m21s`：主设计 `551–1025`，19 段单段零截断 → 主设计 100% 覆盖）
    - Turn 4（`task-2499`，`4m57s`：`agent_runtime.py` `1–1855` 100%）
    - Turn 5（`task-2507`，`4m25s`：`models.py`、`context.py`、`refund_checkpoint.py`、`graph/state.py`、`refund/builder.py` 100%）
    - Turn 6（`task-2515`，`4m36s`：`domain/refunds.py`、`workflows/approvals.py`、`tools/implementations/refunds.py`、`tools/policy.py`、`infrastructure/checkpoint.py` 100%）
    - Turn 7（`task-2523`，`4m37s`：`tools/executor.py` + `migrations/001–011` 100% → 23/23 文件 100% 覆盖）
    - Turn 8（`task-2531`，`3m01s`：Mermaid/SHA-256 复算与最终独立裁决）
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round18.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`（1,081 行）

---

**最终结论：FAIL；不批准设计冻结。** 本轮确认 1 项 P2 设计缺陷，P1：0，P2：1，P3：0。另有兼容性基线和实施期验证未完成，不能据此声称全部门禁通过。

本结论针对设计审查；未执行真实 PostgreSQL 迁移、并发故障注入或 Mermaid 渲染。

### 问题清单

**R18-P2-01：Lease 删除后 fencing token 可复用，缺少防止旧写者重新获得有效令牌的契约。**

- **证据**：[主设计第 73 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:73)要求删除会话时清理 Lease；[第 76 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:76)定义 token 从 0 开始；[第 403 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:403)要求每次获取递增；[第 742 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:742)及第 744 行仅以 `thread_id` 和 token 传递、校验写者身份。
- **触发条件**：旧实例持有某 thread 的 token 后停顿；对应 Lease 被删除；之后同一 thread 标识重新创建 Lease 并重新分配出相同 token。
- **影响**：旧实例恢复后，其 `(thread_id, token)` 可能与新 Lease 一致，不能仅凭现有检查区分旧世代与新世代，破坏跨 Lease 生命周期的 fencing 保证。
- **最小修复**：明确 Lease 删除后的 thread 标识永不复用并以权威机制强制，或在独立于可删除 Lease 行的持久权威中保留单调世代，并在所有写事务中校验该世代。补充删除、重建、旧实例苏醒的真实 PG 故障注入。

**前序疑点裁决：**

1. **未提交 Adoption 槽位**：TX #1 写入 `adoption_commit_id`，安全中止时未明确清理；而无 Adoption 的分类要求两个槽位为空。已读条款尚不足以证明该中止后的旧 Run 必然进入要求两个槽位为空的 `RUNNING/NONE` 分类，因此**不计为已证实缺陷**。建议在后续修订中明确 ABORT 后槽位语义，避免实现歧义。
2. **新 Reconcile Run 引用原 Adoption**：设计明确要求新 Run 引用经过验证的原 Intent，保留原 Run 历史；仅凭跨 Run 引用本身，**未证实构成矛盾**。关联检查仍须实施验证。

### R17-P2-01 专项裁决

**R17-P2-01：设计已补充主要契约，但不裁定关闭。** 独立绑定、模式和身份约束已有规划；R18-P2-01 影响其多实例接管前提，且真实数据库约束及全部副作用入口尚未实施验证。

| 专项 | 审查结论 |
| --- | --- |
| 模式与绑定 | §2.7 规划持久化 `execution_mode` 和独立绑定；现有运行上下文中的模式及 Guard 是进程内信息。设计契约已描述，实施未验证。 |
| 唯一约束与外键 | 规划包含 Run 序号、完成记录、source/operation 唯一性及两端复合外键；001、002、004、005 的类型和可延迟 thread 唯一约束与设计说明一致。 |
| 延迟与不可变触发器 | 设计规定双向延迟检查、禁止身份更新和删除；尚无实际 012 触发器，插入顺序、权限及并发行为 **NOT_VERIFIED**。 |
| 原 Run / Task / 新 Run | 设计保留原 Run 失败快照，通过持久序号与有效完成记录判定 Task；新 Run 复用原 Task 和 operation。跨 Run Adoption 关联须实施核验。 |
| 只读 Guard | §5.3 要求 Runtime、Guard、Policy/Executor、Domain 共同限制；现有代码尚无完整的按可信模式拒绝所有副作用机制，属于计划。 |
| 十阶段重入 | §5.3 列出创建前后、查询、两个提交窗口、SSE、临时错误及双实例；生命周期 fencing 缺口使双实例接管未闭合。 |
| 九表锁序 | 设计规定 Lease→阻断→Intent→Anchor→Outcome→绑定→订单→申请→审批；现有退款业务锁序为订单→申请→审批，审批绑定/决策单独先锁审批。接线后的全路径死锁验证尚未执行。 |
| 15 类故障 | §5.3 第 1–15 类均有预期动作；第 7 类双实例依赖未闭合的 fencing 生命周期，其余为设计推演而非实测。 |
| Mermaid 与摘要 | §9、§10、§11 的控制块栈检查均平衡；这不是渲染或语义验证。`reconcile-binding-v1` 向量复算为 `290bd220bd20d01798ba1b3a271c76c564cba2ed2980506b0e7dcbd8a2ffeca0`，与设计一致。 |

### 全局架构回归

下表“设计审查”表示已阅读相关规定，不表示规划功能已实现或实测通过。各列源码范围均为本轮累计实读范围。

| 核验项 | 设计章节 | 源码文件 | 实际审查范围 | 结果 | 未解决问题 |
| --- | --- | --- | --- | --- | --- |
| History | §1、§8 | `agent_runtime.py`、`graph/state.py` | 全文 | 设计审查 | 历史过滤与新序列化需实施验证 |
| Frontier | §5、§8 | `agent_runtime.py` | 全文 | 设计审查 | 规范编码及向量尚未实现验证 |
| Anchor | §2.3、§4.3 | `010_context_revision.sql` | 全文 | 设计审查 | 012 和原子推进尚未实测 |
| Intent 与 adoption | §2.2、§4、§5 | `agent_runtime.py` | 全文 | 设计审查 | 中止后的未提交槽位语义待明确 |
| 六项证明 | §5.2 | `checkpoint.py` | 全文 | 设计审查 | Pending Writes 恢复须真实 Saver 故障注入 |
| Fencing | §6 | `checkpoint.py` | 全文 | **FAIL** | R18-P2-01 |
| Override | §2.4、§7 | `agent_runtime.py`、`graph/state.py` | 全文 | 设计审查 | 七态及旧数据迁移未实测 |
| 迁移 | §2、§7、§12 | `001`–`011` | 各全文 | 设计审查 | 012 DDL、触发器与并发未实测 |
| Outcome 与身份 | §2.5、§2.7、§5.3 | `models.py`、`context.py`、`agent_runtime.py` | 各全文 | 设计审查 | 持久化、跨 Run 关联和顺序待验证 |
| SSE | §4.4、§9 | `agent_runtime.py` | 全文 | 部分核验 | `subscription.py` 未在指定文件内实读；入队行为及客户端契约未实测 |
| 审批阻断及只读恢复 | §2.6、§4.3.1、§5.3 | `refund_checkpoint.py`、退款 builder、Domain、Policy、Executor、审批服务 | 各全文 | 设计审查 | 阻断表、四层权限及并发故障未实测 |
| V5/V6/V7-02 兼容与 V7-05 边界 | §1、§8.4、§13 | `006`、`007`、部分指定 Runtime/Graph 文件 | 指定文件全文；对应额外基线源码未读 | **NOT_VERIFIED** | 未完整读取 V5/V6/V7-02 基线及 V7-05 原始规划，不能判兼容通过 |

### 覆盖与验证范围

主设计按此前逐段记录完整读取 **1–1081**：`1–25`、随后每段 25 行至 `1051–1075`，末段 `1076–1081`，共 44 段，覆盖率 **100%**。

指定源码与迁移 **23/23 文件、各 100%**：`agent_runtime.py` 1–1855、`models.py` 1–115、`context.py` 1–71、`refund_checkpoint.py` 1–185、`graph/state.py` 1–127、退款 `builder.py` 1–919、`domain/refunds.py` 1–437、退款工具 1–250、`policy.py` 1–200、`executor.py` 1–798、`approvals.py` 1–406、`checkpoint.py` 1–81；迁移 001–011 分别完整读取 1–7、1–5、1–12、1–59、1–6、1–34、1–12、1–19、1–38、1–15、1–14。源码按不超过 80 行的指定连续区间读取。

本次没有修改文件、数据库或 Git；没有运行真实 PG 迁移、并发测试或 Mermaid 渲染。
