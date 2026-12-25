# V7-03 第十五轮独立只读复审任务

在全新独立 Codex Session 中只读审查 `docs/v7/v7-03-append-only-history-and-epoch-design.md` 全文，以及 `docs/v7/v7-03-codex-design-review-result-final.md`。不修改文件、数据库或 Git，不实施设计。沙盒内无需自证自身外部启动横幅，严禁因看不到自身外部 CLI 横幅而误判 FAIL；仅依据设计本身与源码一致性判定 PASS/FAIL，不把计划当作已实现或动态验证。

亲自核对 `app/runtime/agent_runtime.py` 所有 submit、continue、resume、审批绑定/恢复及接管入口和占位，`app/runtime/models.py`、`app/graph/state.py`、`app/graph/nodes/supervisor.py`、`app/workflows/approvals.py`、`app/streaming/subscription.py` 与 `migrations/` 中 sessions、审批和退款表。说明当前源码与计划的区别、Task/thread/Run 身份关系及 Interrupt 和审批权威来源。

重点攻击所有新 Run 入口与冲突发现/写入的并发窗口，逐事务检查 Lease/token、锁顺序、旧 RUNNING 的接管门槛、阻断和 outcome 同事务 CAS、活跃 Intent、身份约束、终止墓碑与换 ID 绕过；评估权威人工核验、退款未知结果和 operation_id。逐项推演：明确冲突、UNKNOWN、对账中、核验成功、不可恢复、重复请求、进程重启、双实例并发；另检查解除后崩溃、PG 不可用与旧审批跨 Task 绑定。

逐项回归十二项：① Append-only/epoch ② Frontier/摘要 ③ Anchor 单头/父链 ④ Intent/两事务 ⑤ Adoption 屏障 ⑥ Pending Writes ⑦ Lease/fencing/saver ⑧ Override/迁移 ⑨ HITL ⑩ Run outcome/幂等 ⑪ SSE ⑫ V6/V7-02/V7-05 兼容。检查 §9/§10 Mermaid 嵌套、历史废弃说明与全文一致性。报告按 P1/P2/P3 列出证据位置、触发条件、影响和最小修复，逐项给出十二项结论与静态审查限制；明确冻结门禁 PASS/FAIL，不凭未运行的故障注入声称动态通过。
