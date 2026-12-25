# V7-02 及以前的交接状态归档

> **HISTORICAL**。以下为接管前记录，各节日期、授权、待办与证据口径保留当时语境。现行状态见 [STATE](../STATE.md)。

## V7-02 最终验收归档与开发冻结（2026-12-12，PASS / FROZEN）

V7-02 第二轮架构修复（Trusted Context & Input Fingerprint）已完成最终验收归档，状态正式确认为 **PASS**，代码进入 **FROZEN（开发冻结）** 状态。当前位于 `v2` 分支（基准 HEAD `81b7c66`），本轮未执行任何 Git 提交/推送/清理操作，未修改正式数据库或历史实验数据，未提前实施 V7-03～V7-05：

1. **第二轮核心架构成果（16 个变更文件：9 生产 + 6 测试 + 1 设计文档）**：
   - **设计文档同步**：[docs/v7/v7-01-prompt-profile-and-kv-cache-design.md](../v7/v7-01-prompt-profile-and-kv-cache-design.md) 追加 R-07～R-10 架构决议。
   - **`TrustedContext` 进程内边界**（[app/context/profiles.py](../../app/context/profiles.py)、[app/graph/specialists/preferences.py](../../app/graph/specialists/preferences.py)）：深度不可变（`frozen=True, slots=True` + 递归 `MappingProxyType`/`tuple` 冻结）、严格白名单规范化（偏好仅允许 `answer_language`/`answer_style` 合法枚举；`pending_task` 仅允许 7 个后端已验权关联/控制字段，严禁 `task_goal`/`entities`/`clarification_question` 等模型派生字段进入；`target` 仅允许 `kind`/`order_id`/`limit`/`offset`），仅由已验权后端构造、不持久化、禁止用户输入回填。明确声明其为程序结构边界，**非模型侧密码学防注入认证**，独立后端权限/归属/审批与 `ToolPolicy` 校验保持权威。
   - **全节点动态上下文移出 `SystemMessage`**：Knowledge（[context_builder.py](../../app/graph/specialists/knowledge/context_builder.py)、[builder.py](../../app/graph/specialists/knowledge/builder.py)）、Supervisor（[supervisor.py](../../app/graph/nodes/supervisor.py)，模型派生 `PendingTask` 字段分离至独立低信任 `model_derived_pending_draft` 消息）、Order（[order/builder.py](../../app/graph/specialists/order/builder.py)）与 Refund（[refund/builder.py](../../app/graph/specialists/refund/builder.py)）全部清除 `SystemMessage` 中的动态业务数据；可信动态数据由 `ModelGateway` 序列化为独立 `backend_trusted_context` 消息。
   - **历史消息角色降权**（[app/context/builder.py](../../app/context/builder.py)）：移除将历史包裹进 `SystemMessage` 的 `_background`；`_flatten_history` 保留 `HumanMessage`、`AIMessage`、`ToolMessage`（含 `tool_call_id` 配对）原始角色，不折叠为单个 `HumanMessage`，严格拒绝 `SystemMessage` 进入历史。
   - **四重应用层指纹与发送边界**（[app/context/profiles.py](../../app/context/profiles.py)、[app/runtime/model_gateway.py](../../app/runtime/model_gateway.py)）：严格区分 `static_prefix_hash`（`static-prefix-v2`）、`static_binding_hash`（`static-binding-v2`，含实际 `model_name`、有序 `tools`/`schema`/`structured` 与调用选项）、`user_context_hash`（`user-context-v1`，无偏好时仍按 `user_id` 隔离，无身份返回 `None`）、`input_hash`（`model-input-v2`，覆盖预算/无预算/预校验/纠错追加 `SystemMessage`/Structured 全部路径）；预算或调用限额提前拒绝时不触发 `on_context_view`（回调位于即将调用 provider 之前）。**应用层指纹仅度量输入稳定与完整性，不代表供应商端 KV Cache 命中**（`wire_prefix_hash` 留待 V7-04）。
   - **`history_scope` 消费与 `cache_policy` 预留**（[app/runtime/model_gateway.py](../../app/runtime/model_gateway.py)）：`ModelGateway` 在预算/非预算分支前统一消费 `history_scope`（`none` 严格不注入历史且绝不触发 `on_compact`；`session_public_append_only` 沿用现有历史源与预算机制；无 Profile 保持兼容）；`cache_policy` 明确标注为 V7-04 预留，不向供应商发送 `cache_control`/`prompt_cache_key`。
2. **多维度验收证据（严格分列口径）**：
   - **自动化单元与集成回归（含真实 PostgreSQL `AsyncPostgresSaver`）**：`tests/test_v7_prompt_profiles.py`、`test_context_builder.py`、`test_model_gateway.py`、`test_knowledge_graph.py`、`test_v6_context_governance.py`、`test_order_graph.py`、`test_refund_full_controlled.py`、`test_refund_preparation.py`、`test_tool_progressive_disclosure.py`、`test_v6_checkpoint_postgres.py`、`test_hybrid_task131.py`、`test_task132_local_rerank.py`、`test_runtime.py` —— **`111 passed, 1 skipped`（opt-in 真实模型用例）, `0 failed`**。
   - **代码规范（Ruff）**：15 个修改/新增 Python 文件（9 生产 + 6 测试）—— **`All checks passed!`（0 errors）**。
   - **真实模型偏好与伪造边界探测（独立实测，真实 `deepseek-flash`）**：3 组受控探针（中文问题 + 英文偏好、显式中文覆盖、问题内伪造 `backend_trusted_context` 英文偏好 JSON）均按预期输出并带有效引用 `["e1"]`，`static_prefix_hash`/`static_binding_hash` 跨场景恒定，`user_context_hash` 随用户切换变化，`input_hash` 随实际输入变化（仅作受控行为验证，不作为防注入密码学证明）。
   - **Codex 独立只读复审**（`codex-cli 0.175.0`，`gpt-6.1-terra` / `high` / `-s read-only`）：第一轮检出 P1-01（`PendingTask` 模型派生字段进入 `TrustedContext`）与 P2-01（绑定缺实际 `model_name`），修复后第二轮静态复审 **PASS**（P1-01 / P2-01 均已关闭，无新增 P1/P2 阻断问题；只读沙盒内未运行 pytest，动态测试由主 Agent 在工作区完成）。
3. **冻结边界与尚未解决的技术债务**：
   - **冻结边界**：V7-02 代码冻结不再追加功能；不破坏 V6 `retrieval_observation` 权威数据源/引用恢复/轻量回执契约，不修改 V5 RAG 检索算法。
   - **待后续阶段处理的技术债务**：
     - **V7-03**：完整 Append-only 公共历史投影、`HumanMessage` Epoch Summary 与 `history_frontier_hash`。
     - **V7-04**：`ProviderCacheAdapter`、供应商 `wire_prefix_hash`、缓存参数适配与真实 `prompt_cache_hit_tokens` 双口径观测。
     - **V7-05**：滞回主动压缩（65%/30%）、`Context Epoch` 真实 PG 恢复与端到端量化验收。
     - **其他遗留**：P3 测试细项（针对 `PendingTask.clarification_question` 的单独拒绝断言，当前白名单已排除）；自定义模型封装未暴露 `model_name`/`model` 属性时解析为 `None`；跨轮指代 Query Rewrite（独立规划）；全仓 515 项历史 Ruff 债务。

## V7-01 设计定稿与 V7-02 NodePromptProfile 实施（2026-12-12，第一轮历史记录）

已完成 V7-01 最终设计修订（[docs/v7/v7-01-prompt-profile-and-kv-cache-design.md](../v7/v7-01-prompt-profile-and-kv-cache-design.md)）与 V7-02 `NodePromptProfile` 体系落地（未提前实施 V7-03~V7-05，未改动 V5 RAG / V6 State 契约 / Checkpoint 协议，未提交或推送 Git）：

1. **V7-01 最终设计修订**：补充 User Preferences 独立用户级稳定层（8 层逻辑顺序与独立 `user_context_hash`）及节点内缓存复用优先原则（明确 Profile 解析、Prompt 模板、上下文组装与供应商 KV Cache 四层边界）。
2. **V7-02 已实现能力**：
   - [app/context/profiles.py](../../app/context/profiles.py)（新建）：不可变 `NodePromptProfile`、`PromptProfileRegistry`、`default_prompt_profile_registry()` 与 `PrefixFingerprint`（`node_profile_version`、`static_prefix_hash`、`user_context_hash`）。
   - [app/graph/specialists/preferences.py](../../app/graph/specialists/preferences.py)：拆分静态偏好优先级规则 `STATIC_PREFERENCE_RULES` 与用户级动态偏好提取 `extract_user_preferences_context`（保留 `preference_instructions` 兼容 Order/Refund）。
   - [app/graph/specialists/knowledge/context_builder.py](../../app/graph/specialists/knowledge/context_builder.py) 与 [builder.py](../../app/graph/specialists/knowledge/builder.py)：`knowledge.select_tool` / `knowledge.assess_evidence` / `knowledge.draft_answer` 接入 `NodePromptProfile`，将动态用户偏好移出 `SystemMessage[0]` 至 `HumanMessage.trusted_preferences`。
   - [app/graph/nodes/supervisor.py](../../app/graph/nodes/supervisor.py)：接入 `supervisor.route` Profile，将 `Trusted pending task` 移出 `SystemMessage` 以稳定全局静态前缀。
   - [app/runtime/model_gateway.py](../../app/runtime/model_gateway.py)：`ModelCallContext` 新增可选 `node_id` / `prompt_profile` / `user_context`；`ModelGateway` 新增 `resolve_prompt_profile`，在 `_build_input` 中向 `on_context_view` 注入应用层 `PrefixFingerprint`（不读取领域 State，不改动 `invoke` / `invoke_structured` 签名）。
3. **仅接口预留与后续阶段边界**：
   - 本阶段仅实现应用层 Profile 解析与 `PrefixFingerprint` 一致性验证，不宣称已实现供应商 KV Cache 命中提升。
   - Append-only 历史与 `HumanMessage` Epoch Summary 归属 **V7-03**；`ProviderCacheAdapter` 与真实缓存观测归属 **V7-04**；滞回主动压缩与 `Context Epoch` 归属 **V7-05**。

## V6：Context & State Governance（2026-12-11，已通过 Codex 独立复审 PASS 与全量回归）

针对 Knowledge Agent 完成 State / Message 隔离、ToolResult 分流、节点专用 `KnowledgeContextBuilder` 及 Codex 独立 QA 发现的全部 P2 阻断缺陷修复（未改动 V5 RAG 检索算法或 V7 KV Cache，未修改正式库 `agent_demo`，未提交或推送 Git）：

1. **核心修改与文件**：
   - [app/tools/messages.py](../../app/tools/messages.py)：`to_tool_message` 新增可选 `data_override`，仅对 `search_knowledge` 成功结果写入轻量回执，小工具保持原完整返回。
   - [app/graph/specialists/knowledge/context_builder.py](../../app/graph/specialists/knowledge/context_builder.py)（新建）：`compact_rag_tool_receipt`、`slim_rag_call_record`、`serialize_call_record`、`restore_call_result` 与无状态 `KnowledgeContextBuilder`（`build_select_tool_messages`、`build_assess_evidence_messages`、`build_draft_answer_messages`、`build_response_payload`）。
   - [app/graph/specialists/knowledge/builder.py](../../app/graph/specialists/knowledge/builder.py)：`KnowledgeState` 新增 `retrieval_observation_ref`；`execute_call` 强制单 Knowledge Task 最多一次成功 RAG 检索不变量，并通过 `restore_call_result` 校验 `call_id` + `execution_id` 绑定；`build_knowledge_graph` 支持可选 `checkpointer` 注入；三个模型节点统一经 `KnowledgeContextBuilder` 构建最小必要消息（`select_retrieval_tool` 不再展开 `*state["messages"]`）。
   - [tests/test_knowledge_graph.py](../../tests/test_knowledge_graph.py)、[tests/test_v6_context_governance.py](../../tests/test_v6_context_governance.py)（新建）、[tests/test_v6_checkpoint_postgres.py](../../tests/test_v6_checkpoint_postgres.py)（新建）。
2. **State / Message 与模型输入最终契约**：
   - `retrieval_observation` 为完整 RAG 结果唯一权威来源；`retrieval_observation_ref` 记录来源 `{call_id, execution_id}`；`call_records` 对成功 `search_knowledge` 仅留元数据 + `result_ref: {state_field, call_id, execution_id}`（`result.data={}`），`ToolMessage` 仅留简短回执并保持 `AIMessage.tool_calls` ↔ `ToolMessage.tool_call_id` 完整配对。
   - `select_retrieval_tool` / `assess_evidence` / `generate_answer` 仅构造节点专用 `[SystemMessage, HumanMessage]` 传入通用 `ModelGateway`；跨轮公共历史由 `ModelGateway._build_input` 通过 `context.history` 注入，最终送入模型的消息不含 `ToolMessage` 与重复 Evidence。
3. **Checkpoint 恢复与多轮 Task 隔离规则**：
   - **安全恢复（不重查 RAG）**：`retrieve_knowledge` 已将 `call_records` + `retrieval_observation` + `retrieval_observation_ref` 持久化至 `AsyncPostgresSaver` 后中断/重启，或旧版 Checkpoint 含完整 `call_records.result.data` 且无 `result_ref`。
   - **必须重执行**：工具执行前失败，或工具内存执行成功但节点/Checkpoint 提交前崩溃（`call_records` 未落库）。
   - **不一致拒绝恢复**：`result_ref` 与 `retrieval_observation_ref` 不匹配、混合记录（同时含 `result_ref` 与非空 `data` 或显式 `result_ref=None`）、缺失 `observation`、缺失 `result_ref` 且 `data` 为空、非字符串/空 `call_id`/`execution_id`，或同 Task 存在两条不同 `call_id` 的成功 RAG 记录，均抛出 `GraphProtocolError`。
   - **独立 QA 复审**：Codex 只读独立 QA（`codex-cli 0.175.0`，`gpt-6.1-terra` / `high` / `-s read-only`）最终复审 **PASS**（全部 P2 阻断项关闭）；对应适配 [tests/test_hybrid_task131.py](../../tests/test_hybrid_task131.py) 与 [tests/test_task132_local_rerank.py](../../tests/test_task132_local_rerank.py) 篡改权威 `retrieval_observation` 的测试。
   - **多轮隔离**：新 Task 在 `check_request` 清空 `retrieval_observation`/`retrieval_observation_ref`/`evidence_assessment`，仅通过 `context.history` 继承必要公共对话历史（支持跨轮指代如“它的审批条件是什么？”），不继承旧 Evidence 或旧 Assessment。
4. **V5 vs V6 同条件量化对照（`agent_demo_test` 18 份语料，相同问题 `"聊天可以直接批准退款吗？"`，V5 `9b47b9f` vs V6 当前代码）**：
   - State 体积：`messages` `15,989 B → 2,236 B`（**-86.0%**）；`ToolMessage` 正文 `12,944 B → 557 B`（**-95.7%**）；`call_records` `17,458 B → 3,880 B`（**-77.8%**）；`retrieval_observation` `12,869 B → 12,870 B`（+ `retrieval_observation_ref` `103 B`，同一 3 条 Evidence 权威保留）。
   - Input Tokens：`supervisor` `862 → 862`；`select_retrieval_tool` `466 → 452`（-3.0%）；`assess_evidence` `6,561 → 1,356`（**-79.3%**）；`draft_answer` `6,342 → 821`（**-87.1%**）；**总 Input Tokens `14,231 → 3,491`（-75.5%）**。
5. **测试与技术债务**：
   - Ruff（6 个 V6 Python 文件）：`6 files already formatted`，`All checks passed!`。
   - 回归测试（Knowledge / Order / Refund / Tool / V6 单测 + 真实 PostgreSQL `AsyncPostgresSaver` Checkpoint 恢复与多轮测试）：`96 passed, 1 warning`。
   - 保留技术债务：`prepare_query_core` 跨轮强指代（如“它”）的检索词改写留待独立 Query Rewrite 规划；全仓 515 项历史 Ruff 问题继续作为历史技术债务保留不越界修改。

## V5：RAG 检索性能与质量优化（2026-12-10，待主 Agent / Codex 验收）

在保留 V4 六阶段 LangSmith Tracing 字段与隔离测试库 `agent_demo_test`（18 份语料、22 个有效问题）同口径评测条件下，按“BGE Reranker → Query Embedding → Dense/Sparse/RRF”顺序完成 V5 逐项优化与对照验证（未改 V6 State/Message 或 V7 KV Cache，未提交 Git）：

1. **逐项优化与效果**：
   - **BGE Reranker（`app/knowledge/retriever.py`、`app/core/config.py`）**：`HybridRetriever.search` 仅对 `score_window = min(max(3, query.top_k), len(candidates))` 候选调用 `reranker.score`（默认 `top_k=3` 时仅评分 Top3，不再对第 4~10 位做无用评分；`top_k>3` 时保证所有可能进入 `evidence` 的候选均有原始 BGE logit，不混入路线原生分数），默认 `reranker_batch_size` 由 `2` 调至 `8`，并配合 `embedding_cpu_threads` 由 `2` 调至 `8`。
     - **耗时**：`bge_reranker` 冷启动首题 `4172.36 ms → 257.79 ms`，后 21 题（Run 2..22，排除首题预热）稳态均值 `1664.64 ms → 211.28 ms`（**-87.3%**，中位数 `1673.25 ms → 212.75 ms`）。
     - **质量**：在 `agent_demo_test` 18 份语料 / 22 个有效问题上，`Recall@3=0.6665`、`NDCG@3=0.9516`、`Recall@10=0.9189`、`NDCG@10=0.9573`、`bge_reordered_questions=12/22` 与 V4 一致，且逐题对比 22/22 题的 Top3 排名与最终 `evidence` 完全一致（`MISMATCHES: []`；在已核验的 22 题与指标范围内无质量下降）。
   - **Query Embedding（`app/core/config.py`、`app/knowledge/embedding.py`）**：`embedding_cpu_threads` 由 `2` 调至 `8`（匹配 16 核 CPU 下的 PyTorch 默认并行度）；在 `QwenLocalEmbeddings.aembed_query` 增加有界内存 LRU 查询缓存（上限 128，按 `(profile.key, text)` 隔离，仅在真实模型初始化后启用，并在 `query_embedding` Span `metadata.cache_hit` 记录命中）。
     - **耗时**：22 个不同问题冷缓存下，`query_embedding` 冷启动首题 `1859.54 ms → 470.74 ms`，稳态均值 `292.35 ms → 165.63 ms`（**-43.3%**，中位数 `296.77 ms → 164.07 ms`）；重复查询命中缓存 <1 ms。
   - **Dense / Sparse / RRF 融合（`app/knowledge/fusion.py`）**：在 22 题上对照 `k∈{60,40,20}` 与 `dense/sparse` 权重 `(1.0,1.0)`/`(1.0,0.7)`/`(1.0,0.5)`：降低 Sparse 权重会导致 `Recall@3` 由 `0.6665` 降至 `0.6399`、`BGE NDCG@3` 由 `0.9516` 降至 `0.9268~0.9290`（双路共识排序增益受损）；`k=40/20` 与 `k=60` 指标一致。保留 `k=60, weights=(1.0, 1.0)`，维持 `RetrievalProfile` 兼容与 `0.69 ms` 融合耗时。
2. **V4 vs V5 对照（`agent_demo_test`，18 份语料 / 22 题）**：
   - `Query Embedding` 稳态均值：`292.35 ms → 165.63 ms`（重复查询缓存命中 <1 ms）
   - `BGE Reranker` 稳态均值：`1664.64 ms → 211.28 ms`
   - `RRF Fusion` 稳态均值：`0.67 ms → 0.69 ms`
   - `Recall@3`（BGE）：`0.6665 → 0.6665`
   - `NDCG@3`（BGE）：`0.9516 → 0.9516`
3. **已知限制、QA 闭环与历史债务**：
   - **BGE 动态评分窗口与预算截断约束**：`HybridRetriever.search` 使用动态评分窗口 `score_window = min(max(3, query.top_k), len(candidates))`（默认 `top_k<=3` 时仅评分 Top3，第 4~10 位 `RetrievalCandidate.reranker_score` 为 `None`；`top_k>3` 时覆盖所有可能进入 `evidence` 的候选）。`context_packing` 强制执行 `if score is None or len(selected) >= query.top_k: continue`，禁止未评分尾部候选进入 `evidence`；当已评分候选因 token/字节预算超限被跳过时，不再由未评分尾部候选替补，而是仅返回预算内的已评分 `evidence` 并标记 `truncated=True`。
   - **Embedding 缓存生命周期二次校验**：`QwenLocalEmbeddings.aembed_query` 在读缓存与写缓存前均在 `with self._lock:` 下校验 `not self._closed`，`aclose()` 持同一锁清空 `_query_cache`，防止关闭竞态下在途推理将向量写回已关闭实例。
   - **CPU 全局互斥与并发边界**：`embedding_cpu_threads=8` 基于 16 核开发机实测，低核数容器部署可通过 `.env` 覆盖 `AGENT_EMBEDDING_CPU_THREADS`；CPU 推理（`QwenLocalEmbeddings` 与 `BGEReranker`）共用进程级全局互斥锁 `cpu_capacity = Lock()`，采用**非排队、快速失败**策略（当提交时 `cpu_capacity` 仍被占用，并发请求直接返回 `embedding_busy` / `rerank_busy`；已命中 `QwenLocalEmbeddings` 内存 LRU 缓存的查询不获取 `cpu_capacity`），且**不支持 SingleFlight**（同 Key 并发 Miss 不合并排队，第 2 个请求在容量仍被占用时直接快速失败）。
   - **独立 QA 与历史债务记录**：Codex 独立 QA（`codex-cli 0.175.0`，`gpt-6.1-terra` / `high` / `-s read-only`）已完成两轮静态复测，`V5-QA-001`（P2）与 `V5-QA-002`（P2）均已关闭、6 个修改文件定向 `ruff check --no-cache` 与 `git diff --check` 通过；动态 `pytest` 在 `-s read-only` 沙盒内因无可用临时目录受阻未运行，由主 Agent 在同工作区实测通过（`41 passed, 1 skipped`）。全仓 `ruff check --no-cache .` 检出的 515 项既有历史文件问题（如 `app/core/errors.py` 与历史 QA 脚本）记录为历史技术债务，不纳入 V5 阻断范围。

## V4：RAG Tracing 与观测基线验收（2026-12-10，待主 Agent / Codex 验收）

已完成 V4 阶段 RAG Tracing 埋点核验（Hybrid 六阶段 + Dense-only 三阶段）、数据边界隔离修正、BGE 口径核实及 Context/KV Cache 单次基线核验（仅增观测，未修改检索算法、TopK、RRF 参数、BGE 策略、Prompt、State/Message 结构，未提交 Git）：

1. **Tracing 字段与关联核验**：
   - **Hybrid 路径**（`retrieve_knowledge` 下挂载六个直接子 Span，同一 `trace_id`、`parent_run_id == retrieve_knowledge.id`、无重复 Run、不上传完整向量/文档正文/API Key）：`query_embedding`（`embedding`，模型/维度/耗时）、`dense_search`（`retriever`，`top_k=10`/`recall_count`/`scores`/`chunk_ids`/`evidence_ids`）、`sparse_search`（`retriever`，`top_k=10`/`recall_count`/`bm25_scores`/`chunk_ids`/`evidence_ids`/`index_watermark`）、`rrf_fusion`（`chain`，`dense_chunk_ids`/`sparse_chunk_ids`/`overlap_count`/`dense_only_count`/`sparse_only_count`/`fused_count`/`ranked_results`）、`bge_reranker`（`chain`，`scored_candidate_count`/`rerank_window_size=3`/`raw_scores`/`before_chunk_ids`/`after_chunk_ids`/`reordered`）、`context_packing`（`chain`，`input_candidate_count`/`final_evidence_count`/`context_tokens`/`token_budget=2400`/`truncated`/`selected_chunk_ids`）；父 Run `retrieve_knowledge` 写入 `metadata.rag_summary`。
   - **Dense-only 路径**（`VectorRetriever.search` + `KnowledgeRepository.search`）：已补齐 `dense_search`（`top_k=5`）与 `context_packing`（与 Hybrid 同字段口径），连同 `query_embedding` 与 `retrieve_knowledge` `rag_summary` 形成三阶段观测；不创建无意义的 `sparse_search`/`rrf_fusion`/`bge_reranker` Span。
2. **BGE 评分与耗时口径核实**：
   - `scored_candidate_count` 为实际送入 `BGEReranker.score` 的融合候选数（最多 10）；`rerank_window_size = min(3, len(candidates))`（`local_rerank_order` 仅重排前 3 位）；`reordered` 判定 `list(order) != list(range(len(candidates)))`（前 3 窗口任意换位即记为 True，18 份语料中 12/22 题触发）。
   - `bge_reranker` Span 计时在 `BGEReranker.initialize()` 之后统计，包含分词、CPU 推理及 `local_rerank_order` 后处理，**不含模型权重加载**（首题 4172.36 ms 含首次推理预热）；`1664.64 ms` 为 `agent_demo_test` 18 份语料后 21 题（Run 2..22，每题最多评分 10 条候选）的稳态均值（中位数 1673.25 ms）。
3. **检索质量与性能基线（隔离测试库 `agent_demo_test`，完整 18 份 V2-01 语料，样本量 22 题）**：
   - 语料核对：`documents=18`、`chunks=18`、`positive_qrel_cids_total=18`、`missing_positive_qrel_cids=[]`（100% 匹配）；24 题中排除无正例题 `Q21`、`Q24`，有效评估 22 题。
   - **性能基线（22 题，`cold_first_ms` / `warm_mean_ms`）**：`query_embedding` 1859.54 / 292.35 ms；`dense_search` 12.77 / 5.43 ms；`sparse_search` 13.04 / 6.20 ms；`rrf_fusion` 0.89 / 0.67 ms；`bge_reranker` 4172.36 / **1664.64 ms**；`context_packing` 2.08 / 2.34 ms。
   - **质量对比（22 题同口径均值）**：
     - Dense：`Recall@3=0.6702`、`NDCG@3=0.8731`、`Recall@10=0.9189`、`NDCG@10=0.8812`
     - Sparse：`Recall@3=0.4778`、`NDCG@3=0.7631`、`Recall@10=0.7712`、`NDCG@10=0.7966`（`sparse_unique_positive_questions=0`）
     - RRF：`Recall@3=0.6665`、`NDCG@3=0.9332`（+0.0601）、`Recall@10=0.9189`、`NDCG@10=0.9383`
     - BGE（Top3）：`Recall@3=0.6665`、`NDCG@3=0.9516`（+0.0184，12/22 题重排）、`Recall@10=0.9189`、`NDCG@10=0.9573`
     - Context Packing：`Evidence Coverage@3=0.6665`、`truncated_count=0`
4. **Token、State 与 KV Cache 观测（正式库 `agent_demo`，单次请求样本 `sample_count=1`，非稳态均值）**：
   - 观测请求：`POST /agent/chat`（`"聊天可以直接批准退款吗？"`，仅作单轮现象观测，不与 `agent_demo_test` 22 题统计混合）。
   - LLM 调用：`supervisor` 862 in / 124 out / 74.25% cache hit；`select_retrieval_tool` 466 in / 77 out / 54.94% hit；`assess_evidence` **5,751 in / 213 out / 28.93% hit**；`draft_answer` **5,548 in / 230 out / 27.69% hit**。
   - `KnowledgeState` 序列化：`call_records` 15,656 B、`messages` 14,058 B（含 11,141 B `ToolMessage` 正文）、`retrieval_observation` 11,066 B（`evidence` 2,700 B + `context` 2,611 B + `candidates` 2,711 B），单任务 4 份冗余存储。
   - 工具边界：`scripts/observe_rag_baseline.py` 已拆分 `--mode quality`（默认，`agent_demo_test` 22 题）与 `--mode context`（单次请求观测并显式标注 `sample_count=1`）。
5. **已知限制**：`LANGSMITH_API_KEY` 为 Tracing-only Key 无法 SDK 回查云端渲染；Context/KV Cache 目前仅单次样本观测；`BGEReranker` 仅评估了默认 `window=3` 策略，未做动态跳过对照。
6. **后续待办（不越界实施）**：V5 评估 BGE 推理耗时（~1.66 s）与收益权衡及重排触发策略；V6 治理 `assess_evidence`/`draft_answer` 重复证据注入与 State 存储膨胀；V7 优化稳定前缀以提升 KV Cache 命中率。

## Hybrid RAG Tracing 与 Context Engineering 基线采集（2026-12-10）

已完成 Hybrid RAG 六阶段 LangSmith 手动埋点（`query_embedding`、`dense_search`、`sparse_search`、`rrf_fusion`、`bge_reranker`、`context_packing`，全部挂载于 `retrieve_knowledge` 下，同一 `trace_id`，无重复 Run、无正文/完整向量上传）、轻量级检索质量观测及 Context/KV Cache 基线采集（仅增可观测性，未改检索策略与返回协议）：

1. **核心成果与基线脚本**：
   - LangSmith 接入：`configure_langsmith_env` 在非 `test` 环境导出 `LANGSMITH_*`/`LANGCHAIN_*`（`tests/test_langsmith_smoke.py` 覆盖测试隔离与 `@traceable` 上报）；`fuse()` 与 `retrieve_knowledge` 补充重合/独有计数及 `rag_summary`。
   - 基线脚本 `scripts/observe_rag_baseline.py`（复用 `fixture.json` 22 个有正例问题与 `agent_demo`）：稳态耗时 `query_embedding` 269.53 ms、`dense_search` 4.31 ms、`sparse_search` 3.73 ms、`rrf_fusion` 0.51 ms、`bge_reranker` 1094.01 ms、`context_packing` 2.22 ms；`Dense NDCG@3=0.8548`、`RRF=0.8337`、`BGE=0.8285`、`Evidence Coverage@3=0.4248`（`truncated=0`）。
   - Context/KV Cache 基线（单轮 Knowledge QA）：`assess_evidence` 输入 5,751 tokens（KV Cache 命中率 28.93%）、`draft_answer` 输入 5,548 tokens（命中率 27.69%）；`KnowledgeState` 中 `call_records`（15,656 B）、`messages`（14,058 B，含 11,141 B `ToolMessage` 正文）与 `retrieval_observation`（11,066 B）存在 4 份证据冗余。
2. **已知限制**：`LANGSMITH_API_KEY` 为 Tracing-only Key，无法通过 SDK 回查云端渲染树；`agent_demo` 仅导入 6 份主文档，绝对 Recall@10 为 `0.4475`；Dense-only（`VectorRetriever`）未加 `context_packing` 埋点；Codex 独立复核仍待在 Codex Desktop 中完成。
3. **后续优化方向（本轮未实施）**：剔除 `assess_evidence`/`draft_answer` 中冗余 `ToolMessage` 并稳定前缀以提升 KV Cache 命中率；精简 `ToolMessage`/`call_records` 存储冗余；评估 BGE Reranker 按需触发以降低 ~1.09 s CPU 延迟。

## 正式环境 V2 RAG 恢复与端到端验证（2026-12-09，待 Codex 独立复核）

按用户授权复用已有 V2 RAG 资产完成正式环境切换（未重编镜像、未下载模型、未重迁 Schema、未删旧卷）：

1. **切换前备份与兼容核查**：备份 V11 `agent_demo`（`/home/white7/agent-db-backups/pre-v2rag-switch-20261209/agent_demo_v11.dump`，SHA256 `3e368a8258010ab59e03e7292ddf887e60c8758754c8ec62aa8d99958bc98894`，113 项）、`compose.yaml.bak`（SHA256 `2ad05e92da4ef01faf554601cb50ee300f48109cf218db324ee4cabd0403d350`）及本机 `.env`（`D:/AI/backups/agent-project/env.pre-v2rag-20261209.bak`）。核对新旧镜像均为 PG `17.12-1.pgdg12+1`、`PGDATA=/var/lib/postgresql/data`、`uid=999(postgres)`。
2. **容器与扩展**：正式 Compose 切换为 `v201pt-candidate:1.5.1-vector2`（`shared_preload_libraries=pg_textsearch`），沿用原卷 `pg1712-final-data-6595e98667c4`、原网络与 `192.168.150.101:5432`。双库均已启用 `pg_textsearch 1.5.1`、`zhparser 2.4`、`vector 0.8.7`、`plpgsql 1.0` 及 `public.chinese (PARSER = zhparser)`，并将 `knowledge_documents` / `knowledge_chunks` 归属对齐 `agent_app` / `agent_test`。
3. **知识导入与 Hybrid 激活**：`.env` 开启 `AGENT_EMBEDDING_ENABLED=true`、`AGENT_KNOWLEDGE_RETRIEVAL_MODE=hybrid`；补充 `tiktoken` (`cl100k_base`) 本地缓存后完成 `data/knowledge/manifest.json` 6 份文档导入（6 批 embedding）及 Sparse BM25 索引激活（`watermark=8`）。
4. **FastAPI 与 LangSmith 端到端验证**：
   - `GET /health`：`agent_ready=True`、`database_status="ready"`、`embedding_status="ready"`、`knowledge_ready=True`、`knowledge_status="ready"`、`checkpoint_status="ready"`、`store_status="ready"`。
   - 订单查询（`demo-order-a-001`）：`completed`（`128.50 CNY`）。
   - 知识问答（Hybrid：Dense + BM25 + RRF + Top3 局部 BGE 重排）：`“模拟退款需要人工审批吗？”` 曾出现 1 次模型 `citation_invalid`（已记录不隐瞒）；`“聊天可以直接批准退款吗？”` 成功 `completed` 并返回 3 条已核验来源（`approval-wait`、`refund-entry`、`refund-safety`）。
   - LangSmith 自动 Tracing（`Agent ID=agent`、`Environment=LOCAL`）：`wait_for_all_tracers()` 无报错完成。**待 Codex 独立复核。**

## 正式/测试库 V6→V11 迁移与 LangSmith Tracing 验证（2026-12-09，待 Codex 独立复核）

按用户授权方案 A 完成数据库网络恢复与 Schema V6→V11 迁移（未重建容器/卷，保留 PG 17.12 与已有 5 条演示订单，不涉及 Git 提交/推送）：

1. **容器网络恢复**：虚拟机异常重启后 `agent-engine-demo-db-postgres-1` 脱离 `agent-engine-demo-db_default`，已重连（`172.19.0.2`）并重启恢复 `192.168.150.101:5432->5432/tcp` 监听。
2. **双库备份与迁移**：
   - 备份目录 `/home/white7/agent-db-backups/pre-v6-to-v11-20261209/`：`agent_demo_v6.dump`（`pg_restore --list` 79 项，SHA256 `ef220dedc0f0af312ea0ec2fd54619484b010c951ab3fb94d0ad00ac7a8bf909`）与 `agent_demo_test_v6.dump`（79 项，SHA256 `a2f1ca09b7872213e51f86bfc2f9d9f19b28e268ee94b01ca6accc1bbebda091`）。
   - 因 `knowledge_chunks` 归属 `agent_bootstrap`，先以 `agent_bootstrap` 执行 `007_knowledge_sparse.sql` 并设置 `knowledge_index_state` 归属为对应业务角色（`agent_test` / `agent_app`），随后通过 `scripts.migrate` 完成 `008`～`011`；双库 `schema_migrations` 均为 `1..11`，`agent_demo` 原 5 条订单完整保留。
   - 测试库 `test_order_postgres.py`、`test_postgres.py` 4 passed；面向 `127.0.0.1:56431` 隧道的专用隔离用例因目标地址差异未通过。
3. **BM25 与运行态**：正式库仅含 `plpgsql 1.0`、`vector 0.8.7`，未安装 `pg_textsearch`/`zhparser`；当前配置 `knowledge_retrieval_mode=dense`、`embedding_enabled=false`。若切换 `hybrid`，`app/knowledge/sparse.py` 会显式拒绝（`sparse_index_unavailable`），不存在静默降级。
4. **FastAPI 与 LangSmith 验证**：`GET /health` 返回 `agent_ready=true`、`database_status=ready`、`checkpoint_status=ready`、`store_status=ready`；`POST /agent/chat` 真实订单查询（`demo-order-a-001`）返回 `completed`；知识问答因 `embedding_enabled=false` 显式返回 `capability_unavailable`；LangSmith 目的地址 `(None, {'kind': 'AGENT', 'id': 'agent', 'environment': 'LOCAL'})`，`wait_for_all_tracers()` 无报错完成。**待 Codex 独立复核与验收。**

## 全项目联调及合并授权（2026-11-20）

当前V2基线完整回归322 passed/0 failed/0 skipped，真实TCP订单/隔离/知识/跨进程退款恢复、偏好控制、Context维护及SSE断流场景完成。两项发现保留：IT-001能力介绍输入曾路由失败、根因未确定；IT-002订单确定性中文展示限制。用户明确“记录即可，无需现在修复”，并授权V2分支合入main；见[联调报告](../integration/2026-11-20/report.md)和[处理决定](../integration/2026-11-20/issue-disposition.md)。本次不修复业务代码，不将两项发现标为已解决，合并与远端状态以实际Git回执为准。

## V2 03 = VERIFIED（2026-11-20，已归档推送）

用户随后明确授权“提交并push git”，V2 03已以a6ba906交付到origin/v2并核验远端，另补文档回执；见[Git归档回执](../v2/v2-03/v2-03-git-archive-receipt.md)。4项无关遗留文件保留本地，阶段仍VERIFIED；下文等待Git/未提交为技术交付时状态，不推导合并main或后续开发授权。

Gemini六Task初步交付经两轮定向修复、原生独立QA与主Agent复核，六Task均VERIFIED，V203-QA-001～008关闭。完整真实隔离回归322 passed/0 failed/0 skipped，固定订单及受保护数据前后比较通过；真实Qwen和服务启停通过。独立真实模型13次/6710 known tokens，固定五题5/5，两条多候选完整PG链路及单工具成本对照通过，未声称收益。见[交付报告](../v2/v2-03/v2-03-stage-delivery-report.md)、[最终独立QA](../v2/v2-03/qa/v2-03-final-qa-report.md)及[接管记录](../v2/v2-03/v2-03-takeover-ledger.md)。原FAIL、中断、编码和环境失败保留；全范围Ruff三项基线E501及旧审批跨进程等未覆盖边界如实留档。实际Subagent均Terra/high，源码已停止修改，尚无Git或正式数据库授权；HEAD仍1f3d736，未暂存/提交/推送。等待人工正式验收与Git归档授权，不进入后续开发。V2 02及更早记录保持，下文旧状态仅保留历史语境。

## V2 02 = VERIFIED（2026-11-20，等待人工验收）

用户随后明确授权“提交git并push到远程”。V2 02已以9821ab7交付到origin/v2并核验，必要文档前置为790fa08，另补记归档回执；见[Git回执](../v2/v2-02/v2-02-git-archive-receipt.md)。不推导合入main、正式迁移、V2 03或额外人工验收状态变更。

六Task实施、自测、独立QA和主复核完成。最终完整真实隔离回归290 passed/0 failed/0 skipped，正式独立QA定向38 passed/0 failed/0 skipped；数据保护及真实Qwen/PG/Saver/Store启停通过。当前v5固定八例语义独立PASS，资源消费input6958→225，摘要成本单列；真实输出参数/截断、来源边界及缺失信息推断问题均已修复复测，所有编号问题关闭，原失败保留。

本轮按冻结依赖逐项Implementer→独立QA→主复核，12个原生子会话实际Terra/high元数据已核对。正式库、原.env和接管已有内容保持；开发已停止，Git归档按上述新授权执行，不进入V2 03。实际边界及未覆盖范围见[阶段交付报告](../v2/v2-02/v2-02-stage-delivery-report.md)、[2.3.2主复核](../v2/v2-02/v2-02-task232-main-review.md)及[建议归档范围](../v2/v2-02/v2-02-git-archive-proposal.md)；[执行协调记录](../v2/v2-02/v2-02-execution-ledger.md)保留接管与所有修复历史。以下“V2 02维持设计状态”为历史语境。

## V2 01 = ACCEPTED（2026-11-19）

六个 Task 均为 **ACCEPTED**。本轮正式接受 1.1.2、1.2.1、1.2.2、1.3.1 并归档专项实现记录、独立 QA 和原始证据。1.1.1 与 1.3.2 沿用既有正式验收及交付提交。当前基线无未关闭的 P0/P1 或阶段技术阻塞，指标、V1 回归及风险见[阶段正式验收](../v2/v2-01/v2-01-stage-acceptance.md)。V2 02/03 维持设计状态。以下记录保留原轮次语境。

## V2 01 Task 1.3.2 = ACCEPTED（2026-11-19）

用户正式批准采用 RRF Top3 局部 BGE 重排并授权归档，独立 QA PASS，`V201-132-QA-001` 已关闭。冻结集真实五轮，纯 RRF→局部 BGE 的 Recall@3 为 1.0000→1.0000、MRR@3 为 0.9667→1.0000、nDCG@3 为 0.9606→0.9779。实际检索排序 24/24 一致，业务 6/6，隔离 PostgreSQL 定向回归 38 passed。独立新题泛化、前三之外证据无法由局部策略补回、并发排序稳定性继续留档。见[正式验收与证据索引](../v2/v2-01/v2-01-task132-acceptance.md)。直接依赖随代码归档，前置 Task 的正式验收状态保持原记录。以下旧失败、待裁决和未推送描述保留各自历史语境。

## V2 01 续执行（2026-11-18）

用户已授权继续 V2 01 开发。Task 1.2.1 = VERIFIED，真实隔离库独立复测 PASS，V201-121-QA-001 已关闭，V1 知识/Graph 定向回归 23 passed。见[主复核](../v2/v2-01/v2-01-task121-main-review.md)。1.1.2 技术交付与 QA 证据保持，Git 归档尚未授权。

Task 1.2.2 = VERIFIED，真实 BGE 与正常语料、共享容量的独立复测已通过，见[主复核](../v2/v2-01/v2-01-task122-main-review.md)。Task 1.3.1 = VERIFIED，真实应用烟测及受治理 Graph 独立 QA 已通过，见[主复核](../v2/v2-01/v2-01-task131-main-review.md)。Task 1.3.2 功能与 V1 兼容性验证通过，检索质量收益 FAIL。独立 QA 关闭 QA-002，V201-132-QA-001 继续 OPEN：C→D nDCG@3 0.9606→0.9233。V1 完整真实回归 238 passed/0 failed/0 skipped；固定业务复测 6/6。见[主复核与决策边界](../v2/v2-01/v2-01-task132-main-review.md)。等待用户裁决重排方案，正式数据库与 Git 提交均未更改。

## 当前交付（2026-11-18，Task 1.1.2 = VERIFIED）

Task 1.1.1 保持 ACCEPTED。Task 1.1.2 已完成开发、真实隔离验证、独立 QA PASS 和主复核，等待人工验收及 Git 归档授权。见[实施报告](../v2/v2-01/v2-01-task112-implementation-report.md)、[独立 QA](../v2/v2-01/qa/v2-01-task112-qa-report.md)和[主复核](../v2/v2-01/v2-01-task112-main-review.md)。

迁移 007 可在仅安装 pgvector 的 V1 环境使用。隔离环境验证历史回填、事务发布、版本替换、删除同步、失败回滚与重试、受控索引激活。V1 真实定向回归 12 passed，应用健康检查通过。正式库未执行迁移或写入。未提交或推送，本轮不启动 1.2.1。

## 当前交付（2026-11-18，Task 1.1.1 = ACCEPTED）

Codex 独立复验通过，用户正式接受并授权本 Task 的 Git 归档。固定基线为 PostgreSQL 17.12、pgvector 0.8.7（包 +2）、pg_textsearch 1.5.1、zhparser 2.4 和 SCWS 1.2.3。见[验收和证据索引](../v2/v2-01/v2-01-task111-acceptance.md)。

BM25 并发分数/排序稳定性、应用级 Dense-only 回退、RRF/BGE 和完整质量评测留待后续 Task。V2 01 阶段仍在进行，1.1.2 等待另行启动。以下待复验与旧候选阻塞记录为历史。

## 最新补证（2026-11-18，Task 1.1.1 PENDING_CODEX_REVIEW）

已在隔离候选镜像 `v201pt-candidate:1.5.1-vector2` 完成三项补证：参数化/中英混合 BM25 逐例断言 PASS；`REPEATABLE READ` 下 Dense/Sparse 同快照，版本替换后旧 `v1-refund` 的 `is_current=false`；REINDEX 超时失败后索引仍有效、5000 行校验和不变，重试成功，BM25 索引禁用时 Dense-only Top5 可执行。详见[Task 1.1.1 补证报告](../v2/v2-01/v2-01-task111-report.md)及[证据目录](../v2/v2-01/evidence/v2-01-task111-evidence-20261118/)。

未执行 1.1.2 及后续 Task；未修改/重启正式数据库、业务代码、设计、迁移或 V1 配置；未提交 Git。状态待 Codex 独立复验，不自行宣布 Task 1.1.1 ACCEPTED。

## 最新变更（2026-11-18，V2 01 BM25 切换 REQUIRES_FIX）

BM25 主方案已由 ParadeDB pg_search 切换为 Tiger Data pg_textsearch 1.5.1，中文采用 zhparser 2.4 + SCWS 1.2.3；PostgreSQL 17.12/vector 0.8.7 及既有 Dense 路径不变。隔离环境完成 PG17.12 headers 安全构建、扩展加载、中文索引、事务回滚、增量更新、重启、过滤后 TopK、5000 Chunk 压力及并发可见性复测，详见[切换报告](../v2/v2-01/v2-01-bm25-switch-report.md)。

本轮完成与正式基线一致的 pgvector `0.8.7-1.pgdg12+2` 候选镜像重建；候选容器内 7 项实际加载产物 SHA256 全部 `OK`，过滤 TopK 顺序扫描与 BM25 索引扫描逐行一致，DELETE 提交后旧关键词不再命中。并发只证明固定夹具下未提交变更不可见、提交后可见，不对历史“返回 0”作根因结论。临时语料上 Jieba 与 zhparser 的 BM25 质量接近（Jieba Recall@10 0.8792 / MRR 0.9167；zhparser 0.8625 / 0.9167），未冒充 V2 冻结语料或完整 RAG 质量通过。

本轮仅改 `app/knowledge/models.py` 的 SparseIndexProfile 及设计/状态/报告文档；未改业务数据、迁移、`.env`、V1 代码或正式数据库，未启用 pg_search，未提交 Git，未进入 1.1.2。Codex 独立验收为 `REQUIRES_FIX`；第二轮修复映射见[QA 修复报告](../v2/v2-01/qa/v2-01-bm25-switch-qa-fix-report.md)，构建/运行原始证据见[证据目录](../v2/v2-01/evidence/v2-01-bm25-switch-evidence-20261118/)。正式镜像含 `pg_search.so`，但数据库未安装、未启用；三态事实见[正式事实](../v2/v2-01/evidence/v2-01-bm25-switch-evidence-20261118/formal-facts.txt)。

## 最新门禁结果（2026-11-17，1.1.1续作 BLOCKED）

PG17.12隔离环境完整功能探针退出0：中文/英文标识、过滤后Top K、参数化、事务更新/删除回滚、Dense/Sparse同快照及重启持久化通过，专用容器/卷已精确清理。本地契约7 passed。
但固定pg_search0.26.6源码依赖pgrx0.19.3，上游要求修复版pgrx和修复后的PG headers重建，现缺安全构建证明。独立QA确认V201-111-QA-002/P1 OPEN；Task1.1.1仍BLOCKED，不进入1.1.2。
[续作实现](../v2/v2-01/v2-01-01-compatibility-resume-report.md)、[独立QA](../v2/v2-01/qa/v2-01-01-compatibility-resume-qa-report.md)、[主复核及路线](../v2/v2-01/v2-01-01-resume-main-review.md)。原001在17.12基线的加载阻塞解除，17.6历史失败仍保留，不冒称已修复旧组合。
正式容器保持healthy且未重启，pg_search未启用，业务/迁移/.env/冻结设计未改；无Git提交推送。下一步需确定可追溯安全构建路线，当前VM约1.15GB空闲，不盲目启动大型源码编译、不删除备份/卷。

## 最新续执行授权（2026-11-17，V2 01）

用户在原库升级完成后明确要求继续01开发。本轮恢复Task 1.1.1：以已批准的新运行基线PG17.12/vector0.8.7核查pg_search安全构建来源，补齐独立环境的完整兼容门禁及契约，原始17.6失败证据保留。
Implementer与QA采用新建gpt-6.1-terra/high、干净上下文，按Task串行；1.1.1经独立QA及主复核通过后才推进1.1.2及后续依赖Task。安全构建或部署门禁未满足时不得假通过，不擅自重启正式库或改用SQL BM25。
本轮不进入V2 02/03，不从开发授权推导阶段ACCEPTED或Git提交/推送授权；已有工作区改动、正式HBA绑定、原卷及备份继续保护。下文升级轮次的停止条款由此次明确续执行授权覆盖。

## 当前运行基线（2026-11-17，PG17.12 升级完成）

用户已明确批准原库升级。原端点192.168.150.101:5432现为PG17.12/vector0.8.7（包+2，17.12 headers来源已核），
采用最终停写备份恢复的新卷；原17.6容器/原卷及全部备份保留。独立最终QA PASS、主复核通过，
两库各13表完整数据/结构/权限与最终备份一致；验证库完整真实Qwen/PG门禁229 passed/0 failed/0 skipped，
切换后原配置应用健康通过，Embedding原开关仍禁用，不冒称生产RAG通过。
见[升级报告及配置依赖/回退边界](../v2/v2-01/v2-01-pg1712-upgrade-report.md)、[最终QA](../v2/v2-01/qa/v2-01-pg1712-upgrade-final-qa-report.md)。
已开放正常写入，禁止未经增量核对直接切回旧库；当前升级根目录包含正式HBA绑定，不能清理。
原.env、业务代码及迁移未改，Git仍为v2/232469a且未提交本轮改动。

V2 01仍IN_PROGRESS，pg_search尚未在正式库启用，启用/安全重构建及完整兼容门禁未完成；
本轮不进入1.1.2或02/03开发，不把原PG17.6兼容失败历史改写为已通过。
用户另要求全部原生子Agent使用gpt-6.1-terra/high，项目默认及Implementer/QA配置已生效并实测调用；旧子会话已停止，后续只用经核对的新模型。
下文PG17.6未升级等描述为此前轮次记录，以本段及最新用户指令为准。

## 当前开发（2026-11-17，V2 01 IN_PROGRESS）

06交付98af9d8、归档回执232469a已推送real-model-chat/main，v2从main创建并推送同基线，远端SHA已核验。六项旧遗留与三份批准设计未混入06；保护摘要核对无变化。当前仅V2 01获开发授权，从[Task1.1.1](../v2/v2-01/v2-01-01-compatibility-execution-task.md)开始串行实施/独立QA；其余Task等待该门禁，02/03不开发。V2 01当前IN_PROGRESS，设计批准不等于技术/正式验收。

1.1.1真实兼容门禁现为BLOCKED，独立QA及[主复核](../v2/v2-01/v2-01-01-main-review.md)确认V201-111-QA-001/P1 OPEN：[原始证据](../v2/v2-01/evidence/v2-01-01-compatibility-evidence-20261117.json)、[实现报告](../v2/v2-01/v2-01-01-compatibility-report.md)。官方pg_search0.26.6包在固定PG17.6/vector0.8.7隔离镜像构建成功，但预加载失败，缺少`pg_mblen_cstr`符号；不能据此泛称所有ParadeDB版本均不支持PG17.6。两库全public行/列摘要、原容器/包版本前后不变，候选容器/卷/镜像及外层传输目录已精确清理。中文/过滤/事务/快照/重启语义未执行，不进入1.1.2、不启用新契约、不擅自升级PG或切SQL。用户技术路线裁决已请求；V2代码/设计尚未Git归档。

## 最新授权（2026-11-17，06 ACCEPTED与V2 01）

用户已正式授权06提交/推送、合入main，再创建v2分支开发V2 01。06采用已有六Task独立QA及主复核证据，状态ACCEPTED；228 passed/0 failed/0 skipped为既有真实门禁，并非本轮重跑。客户端脚本/回填/SSE未实测、Store旧时序观察及六项暂缓差异保留。06交付98af9d8已推送real-model-chat和main并核验，V2设计和旧遗留未混入；见[06归档回执](../v1/v1-06/06-git-archive-receipt.md)。

V2 01～03设计已DESIGN APPROVED，设计文档将在v2分支独立归档，不混入06交付。当前仅V2 01获开发授权，从1.1.1兼容验证与契约开始，Implementer→独立QA串行。ParadeDB精确适配未实测，不得升级原PG或以发布包存在冒充通过；V2 02/03不得开发。该段覆盖下文旧轮次等待状态。

## 当前阶段（2026-11-15，06已授权）

06六Task已完成实现、串行独立QA及主Agent技术复核，阶段VERIFIED，等待用户正式验收（未ACCEPTED、无06 Git归档/推送授权）。06-QA-001/P2已修复、原QA真实复测并主关闭，无未关闭编号问题。最终独立新Python3.13.7环境完整真实PG门禁228 passed/0failed/0skipped，含真实Qwen及原seed幂等窄例外；pip check/Ruff/155文件格式通过。固定PG17.6/vector镜像实际构建、新空双库应用/Saver/Store初始化和幂等、独立SQL审计与临时资源精确清理通过，原数据库未重启/重建。用户已确认Postman导入；客户端后置脚本/变量回填/SSE界面仍未实测，Store旧即时观察风险保留。入口[最终验收](../v1/v1-06/final-acceptance.md)、[简洁Handoff](../v1/v1-06/06-integration-handoff.md)、[06主协调](../v1/v1-06/qa/06-integration-main-review.md)、[632独立QA](../v1/v1-06/qa/06-delivery-qa-report.md)。01～05 ACCEPTED已归档，05交付79d576b/回执HEADf860bb59cd566743dc32912836cecff39f5df74b；六项暂缓变更保持。当前停止，等待用户正式验收及后续明确指令。

## 当前阶段（2026-11-14，05正式验收与Git归档）

**05六Task已实现、独立QA PASS并经主Agent复核，用户已正式验收，阶段ACCEPTED。** 05-QA-001/P2已修复、原QA独立复测并关闭，无未关闭05阻塞。最新完整真实PG216 passed/0 failed/0 skipped；主Agent最终Ruff(app/scripts/tests)通过、147文件格式通过。真实本地Qwen/PG检索、来源问答、显式偏好CRUD/跨会话隔离，以及英语偏好后真实新会话RAG均取得证据。

入口：[05技术验收](../v1/v1-05/qa/05-rag-memory-stage-acceptance.md)、[简洁Handoff](../v1/v1-05/05-rag-memory-handoff.md)、[最新协调](../v1/v1-05/qa/05-remaining-main-review.md)。两库原业务/Saver保持、验收临时数据清理，schema6/Store迁移0～3，用户.env及006原字节保持；演示需显式启用Embedding并导入样本。05交付提交79d576bb47a45ffffe006a2a7182dd23bb825349已推送并核验origin/real-model-chat，含本轮使用的原生项目角色配置；原六项暂缓差异保留。归档回执另作文档提交，不替代交付标识，当前HEAD以git rev-parse为准。见[Git回执](../v1/v1-05/05-git-archive-receipt.md)。**已停止，不进入06。** 下文各IN_PROGRESS/等待状态保留对应历史轮次，以本段为准。

## 当前工作单元（2026-11-13，05已授权）

用户已授权05，并以最新增量指令确定本轮仅本地Qwen Embedding及真实pgvector检索闭环。本工作单元已完成实现、自测、独立QA PASS与主Agent复核，状态VERIFIED，待用户审核；05整阶段仍IN_PROGRESS。任务见[05本地Embedding](../v1/v1-05/05-local-embedding-execution-task.md)，协调见[05记录](../v1/v1-05/qa/05-local-embedding-main-review.md)。模型在Windows D:\AI\models\qwen3-embedding-0.6b，CPU/1024维；原Ubuntu PG17.6安装pgvector。最终完整真实库172 passed/0 failed/0 skipped；QA另独立7项及真实Qwen/新进程持久检索通过。验收数据已清理，两库原业务和Checkpoint保持；见[独立QA](../v1/v1-05/qa/05-local-embedding-qa-report.md)。不改其他Agent/业务，不将本单元完成等同05全部完成，不提交Git。下文“05等待/不启动”为此前交接轮次语境，已被本次明确授权覆盖。


更新：2026-11-13。以本页、当前工作单元和最新QA/协调记录为接手入口，历史记录按需查阅。

- 分支 `real-model-chat`，04交付提交 `ab30f12f8ca4cc9db767f9389d1120ec01c19ea0` 已推送并核验远端；01～04均ACCEPTED且已归档。当前HEAD以git rev-parse为准，后续回执提交不替代交付标识。原六项暂缓差异保留；05等待用户设置角色配置及后续指令，不启动。
- 原生Multi-Agent已接管，Implementer→独立QA串行；不使用Session Bridge。`.codex/agents/implementer.toml`与`qa.toml`已配置，Desktop内置0.167.0-alpha.4.1已实际显式选择两角色，使用fork_turns="none"。验证及兼容性见[配置记录](../../.codex/README.md)；PATH旧CLI0.144.4不兼容，已启动的旧聊天需新开项目聊天加载。该配置轮未提交/推送，05仍等用户审核与后续指令。
- 04-QA-001～006独立复测通过并经主Agent关闭，见[首轮独立复测](../v1/v1-04/qa/04-hitl-checkpoint-refund-fix-01-regression-report.md)。
- 4.3.2正式真实PG/进程/uvicorn/故障/DeepSeek证据见[开发报告](../v1/v1-04/04-hitl-checkpoint-refund-restart-report.md)。最终修复版本完整真实库 **165 passed/0 failed/0 skipped**、Ruff代码通过；旧164项为修复前证据，不替代最终门禁。
- **04-QA-007已独立复测并经主Agent关闭，用户已正式验收04，阶段ACCEPTED，Git归档已完成并核验远端。** [修复记录](../v1/v1-04/fixes/records/04-hitl-checkpoint-refund-fix-02-report.md)、[最终独立复测](../v1/v1-04/qa/04-hitl-checkpoint-refund-fix-02-regression-report.md)及[技术验收](../v1/v1-04/qa/04-hitl-checkpoint-refund-stage-acceptance.md)齐备。原三项失败均409，正常repair跨进程恢复通过，24矩阵必要缺口闭环；没有运行中的实施或QA单元。04归档后停止，不进入05。
- 数据库仅用专用agent_demo_test/agent_test，在线身份/迁移checksum、唯一数据及业务全行集/Saver自身线程精确清理继续要求。原五订单/他人数据保护；仅既有全回归seed幂等测试有明确窄例外，见当前任务。
- 凭据暴露/密码复用及P3-01六份Markdown格式遗留沿用户既有决定保留，不自行换密或扩整改范围。未知框架快照与未sync无可信窗口拒绝自动恢复，限制保留。

主Agent最新裁决见[协调记录](../v1/v1-04/qa/04-hitl-checkpoint-refund-main-review.md)，冻结依据为[D04](../v1/v1-04/04-hitl-checkpoint-refund-detailed-design.md)和[唯一路线图](../v1/development-roadmap.md)。05首个Task为5.1.1，但本轮不得启动。
