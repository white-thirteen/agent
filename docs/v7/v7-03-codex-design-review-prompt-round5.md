# V7-03 第五轮架构设计最终定稿独立复审（Codex Read-Only）

请对已完成第五轮收敛修订的 `docs/v7/v7-03-append-only-history-and-epoch-design.md`、第四轮原始审查报告 `docs/v7/v7-03-codex-design-review-result-round4.md`、当前仓库真实源码（基线 `c088f51`）以及 `.venv` 中实际安装的 `AsyncPostgresSaver` 实现，执行严格、独立的第五轮架构复审。

## 一、执行约束

1. 只读模式（read-only）：禁止修改、创建、删除任何项目文件，禁止执行 Git 写操作。
2. 所有发现必须提供具体 `file:line` 证据、严重等级与最小修复建议。
3. 发现任何 P1 或 P2 问题必须判定 `FAIL`，严禁降低问题等级来换取 `PASS`。

## 二、重点审查清单（6 项）

1. **两项 P1 是否真正关闭**：
   - **R4 P1-01（Pending Writes 恢复协议）**：核查第 2.2 节（`source_node`/`base_checkpoint_id`）与第 5 节 10 态恢复矩阵（特别是状态 2/3/4/6/7），确认不会仅凭完整 Checkpoint 仍为 `base` 就将 Intent 置 `ABORTED`，不会出现 Canonical Context 推进而缺少合法 Commit Intent 的状态。
   - **R4 P1-02（Supervisor Adoption 屏障）**：核查第 4.2 节图内确定性异步屏障节点 `confirm_adoption`（`START → supervisor → confirm_adoption → route_after_supervisor`），确认与现有 `app/graph/builder.py` / `router.py` / `supervisor.py` / `durability="sync"` 实际机制吻合，且彻底消除与 `run_finish` 的单活跃 Intent 冲突。
2. **四项 P2 是否全部关闭**：
   - **R4 P2-01（最终 SSE 交付顺序）**：核查第 4.4 节，确认将 `_confirm_context`（TX #2）前移至 `_finalize(record)` 之前，失败转 `_fail_uncertain` 不提前宣告成功，不破坏流关闭与 Lease 释放语义。
   - **R4 P2-02（`FencedPostgresSaver` 完整兼容性）**：核查第 6 节，确认逐项保留 `.venv` 已安装 `AsyncPostgresSaver` 的 `aput`（`_DeltaSnapshot`/blob/`UPSERT`）与 `aput_writes`（按 `WRITES_IDX_MAP` 选择 `UPSERT`/`INSERT`）全部父类行为，并在同连接单事务中加 Lease 行锁与 Token 校验。
   - **R4 P2-03（旧 Checkpoint 迁移与 7 态 Override 恢复）**：核查第 2.4、7.2、7.3 节，确认单 PG 事务同时建 `Anchor 1` 与 `context_run_override(CHECKPOINT_BOUND, legacy_migrated=true)`，且 7 态矩阵第 5 态完整闭合无 `active_override_id` 的旧快照恢复。
   - **R4 P2-04（Frontier 测试向量）**：核查第 8.2、8.3 节，确认表 A（9 组合法正向向量，含合法多消息组 `V3a_role_human`/`V3b_role_ai`）与表 B（8 组显式拒绝向量）无规则冲突且可独立复算。
3. **P3-01（`response_node` 职责）是否修正**：核查第 4.1 节与 `state.py:95`、`response.py:8-26`、`router.py:27-28` 是否完全一致。
4. **是否引入新的 P1/P2 问题**。
5. **所有状态机、时序图与恢复矩阵是否一致无内部协议冲突**。
6. **设计是否与当前 LangGraph / PostgreSQL 实际行为一致，是否达到 V7-03 正式开发门禁**。

## 三、输出格式

请用中文结构化输出：
1. **总体裁决**：PASS / FAIL / RISK
2. **6 项逐条审查结论**（含 `file:line` 证据）
3. **问题清单**（按 P1 / P2 / P3 分级；若无 P1/P2 请明确说明“无新增或未关闭 P1/P2 问题”）
4. **尚存实现期验证事项与是否达到 V7-03 开发门禁**
