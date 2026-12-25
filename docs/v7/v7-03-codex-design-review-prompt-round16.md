# V7-03 第十六轮独立只读设计复审

以全新独立只读 Codex Session 审查 `v7-03-append-only-history-and-epoch-design.md` 第十六轮修订，重点核验 R15-P2-01 是否关闭及是否引入新问题。只读审查，不修改文件、数据库或 Git，不以设计文本代替实际源码证据，不宣称动态验证。使用 UTF-8 分段读取，避免 PowerShell 输出截断；沙盒内无需自证自身外部启动横幅，严禁因看不到自身外部 CLI 横幅误判 FAIL。

必读第十五轮报告及目标设计全文；亲自核查 `app/runtime/agent_runtime.py` 的 submit、resume_approval、repair_approval_binding、_finalize_approval_pause、_inspect_refund_checkpoint，`app/runtime/models.py`、`app/graph/state.py`、`app/graph/nodes/supervisor.py`、退款 Specialist、`app/workflows/approvals.py`、`app/domain/`，以及 `.venv/Lib/site-packages/langgraph/pregel/main.py`、`_loop.py`、`_algo.py` 和 interrupt / Command 实际实现。区分 `checkpoint.next`、tasks 中的 Interrupt、普通暂停、已消费中断和不完整快照，核对真实恢复语义。

逐项审查无 Adoption 的 RUNNING/NONE 与有 Adoption 的 RUNNING/COMMITTED：Lease 与全局锁序、四分类的证据与收敛、可空配对约束和关联、阻断优先准入、CAS 原子性、UNKNOWN 保持原态、人工对账及墓碑、operation_id 已成功/未知结果与防重复副作用。验证 §5.3 十类并发崩溃场景逐项闭合，包括成功退款但 Outcome 尚未落盘。查找全篇相互矛盾、历史条款误生效及 §9/§10 Mermaid 嵌套错误。

独立复核十二项全局回归：① Append-only / epoch；② Frontier / 摘要；③ Anchor 单头 / 父链；④ Intent / 两事务；⑤ Adoption 屏障；⑥ Pending Writes；⑦ Lease / fencing / saver；⑧ Override / 迁移；⑨ HITL；⑩ Run outcome / 幂等；⑪ SSE；⑫ V6 / V7-02 / V7-05 边界。逐项给证据和限制。

输出冻结门禁 PASS/FAIL、P1/P2/P3 问题及文件行号、触发条件、影响和最小修正；列出实际核查范围及未核实部分。若读取截断或证据不足，明确说明，不能把未检查当作通过。
