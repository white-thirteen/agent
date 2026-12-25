# V7-03 第十七轮独立只读设计复审

在全新独立 Codex Session 中只读核查，不修改文件、数据库或运行实现；不得嵌套启动子 Agent。沙盒内无需自证外部 CLI 启动横幅。以设计与真实源码一致性、故障恢复闭合性判定 PASS/FAIL，给出 P1/P2/P3 数量、每项证据及具体修复建议；不得因设计自称收敛而推定通过。

UTF-8 分段完整读取 `v7-03-append-only-history-and-epoch-design.md`（当前 968 行）；每次单独输出一段，逐段在报告列出实际已读行号并证明 1–968 无缺口、无截断。若行数变化先重新生成全覆盖清单；§2.5–§5 每段至多 30 行，其他至多 60 行，且每段小于 8 KB。

1–60、61–120、121–180、181–203、204–233、234–263、264–293、294–323、324–353、354–383、384–413、414–443、444–473、474–503、504–533、534–563、564–593、594–623、624–637、638–667、668–697、698–757、758–817、818–877、878–937、938–968。

读取第十六轮报告及真实 `app/graph/specialists/refund/builder.py`、`app/domain/refunds.py`、`app/runtime/agent_runtime.py`、`app/runtime/models.py`、`app/graph/state.py`、`app/workflows/approvals.py`、退款工具及 migrations 004/005；核查操作 ID、业务事务、审批恢复、Checkpoint 与 reconcile 的真实契约，区分现状和计划。

五大专项：

1. R16-P2-01 是否关闭：成功退款绝不能落入 ABSENT 普通失败，不重复审批或执行；本地原子事务与外部未知边界是否准确。
2. 两层优先决策及各层互斥穷尽、证据不足 UNKNOWN、审批入口和所有准入是否一致。
3. 旧 Run、原 Task、新 reconcile Run 的身份、幂等、恢复位置及 Outcome/Commit 槽位与 TX #1/#2 状态是否完整一致。
4. 十二类故障、人工对账和双实例竞争是否覆盖；锁序与现有业务事务是否死锁，fencing、CAS、行数、回滚与崩溃重入是否可实现。
5. §9/§10 Mermaid 嵌套是否平衡，并逐项复审以下 12 项全局架构回归：①历史只追加与 frontier；②Epoch/Anchor 链；③Intent 两阶段事务；④adoption 屏障；⑤Pending Writes 六项证明；⑥fencing 与租约；⑦Task override 和隔离；⑧历史迁移；⑨Run Outcome 与多 Commit；⑩SSE 发布可观测性；⑪审批绑定、冲突阻断及墓碑；⑫V5/V6/V7-02 兼容与 V7-05 边界。

输出各专项结论、源码和设计行号、实际读取区间、Mermaid 检查结果、P1/P2/P3 统计和最终 PASS/FAIL；任何证据缺失明确标注，不能以猜测补齐。
