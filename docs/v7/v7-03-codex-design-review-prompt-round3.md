# V7-03 第三轮架构设计定稿独立复审（Codex Read-Only）

请对已重构为单一权威规范的 `docs/v7/v7-03-append-only-history-and-epoch-design.md` 以及当前仓库真实源码（基线 `c088f51`）进行严格、独立的第三轮架构复审。

## 一、执行约束

1. 只读模式（read-only）：禁止修改、创建、删除任何项目文件，禁止执行 Git 写操作。
2. 结合当前仓库真实源码（`app/context/models.py`、`app/context/manager.py`、`app/context/compaction.py`、`app/context/builder.py`、`app/context/profiles.py`、`app/infrastructure/checkpoint.py`、`app/runtime/agent_runtime.py`、`app/runtime/model_gateway.py`、`app/graph/nodes/supervisor.py`、`migrations/001_sessions.sql`、`migrations/009_context_compaction.sql`、`migrations/010_context_revision.sql`）逐项核验，提供具体 `file:line` 证据。
3. 发现任何 P1 或 P2 问题时必须判定 `FAIL`，严禁降低问题等级来换取 `PASS`。

## 二、重点审查清单（10 项）

1. **Commit Intent 是否真正闭环**：`context_commit_intent`（`PREPARE → CHECKPOINT_COMMITTED → ANCHOR_ADVANCED → FINALIZED / ABORTED`）与 9 态对账矩阵是否覆盖所有真实分步提交断点？
2. **是否误判合法提交窗口**：在 Checkpoint 已保存新状态、Revision 为 `PUBLISHED`/`APPLIED`、Anchor 仍为旧版本的正常崩溃窗口下，能否安全验证并正向补齐而不误报损坏？
3. **是否能够检测真实漂移**：无合法 Intent 时的不一致、既非 `base` 也非 `target` 的不一致、Anchor 前进后 Checkpoint 回退、父链断裂，是否均被可靠拒绝且绝不覆盖旧 Anchor？
4. **Fencing Token 是否覆盖实际写入边界**：`session_leases` + `FencedPostgresSaver` 单事务 `FOR UPDATE` 包装 `AsyncPostgresSaver` 的可行性与真实限制（如 LangGraph `AsyncPostgresSaver` 内部连接/事务机制）是否准确，是否覆盖 Checkpoint、业务上下文表与副作用边界？
5. **Override 是否能跨 Run 恢复**：绑定 `(thread_id, task_id, generation)` + 局部唯一索引 `uq_active_task_override` 是否解决 `DISCARDED` 重试冲突，且支持普通中断、子图中断、`continue`、HITL `resume` 跨 `run_id` 找回原 Override？
6. **是否存在模型调用重复和副作用重复问题**：模型调用已发生、节点写 Checkpoint 前崩溃时的重放、用量与副作用幂等边界是否清晰诚实？
7. **Anchor 是否能够防止版本分叉**：`uq_history_anchor_linear_chain` + `fencing_token` + 父哈希链是否闭合？
8. **Frontier 序列化是否确定**：`history-frontier-v2`（公共文本 `Human`/`AI` 范围、拒绝工具消息/非 `str`/NFC 键碰撞、8 组 SHA-256 测试向量）是否完全冻结且无歧义？
9. **旧 Checkpoint 是否兼容**：3 类旧 Checkpoint 兼容矩阵（无 Summary、已采纳 Summary、旧在线压缩遗留）是否准确，且诚实限定 `Anchor 1` 仅为建立时刻的可信起点？
10. **是否破坏 V7-02 及文档是否无内部规范冲突**：是否保持 V7-02 四重指纹、`TrustedContext`、`NodePromptProfile` 与 V6 契约不变，且全文第 1～15 节再无第一/二轮遗留规范冲突？

## 三、输出格式

请用中文结构化输出：
1. **总体裁决**：PASS / FAIL / RISK
2. **10 项逐条审查结论**（含 `file:line` 证据）
3. **问题清单**（按 P1 / P2 / P3 分级，每项给出最小修复建议；若无 P1/P2 请明确说明）
4. **尚存风险与是否达到 V7-03 开发门禁**
