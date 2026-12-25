# V7-03 第四轮架构设计收敛独立复审（Codex Read-Only）

请对已修订的 `docs/v7/v7-03-append-only-history-and-epoch-design.md`、第三轮原始审查报告 `docs/v7/v7-03-codex-design-review-result-round3.md`、当前仓库真实源码（基线 `c088f51`）以及 `.venv` 中实际安装的 `AsyncPostgresSaver` 实现，执行严格、独立的第四轮架构复审。

## 一、执行约束

1. 只读模式（read-only）：禁止修改、创建、删除任何项目文件，禁止执行 Git 写操作。
2. 所有发现必须提供具体 `file:line` 证据、严重等级与最小修复建议。
3. 发现任何 P1 或 P2 问题必须判定 `FAIL`，严禁降低严重等级来换取 `PASS`。

## 二、重点审查清单（11 项）

1. **Commit Intent 是否能够在正确时机生成**：将 `PREPARE` 置于全图仅有的 2 个改变公共历史节点（`supervisor_node` 采纳 plan 与 `run_finish` 终结任务）且在目标消息 ID/内容已知后、Checkpoint 落盘前，是否与真实 Graph 执行顺序及 `response_node` / `run_finish` / `supervisor_node` 源码一致？
2. **Anchor 更新是否真正原子**：将旧头置 `SUPERSEDED`、新 Anchor 插入、`Revision=APPLIED`、`Override=PUBLISHED`、`Intent=FINALIZED` 合并为单 PG 事务 TX #2，并配合 `uq_history_anchor_single_head` + `uq_history_anchor_linear_chain`，是否彻底关闭第三轮 P1-01？
3. **是否存在合法提交窗口被误判为漂移**：核查第 5 节 8 态恢复矩阵是否覆盖全部可达断点。
4. **是否存在 Anchor 多头**：数据库约束与单事务更新是否闭合？
5. **Fencing 是否真正保护 Checkpoint 写入**：核查受控子类 `FencedPostgresSaver(AsyncPostgresSaver)`（独立非 autocommit 连接池重写 `aput`/`aput_writes` 同连接 `FOR UPDATE`）+ `ContextVar` 传递 Token（免疫 `next_config` 剥离）在当前已安装 `langgraph-checkpoint-postgres` 版本上是否可行，是否覆盖 Root/Child/Pending Writes/`continue`/`resume`/Interrupt？
6. **旧实例是否可能在 Lease 过期后继续写入**：同库业务副作用同事务锁 Lease 及本地 Archive 文件/外部 LLM 的诚实边界声明是否充分？
7. **Root / Child Override 是否可以可靠恢复**：DB 作为内容唯一权威 + 6 态确定性恢复/冲突表是否闭合子图 `interrupt`、跨 Run `resume`/`continue` 及引用冲突拒绝？
8. **模型调用至少一次语义是否明确**：4 种计数分离、节点重放规则与 `before_attempt` 现状表述是否诚实准确？
9. **Frontier 是否具有确定性**：`history-frontier-v2` 公共文本范围、二维 `interactions` 分组规则、NFC 键碰撞拒绝与 9 组完整规范化 JSON/SHA-256 向量是否可独立复算？
10. **旧 Checkpoint 是否有安全恢复路径**：3 类互斥优先级兼容矩阵（特别是优先级 1 旧在线压缩遗留迁移为正式 Override）是否闭合？
11. **是否破坏 V7-02 和 V6 既有契约**：V7-02 四重指纹 + V7-03 独立 `history_frontier_hash` 观测术语、TrustedContext、V6 `retrieval_observation` 单一权威源是否保持无冲突？

## 三、输出格式

请用中文结构化输出：
1. **总体裁决**：PASS / FAIL / RISK
2. **11 项逐条审查结论**（含 `file:line` 证据）
3. **问题清单**（按 P1 / P2 / P3 分级，每项含源码证据、设计缺陷与最小修复建议；若无 P1/P2 请明确说明）
4. **剩余风险与是否达到 V7-03 开发门禁**
