# V7-03 第二十一轮独立只读复审提示词

以全新独立会话、只读方式复审 `v7-03-append-only-history-and-epoch-design.md` 对第二十轮报告 `v7-03-codex-design-review-result-round20.md` 中 R20-P2-01、R20-P3-01、R20-P3-02 的定向修订。不得修改文件、运行迁移或声称实现已验证；不派生子 Agent。按需核对实际源码与直接关联设计，不要求重读 51 文件、重审 39 故障场景或 12 项全局回归。每次输出控制在中文文档不超过 30 行、代码不超过 80 行。

必查十项，逐项给出证据位置、结论及未验证边界：

1. §2.5 DDL、§3、§4.4、§5.3 状态 5b 及场景 8–10 的四态一致，旧枚举在非历史正文无残留。
2. 普通和可对账失败均在有效 Lease 下先持久确认 UNKNOWN 屏障；失败或未确认禁止发布。
3. 成功终态 done、失败终态 error 后 done；全序列尝试结束后才条件更新，事件间崩溃和回写失败保持 UNKNOWN。
4. 对照 `subscription.py` 的 `put_nowait`、`QueueFull`、`close` 清队列，检查全入队、无订阅、已关闭及 error 入队后 done 满队的聚合；不把部分成功误记 ENQUEUED。
5. 核对 §4.4 七项不变量、历史失败对账保留诊断及 finalize 幂等、13 字段 RunView 和权威 get_run。
6. 对照安装的 LangGraph `_loop.py`、`main.py`，核对窗口 A 第一次 ainvoke 停顿返回、同步 Checkpoint 与 TX #2 顺序，区分源码证据和待实施测试。
7. 核对仅 EPOCH_ADOPTION 需继续时才在 TX #2 后发起第二次独立调用；无 checkpoint_id 和该 interrupt_after，TASK_COMPLETION 不续跑，Run/Task 身份不变。
8. 核对有效 Lease/ContextVar 衔接，崩溃、过期或换实例重新取得递增 token；三个崩溃窗口分别收敛状态 6、4、5a，保持先退款对账再 HITL 分类，绝不重做 Adoption。
9. 对照安装的 `AsyncPostgresSaver` 源码，逐项核查 §5.2、§6.1 的 `_cursor`、`aput`、`aput_writes`、`adelete_thread`、`aprune` 符号及行号。
10. 复核 §5.1、§5.3、§10 图文一致，§9/§10/§11 Mermaid 嵌套平衡，§14/§15 历史废弃说明准确。

检查修改 Diff 边界：本轮仅允许主设计文档及本提示词；主设计若为未跟踪文件，`git diff` 无法展示其内容，须以修订前快照或审查提供的基线比较；无法获得基线时明确记为未验证，不能以空 diff 代替证据。围绕三个修订直接关联检查第二十轮已通过的设计未被破坏：TX #1/#2、Anchor/Adoption、业务对账、Lease fencing、身份和事件白名单。报告问题等级、逐项证据、只读检查结果与实施尚未验证事项；不得把静态设计检查写成真实 PostgreSQL、SSE 或故障注入实测。
