# V7-03 第十三轮独立只读设计复审任务

在全新、隔离的 Codex Session 中只读审查 `docs/v7/v7-03-append-only-history-and-epoch-design.md` 全文及 `docs/v7/v7-03-codex-design-review-result-round12.md`。不修改设计、代码、数据库或 Git 状态；区分文本设计与已实现、已验证事实。

专项复审 R12-01：比较 A（REJECTED 阻断态）与 B（PREPARED 加冻结标记）是否选择最简且闭合的方案；检查状态转换表中正常等待、证明成功、证明失败（含已提交与未提交 adoption）、人工对账进入、成功、终止和重复请求的精确状态、可达性与幂等。逐项验证：①冻结后不能自动恢复或以新 Run/Commit 绕过；②保留已提交 Anchor 和 adoption 两字段；③活跃指针准确；④Intent、指针与 outcome 组合合法；⑤所有转换由 Lease 和 fencing 保护；⑥并发、重入和重启确定幂等；⑦人工对账验证历史链；⑧不篡改历史 Checkpoint 或 Anchor。

逐节交叉检查头部、§1.2、§2.2 DDL 与唯一索引、§2.5 RunView 与指针、§3、§4 TX #1 / TX #2 锁顺序、条件及回滚、§5.2 六项证明、§5.3 全部窗口和人工对账、§9/§10 Mermaid 分支及嵌套、§14 和 §15 历史记录。检查是否有旧枚举、旧轮次或相互矛盾的条款；尤其审查冻结解除后失败 Run 状态恢复及终止条件是否可实施。

回归检查十二项：① append-only / epoch；② Frontier / 摘要；③ Anchor 单头与父链；④ Intent 与事务；⑤ Adoption 屏障；⑥ Pending Writes；⑦ Lease / fencing / saver；⑧ Override / 迁移；⑨ HITL；⑩ Run outcome / 幂等；⑪ SSE；⑫ V6 / V7-02 及 V7-05 职责。逐项给出证据和结论。

输出 P1/P2/P3 发现，标注触发条件、具体章节证据、影响及最小修复；说明 R12-01 是否关闭、检查限制及 Mermaid 是否经过实际解析。明确给出最终冻结门禁 PASS 或 FAIL，不以设计文字替代实现或故障注入证据。
