# V7-03 第七轮架构设计独立只读审查任务

你担任本项目的独立架构 QA（只读审查），请基于当前仓库实际源码与已安装的 `.venv` 依赖版本，对 V7-03 第七轮修订后的设计主文档进行严格复审。

## 一、审查范围与必读文件

### 设计与历史审查文档
1. `docs/v7/v7-03-append-only-history-and-epoch-design.md`（第七轮修订后的主设计文档）
2. `docs/v7/v7-03-codex-design-review-result-round6.md`（第六轮审查报告：1 P1 + 2 P2）
3. `docs/STATE.md`

### 实际源码（必须直接核对，不依赖文档转述）
1. `.venv/Lib/site-packages/langgraph/pregel/_loop.py`（核对 `_addressed`、`is_time_traveling`、`is_replaying`、`_reapplies_pending_writes`、`_reapply_writes_to_succeeded_nodes`、`_put_checkpoint`、`interrupt_after`）
2. `.venv/Lib/site-packages/langgraph/pregel/main.py`（核对 `aget_state`、superstep 内 `not t.writes` 任务执行与 `after_tick()` 的顺序）
3. `.venv/Lib/site-packages/langgraph/pregel/_algo.py`（核对 `prepare_next_tasks`、`PregelTask`、`apply_writes`）
4. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py`（核对 `aput`、`aput_writes`、`aget_tuple`）
5. `app/runtime/agent_runtime.py`（核对 `get_run`、`get_state`、`submit`、`_records`、SSE 生命周期）
6. `app/runtime/models.py`（核对 `RunStatus`、`RunView`、`StateView` 等模型定义）
7. `app/graph/nodes/supervisor.py`、`app/graph/builder.py`、`app/context/manager.py`、`migrations/009_context_compaction.sql`、`migrations/010_context_revision.sql`

## 二、只读与客观性约束

1. 严格只读模式，禁止修改、创建、删除任何文件，禁止执行任何 Git 写操作或数据库写操作。
2. 所有结论必须给出 `file:line`（含 `.venv` 或仓库源码行号）与设计文档章节引用。
3. 严禁为了放行而降级或淡化 P1/P2 问题；如仍存在任何 P1 或 P2 问题，必须明确给出 `FAIL`。

## 三、本轮必须逐项核查的 9 项问题

1. **R6 P1-01 是否关闭**：恢复 `config` 是否已完全排除显式 `checkpoint_id`（以及 `checkpoint_ns`、`checkpoint_map`、`__pregel_replay_state` 等寻址/时间旅行键），严禁直接复用 `saved.config`？
2. **R6 P2-01 是否关闭**：Pending Writes 恢复前是否完整验证了当前 Superstep 的全部任务集合（`len(next_tasks) == 1`，唯一 Root pull 任务匹配 `intent.source_node`，且其 Pending Writes 集合完整满足预期），而不是只看单条待写记录？
3. **R6 P2-02 是否关闭**：Run 终态（含 `agent_run_outcomes` 持久化表、主键/归属校验、`get_run` 跨重启查库回退及与 `get_state` 的边界）是否具备可靠的跨 Runtime 重启持久化权威来源？
4. **恢复 Config 与 `_loop.py` 一致性**：结合 `.venv` 中 `_loop.py` 的真实代码，验证冻结的 `recovery_config = {"configurable": {"thread_id": str(thread_id)}}` 是否真正避免进入 `is_time_traveling` / `is_replaying=True` 路径，并确保 `_reapplies_pending_writes == True`？是否存在隐含前提或边界漏洞（例如并发窗口、多图/子图命名空间、`checkpoint_id` 校验与恢复调用之间的 TOCTOU 等）？
5. **Superstep 完整任务集合验证机制**：结合 `_algo.py` 与 `main.py`，验证 `len(next_tasks) == 1` + 唯一任务匹配 `intent.source_node` + 完整 `pending_writes` 校验是否真正防止同 Superstep 其他未完成任务在 `interrupt_after` 触发前被意外执行？是否存在漏检场景（如 push tasks、subgraph tasks、部分 writes 已落盘但非目标通道等）？
6. **Run 终态持久化权威性与原子性**：检查 `agent_run_outcomes` 的字段、状态流转、在 TX #2 中与 Anchor/Intent 的原子推进、以及写入失败/崩溃后的恢复对账逻辑是否闭环？与现有 `RunStatus` SSE 枚举及 V1/V2 外部契约是否兼容？
7. **Execution / Commit / Delivery 三态分离**：检查 `Run Execution State`、`Context Commit State`、`SSE Delivery State` 的边界定义与 5 类故障场景（A~E）是否逻辑自洽、无混淆、不宣称虚假的 Exactly-Once？
8. **是否引入新的 P1/P2 问题**：检查第七轮新增内容（`agent_run_outcomes` 表、Section 2.5/3/4.3/4.4/5.1/5.2/5.3/10/14/15）是否与文档其他章节或现有代码契约产生新冲突或新缺陷？
9. **全篇一致性核查**：核查状态机、Mermaid 时序图、10 态恢复状态矩阵、DDL、废弃条款归档（Section 15）与前文是否完全一致，无残留旧条款（如 `saved.config` 复用或旧恢复路径）。

## 四、输出格式要求

请严格按以下结构输出审查报告：

1. **总体结论**：`PASS` 或 `FAIL`（附 P1/P2/P3 计数）
2. **第六轮 3 项问题关闭核验表**（R6 P1-01、R6 P2-01、R6 P2-02，含 `file:line` 源码与文档依据）
3. **9 项核查逐项详细评审**（逐条给出证据与判定）
4. **新发现问题清单**（如有，按 P1/P2/P3 分级，含 `file:line`、根因与最小修复建议；如无则明确写“无”）
5. **最终进入开发门禁判定**（是否建议冻结 V7-03 设计并进入 V7-03 开发阶段）
