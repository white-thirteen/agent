# V7-03 第十七轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`（两次完全独立的外部 OS 进程调用）
- **第一阶段（第十七轮有效修订，`task-2291`）运行元数据**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`workspace-write [workdir, /tmp, $TMPDIR]`（`approval: never`，`--strict-config`）
  - Session ID：`01a26e8d-53ea-7993-ad7d-504e29e8b59a` | Duration：`5m44s` | Exit Code：`0`
  - 备注（全过程审计记录）：此前的三次预备尝试因单次输出超过 Codex CLI ~10KB 截断阈值或轮次预算而未落盘主设计文档修订——尝试 1 `01a26e81-56a7-7b53-98a6-5225958c0f27`（3m02s，Exit 0，零改动）、尝试 2 `01a26e85-0ec7-7c31-bcda-2a46983c601e`（2m40s，Exit 0，零改动）、尝试 3 `01a26e89-675e-71c3-bea1-1974171d26c1`（3m07s，Exit 0，仅生成 9 行初版提示词后被尝试 4 覆写充实）。
- **第二阶段（第十七轮独立复审，`task-2307`）运行元数据**：
  - Model：`gpt-6.1-terra` | Reasoning：`high` | Sandbox：`read-only`（`approval: never`，`--strict-config`）
  - Session ID：`01a26e93-53de-7d60-a146-11d215ff9ebc` | Duration：`5m21s` | Exit Code：`0`
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round17.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`（968 行）

---

**结论：FAIL，尚不能批准设计冻结。** 已确认 1 项 P2：成功退款后的新 reconcile Run 缺少足以支持崩溃重入的持久身份和执行模式契约。本次源码核查也未覆盖用户指定文件的全部相关路径，因此其余专项不能判定通过。

已确认问题统计：**P1：0，P2：1，P3：0**。这是已检查范围内的数量，不代表全文不存在其他问题。

**R17-P2-01：reconcile Run 的身份和只读模式没有持久化契约。** [设计第 569–571 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:569)要求旧 Run 终结后创建新的只读 reconcile Run，并在崩溃后找到已有 Run、避免重复创建；但 [Outcome 表定义](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:212)没有记录该 Run 的 `execution_mode`、原 Run 或原 operation 的关联，也没有定义其他持久权威如何保存和查询这些关系。现有源码中的 reconcile 模式和退款恢复信息来自运行时上下文；[退款 guard](/D:/py/agent-project/agent/app/graph/specialists/refund/builder.py:152)依赖这些信息校验原 Task、审批、调用和 operation，[审批恢复入口](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:492)则在创建新 Run 时构造该上下文。进程崩溃后，仅凭设计列出的 Outcome 字段，不能证明接管者如何区分已有 reconcile Run 与同 Task 的其他 Run，或重建只读 guard 所需的可信关联。

建议补充持久化的原 Run、operation、执行模式及必要恢复关联，或指定已有权威记录中可唯一推导这些信息的字段和查询规则；同时定义创建时的唯一约束或锁内判定、旧 Run CAS 后及新 Run 创建后的各崩溃窗口，以及恢复位置和关联无法证明时的阻断行为。验收应覆盖两实例竞争和重复接管。

五项专项的核查结论如下：

1. **R16-P2-01：原分类冲突已在文字上修正，但整体未关闭。** [第 558–575 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:558)将成功操作置于 Interrupt 分类之前，成功短路进入对账。源码中 operation ID 由 Task、call、工具名和版本生成，[退款执行事务](/D:/py/agent-project/agent/app/domain/refunds.py:311)在同一事务更新订单和申请，支持设计区分本地原子性与未来外部支付未知结果。但上述 P2 仍影响成功对账的崩溃闭合。
2. **两层决策与准入：部分核查，未判通过。** 设计规定未知证据不进入普通失败，也要求各入口先检查阻断、Intent 和旧 Run；尚未逐条核对所有入口及其竞争路径。
3. **身份、Outcome 和 Commit：FAIL。** 旧 Run 不可逆、新 Run 复用原 Task 及 TX #1/#2 槽位在设计中有规定，但 R17-P2-01 使新 Run 的持久恢复关联不完整。
4. **故障和并发：未完成验证。** [十二类退款故障矩阵](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:610)均有文字处理；锁序要求业务行在核心锁之后取得，而现有退款事务按订单、申请、审批加锁。设计要求统一锁序，但本次未逐条核对所有相关写路径，不能确认无死锁或崩溃重入已闭合。
5. **全局架构回归：未判通过。** 已阅读设计中历史与 frontier、Anchor、Intent、adoption 屏障、六项证明、fencing、Override、迁移、Outcome、SSE、审批阻断以及版本边界的相关段落；尚未完成这些项目与全部基线源码的逐项交叉核验。

§9 和 §10 的 Mermaid 控制结构分别检查了 `alt`、`opt` 等嵌套：**最终深度均为 0，中途未出现负深度**。这证明所检查的控制块平衡；未运行 Mermaid 渲染或完整语法校验。

设计文件按 UTF-8 检出为 **968 行**。实际读取覆盖区间为：

`1–60、61–120、121–180、181–203、204–233、234–263、264–293、294–323、324–353、354–383、384–413、414–443、444–473、474–503、504–533、534–563、564–593、594–623、624–637、638–667、668–697、698–757、758–817、818–877、878–937、938–968`。

首次批量输出发生截断，受影响的中间区间已补读；但**没有严格做到每次单独输出一个指定区间**：部分区间在同一次工具输出中分段展示，`414–443` 曾拆为子区间补读。因此不能将本次读取称为满足用户要求的逐段独立输出证明。第十六轮报告和退款核心源码片段已读取；指定的 runtime、models、state、审批及退款工具等文件仅做了部分检索或片段核查，不能充当完整源码复审。

全程未修改文件或数据库，也未运行实现、测试或故障注入。
