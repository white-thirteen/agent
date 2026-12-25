# V7-03 第八轮架构设计独立只读审查任务

你担任本项目的独立架构 QA（只读审查），请基于当前仓库实际源码与已安装的 `.venv` 依赖版本，对 V7-03 第八轮修订后的唯一权威设计文档进行严格复审。

## 一、审查范围与必读文件

### 设计与历史审查文档
1. `docs/v7/v7-03-append-only-history-and-epoch-design.md`（第八轮修订后的主设计文档）
2. `docs/v7/v7-03-codex-design-review-result-round7.md`（第七轮审查报告：1 P1 + 4 P2）
3. `docs/STATE.md`

### 实际源码（必须直接核对，不依赖文档转述）
1. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py`（核对 `aput`、`aput_writes`、`_cursor`）
2. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/base.py` 与 `langgraph/checkpoint/base/__init__.py`（核对 `WRITES_IDX_MAP`、`UPSERT_CHECKPOINT_WRITES_SQL`、`INSERT_CHECKPOINT_WRITES_SQL`、`checkpoint_writes` 主键与 `idx`）
3. `.venv/Lib/site-packages/langgraph/pregel/_loop.py`（核对 `put_writes`、`_first`、`NULL_TASK_ID`、`_reapplies_pending_writes`、`_reapply_writes_to_succeeded_nodes`、`after_tick`、`interrupt_after`）
4. `.venv/Lib/site-packages/langgraph/pregel/_algo.py`（核对 `apply_writes`、`prepare_next_tasks`、`RESUME` 处理）
5. `.venv/Lib/site-packages/langgraph/pregel/_io.py`（核对 `map_command` 产生 `NULL_TASK_ID` 写入）
6. `.venv/Lib/site-packages/langgraph/pregel/main.py`（核对 `_aget_state_from_checkpoint`、`NULL_TASK_ID` 消费、`not t.writes` 跳过逻辑）
7. `.venv/Lib/site-packages/langgraph/pregel/_task_status.py`（核对 `read_task_statuses`）
8. `app/runtime/models.py`（核对 `RunView` 全部 13 字段、`RunStatus`、`TaskStatus`）
9. `app/runtime/agent_runtime.py`（核对 `_execute`、`_finalize`、`_fail_uncertain`、`get_run`、`get_state`、`_records`）
10. `app/graph/builder.py`、`app/graph/router.py`、`app/graph/nodes/supervisor.py`、`app/graph/nodes/run_finish.py`、`app/graph/state.py`

## 二、只读与客观性约束

1. 严格只读模式，禁止修改、创建、删除任何文件，禁止执行任何 Git 写操作或数据库写操作。
2. 所有关键结论必须给出实际源码 `file:line`（含 `.venv` 或仓库源码）及具体执行路径，不能仅因为设计文档声明某项机制成立就判定 PASS。
3. 存在任何未解决 P1 或阻断实现正确性的 P2，必须明确判定 `FAIL`；不得为放行而降低安全标准。

## 三、本轮必须逐项核查的 10 项问题

1. **第七轮 5 项遗留问题（R7-01～R7-05）是否全部关闭**？
2. **R7-01 的 Pending Writes 完整性证明是否真正成立**：检查 `expected_output_channels`（含确定性图边通道 `branch:to:confirm_adoption` / `run_finish → END`）、`expected_output_digest`、`checkpoint_writes` 的 `idx = 0..N-1` 连续性校验、`FencedPostgresSaver.aput_writes` 单 PG 事务不变量以及 §5.2 六项 fail-closed 预检证明，是否存在绕过、通道命名偏差（对照已安装 LangGraph `StateGraph.add_edge` 编译出的真实通道名）或隐藏漏洞？
3. **`NULL_TASK_ID` 是否按照真实源码语义处理（R7-05）**：结合 `_io.py:56-79`、`_loop.py:476-490, 1094-1107`、`main.py:1422-1431`、`_algo.py:298-307`，验证白名单（零条写入，或仅 `run_finish` 恢复路径的 `RESUME` 通道）与 fail-closed 拒绝规则是否无漏检？
4. **`RunView` 是否可以从持久化数据完整重建（R7-02）**：逐字段核对 `models.py:50-65` 的全部 13 项字段与 `RunStatus`/`TaskStatus` 枚举映射（含 `PAUSED`、`COMMIT_PENDING`、`REJECTED`），是否存在缺失、类型不匹配或 API 破坏？
5. **TX #2 是否具备完整的原子推进与回滚语义（R7-03）**：核查 TX #1 / TX #2 中 `agent_run_outcomes` 的 `SELECT ... FOR UPDATE` 锁定、身份/task/commit/状态核验、`rowcount == 1` 强制回滚、`RUNNING` 创建失败、缺失、冲突、崩溃遗留 `RUNNING`、幂等重试与对账中再次崩溃的完整状态矩阵是否闭环？
6. **内存缓存 `_records` 是否可能遮蔽数据库权威状态（R7-04）**：核查 `get_run` 仅对本进程在途活跃 Run 读内存、其余一律直查 PG 的规则，以及首次 TX #2 失败发 SSE `FAILED` 后同进程/跨实例对账成功时的行为与 `DELIVERED_FAILED_BEFORE_RECONCILE` 记录是否自洽？
7. **所有崩溃窗口是否有明确恢复或拒绝策略**：核查十态恢复矩阵（§5.3）与时序图（§10）是否完整、自洽且无过强声明？
8. **是否产生新的 P1/P2 问题**？
9. **是否破坏 V7-02 和 V6 已冻结契约**（四重指纹、`TrustedContext`、`ModelGateway`、`retrieval_observation`、ToolMessage 轻量回执）？
10. **是否具备正式进入编码阶段的条件**？

## 四、输出格式要求

请严格按以下结构输出审查报告：

1. **总体结论**：`PASS` 或 `FAIL`（附 P1/P2/P3 计数）
2. **第七轮 5 项问题（R7-01～R7-05）关闭核验表**（含 `file:line` 源码与文档依据）
3. **10 项核查逐项详细评审**（逐条给出源码路径、证据与判定）
4. **新发现问题清单**（如有，按 P1/P2/P3 分级，含 `file:line`、根因与最小修复建议；如无则明确写“无”）
5. **最终进入编码实施门禁判定**（是否建议冻结 V7-03 设计并进入编码阶段）
