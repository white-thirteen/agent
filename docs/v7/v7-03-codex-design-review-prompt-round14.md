# V7-03 第十四轮独立只读设计复审任务

使用全新、独立的 Codex Session，只读审查 `docs/v7/v7-03-append-only-history-and-epoch-design.md`，对照第十三轮报告 `docs/v7/v7-03-codex-design-review-result-round13.md` 和本轮修订要求，亲自核对 `app/runtime/models.py`、`app/runtime/agent_runtime.py`、`app/graph/nodes/run_finish.py`、`app/streaming/subscription.py`。不得修改文件、数据库或 Git 状态；区分源码事实、设计承诺与未执行的验证。

1. **R13-01**：审查 A/B/C 比较、选择理由及兼容代价；逐项验证冻结期间投影、解除后原 Run/Task 与提交槽位、SSE 生命周期及历史 `done(FAILED)`、解除后五类崩溃/重复请求、四维单调性。检查客户端能否从实际响应识别可对账状态，缓存、订阅关闭及查询权威是否无歧义；不得假设客户端 ACK。
2. **R13-02**：核对 §9 中 COMPLETED 与 REJECTED 均完成 TX #2，与 §2.5、§3、§4.3、§5.3、§10 一致；检查 §9/§10 Mermaid 嵌套，说明是否实际解析。
3. **第十三轮数据库不变量**：确认 Intent 仅 PREPARED / FINALIZED / ABORTED，冻结只发生在 PREPARED，PENDING 与活跃指针和唯一索引一致；锁序、fencing、CAS、六项证明、禁止绕过、历史和 adoption 不可回滚，人工解除及安全终止符合证据约束。
4. **十二项全局回归**：逐项核对 append-only / epoch；frontier / 摘要；Anchor 单头 / 父链；Intent / 两事务；adoption 屏障；Pending Writes；Lease / fencing / saver；Override / 迁移；HITL；Run outcome / 幂等；SSE；V6 / V7-02 / V7-05 边界。

输出 P1/P2/P3 分级的问题、触发条件、具体章节证据和影响；逐项给出 R13-01、R13-02 及十二项回归结论。明确最终冻结门禁 PASS / FAIL，区分设计文本审查与未运行的实现、真实数据库、并发及故障注入验证；有未关闭 P1 或 P2 时不得判定通过。记录工具、模型、隔离证据和审查限制，不以自述代替可见运行元数据。
