# V7-01 设计报告（第二轮修订）：节点级 Prompt Profile 与 KV Cache 治理

> **文档状态**：V7-01 第二轮架构设计修订稿（基于 V6 已提交基线 `81b7c66`）。本阶段仅输出设计文档，**未修改任何业务代码、配置、State、Checkpoint 或 Git 状态**。文中所有能力均严格标注 **`[已有能力]`**、**`[V7 计划新增]`** 与 **`[待验证能力]`**。

---

## 1. V6 现有模型调用链路（基于源码 `81b7c66`）

当前仓库中，一次 Hybrid Knowledge QA 涉及四个模型调用节点，均通过统一 `ModelGateway`（[app/runtime/model_gateway.py:144-298](file:///d:/py/agent-project/agent/app/runtime/model_gateway.py#L144-L298)）执行：

1. **Supervisor**（[app/graph/nodes/supervisor.py:56-87](file:///d:/py/agent-project/agent/app/graph/nodes/supervisor.py#L56-L87)）
   - 构造 `mandatory`：`[SystemMessage(SUPERVISOR_SYSTEM_PROMPT), (可选 SystemMessage("Trusted pending task: " + pending.model_dump_json())), *public_task_messages(state)]`。
   - 调用 `gateway.invoke_structured(messages, schema=NewSupervisorOutput, context=ModelCallContext(..., history=context_history))`。
2. **Select Retrieval Tool**（[app/graph/specialists/knowledge/builder.py:319-330](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/builder.py#L319-L330)、[context_builder.py:94-105](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/context_builder.py#L94-L105)）
   - 经 `ToolSelector.select(...)` 绑定 `search_knowledge` v2 Schema（生产 `knowledge.search` 目的下为确定性单工具短路）。
   - `KnowledgeContextBuilder.build_select_tool_messages` 输出 `mandatory`：`[SystemMessage(选工具固定指令), HumanMessage(canonical({question, retrieval_query}))]`。
   - 调用 `gateway.invoke(messages, tools=list(outcome.binding.schemas), context=ModelCallContext(..., history=context_history))`。
3. **Assess Evidence**（[builder.py:478-488](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/builder.py#L478-L488)、[context_builder.py:108-119](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/context_builder.py#L108-L119)）
   - `build_assess_evidence_messages` 输出 `mandatory`：`[SystemMessage(评估固定指令), HumanMessage(canonical({question, evidence}))]`。
   - 调用 `gateway.invoke_structured(messages, schema=EvidenceAssessment, ...)`。
4. **Draft Answer（`generate_answer`）**（[builder.py:514-526](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/builder.py#L514-L526)、[context_builder.py:122-140](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/context_builder.py#L122-L140)）
   - `build_draft_answer_messages` 输出 `mandatory`：`[SystemMessage(回答指令 + preference_instructions(state)), HumanMessage(canonical({question, evidence: approved_evidence, assessment}))]`。
   - 调用 `gateway.invoke_structured(messages, schema=AnswerDraft, ...)`。
5. **通用 `ModelGateway._build_input` 与 `app.context.builder.ContextBuilder.build`**（[model_gateway.py:164-231](file:///d:/py/agent-project/agent/app/runtime/model_gateway.py#L164-L231)、[app/context/builder.py:40-98](file:///d:/py/agent-project/agent/app/context/builder.py#L40-L98)）
   - `ContextBuilder.build` 在 `history` 非空时调用 `_background(chosen)`（[app/context/builder.py:90-98](file:///d:/py/agent-project/agent/app/context/builder.py#L90-L98)），将全部历史交互打包为**单个 JSON 字符串 `SystemMessage`** 并插在 `mandatory[0]` 之后（[L66-L67](file:///d:/py/agent-project/agent/app/context/builder.py#L66-L67)）。
   - `ModelGateway` 通过 `bind_tools(tools)`（[L254](file:///d:/py/agent-project/agent/app/runtime/model_gateway.py#L254)）或 `with_structured_output(schema, method="function_calling", ...)`（[L285-L290](file:///d:/py/agent-project/agent/app/runtime/model_gateway.py#L285-L290)）以独立工具参数下发 Schema。

---

## 2. V7 要解决的问题及设计目标

### 2.1 当前破坏 KV Cache 与上下文稳定性的四个根因
1. **动态用户偏好拼入 `SystemMessage[0]`**：[context_builder.py:130](file:///d:/py/agent-project/agent/app/graph/specialists/knowledge/context_builder.py#L130) 与 [preferences.py:94-114](file:///d:/py/agent-project/agent/app/graph/specialists/preferences.py#L94-L114) 将 `Verified preferences: {...}` 拼接进 `draft_answer` 的系统指令，导致跨用户或偏好变更后静态前缀失效。
2. **单块 JSON `_background` 破坏 Append-only 前缀**：[app/context/builder.py:90-98](file:///d:/py/agent-project/agent/app/context/builder.py#L90-L98) 将多轮对话序列化为一个 `SystemMessage` JSON 数组，既赋予用户历史过高的 `SystemMessage` 角色权限，又在每轮追加时重写整条消息。
3. **动态 `PendingTask` 混入系统消息区**：[supervisor.py:57-60](file:///d:/py/agent-project/agent/app/graph/nodes/supervisor.py#L57-L60) 将含 `task_id`/`workflow_id`/`entities` 的 `PendingTask` 写入 `SystemMessage`，破坏澄清多轮的前缀稳定。
4. **缺少节点级 Profile、前缀指纹拆分与滞回主动压缩**：[app/context/builder.py:84](file:///d:/py/agent-project/agent/app/context/builder.py#L84) 仅有整包 `input_hash`，未区分静态前缀、压缩周期与历史前沿；压缩只在整窗溢满（`ContextHistoryBudgetExceeded`，[L75-L76](file:///d:/py/agent-project/agent/app/context/builder.py#L75-L76)）时被动触发。

### 2.2 V7 设计目标
- **稳定在前、动态在后**：静态系统规则、固定工具定义与固定 Schema 置前；用户偏好、待决任务、Evidence、Assessment 与当前问题置后。
- **同 Epoch 只追加、达阈值再压缩**：已完成公共历史在同 Epoch 内以不可变角色消息追加；达到滞回阈值时统一压缩并开启新 Epoch。
- **优先节点内复用、不强求跨节点共享**：四节点各自维护独立 `NodePromptProfile`，不破坏 V6 的 State / Message 隔离，不牺牲权限与防注入安全。

---

## 3. `NodePromptProfile` 完整设计 `[V7 计划新增]`

每个模型调用节点声明独立的不可变 `NodePromptProfile`（独立配置，不强求跨节点共享 Prompt、Schema 或 KV Cache）：

| Profile 字段 | `supervisor.route` | `knowledge.select_tool` | `knowledge.assess_evidence` | `knowledge.draft_answer` |
| --- | --- | --- | --- | --- |
| `node_id` | `supervisor.route` | `knowledge.select_tool` | `knowledge.assess_evidence` | `knowledge.draft_answer` |
| `model_profile` | `chat.default`（`Settings.model_name` + 固定采样配置） | `chat.default` | `chat.default` | `chat.default` |
| `system_prompt_version` | `supervisor-route-v2` | `knowledge-select-tool-v1` | `knowledge-assess-v1` | `knowledge-draft-v2` |
| `toolset_version` | `none` | `knowledge.search:v2` | `none` | `none` |
| `output_schema_version` | `NewSupervisorOutput:v1` | `none` | `EvidenceAssessment:v1` | `AnswerDraft:v1` |
| `history_scope` | `session_public_append_only` | `none`（仅需当前 `retrieval_query`） | `session_public_append_only` | `session_public_append_only` |
| `context_policy` | `epoch-summary + append-only + pending-suffix` | `static-prefix + query-suffix` | `epoch-summary + append-only + evidence-suffix` | `epoch-summary + append-only + pref/evidence/assessment-suffix` |
| `cache_policy` | `prefix_stable + adapter_managed` | `prefix_stable` | `prefix_stable + adapter_managed` | `prefix_stable + adapter_managed` |

**固定版本约束**：`system_prompt_version`、`toolset_version`、`output_schema_version`、`model_profile` 必须显式版本化并参与 `static_prefix_hash` 计算，任一变更立即切分逻辑前缀与缓存键。

---

## 4. Static Prefix / Epoch History / Dynamic Suffix 最终结构

### 4.1 严格的消息角色与权限边界（修正项 #2）
- **`SystemMessage`（最高指令权限）**：**仅允许**放置静态系统指令、全局安全边界、防注入规则与节点固定职责（**严禁**将用户历史摘要、用户输入、RAG 文档或工具结果放入 `SystemMessage`）。
- **Epoch Summary（低信任历史事实数据）**：使用 **`HumanMessage`** 承载，以显式结构化数据边界标记（如 `[HISTORICAL_CONTEXT_SUMMARY epoch_id=N status=untrusted_data]` + JSON），确保摘要与原始用户输入处于同一低指令权限层级，不会因压缩而提权。
- **历史原文**：保留原始 **`HumanMessage`（`user`）** 与 **`AIMessage`（`assistant`）** 角色按时间顺序追加，不折叠为 `SystemMessage`。
- **后端可信动态数据（`preferences`、`Trusted Pending Task`）**：
  - 数据来源为后端受控 Store（[preferences.py:11-91](file:///d:/py/agent-project/agent/app/graph/specialists/preferences.py#L11-L91)，白名单枚举 `answer_language`/`answer_style`）或已验权 `PendingTask`（[supervisor.py:34-39](file:///d:/py/agent-project/agent/app/graph/nodes/supervisor.py#L34-L39)）。
  - 为保护静态前缀，它们放入 **Block 3 动态后缀**，但**不能与低信任用户输入/RAG 文档混写成普通文本**：必须由代码注入到独立、不可被用户输入覆盖的结构化字段（如 `trusted_backend_context: {"preferences": ..., "pending_task": ...}`），并由 `SystemMessage[0]` 中的静态安全规则声明仅信任该顶层结构化块且不得越权修改事实/审批/工具参数。
- **当前用户问题**：每个节点仅允许**唯一一个权威注入位置**（Block 3 末尾）。

### 4.2 三区块与八层逻辑顺序（第二轮最终修订）

将 **User Preferences** 从普通动态后缀中独立为“用户级稳定上下文层”，形成清晰的 8 层逻辑顺序：

1. **System Prompt**（`SystemMessage[0]`，纯静态节点指令与安全规则）
2. **Tool Definition / Output Schema**（独立 API 参数，确定性版本与排序）
3. **User Preferences**（用户级稳定上下文数据，非全局 Static Prefix，不具 `SystemMessage` 权限；不同用户不共享缓存身份；偏好变更须同步更新 `user_context_hash`）
4. **Epoch Summary**（`HumanMessage`，低信任历史事实摘要）
5. **Session History**（原始 `HumanMessage` / `AIMessage`，同 Epoch 只追加不改）
6. **Pending Task**（后端可信待决任务状态，独立结构化块）
7. **Evidence / Assessment**（低信任检索证据与结构化评估结论）
8. **当前用户问题**（唯一权威注入位置）

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ [L1-L2] Global Static Prefix（跨用户稳定，static_prefix_hash）           │
│   1) System Prompt（SystemMessage[0]，零用户/任务动态变量）              │
│   2) Tool Definitions / Output Schema（独立 API 参数，确定性排序）       │
├─────────────────────────────────────────────────────────────────────────┤
│ [L3] User-Level Stable Context（用户级稳定，user_context_hash）          │
│   3) User Preferences（结构化上下文数据，不具 SystemMessage 权限；        │
│      按 user_id + preference_revision 隔离，变化不污染 static_prefix_hash）│
├─────────────────────────────────────────────────────────────────────────┤
│ [L4-L5] Epoch History（同会话同 Epoch Append-Only，history_frontier_hash）│
│   4) (可选) Epoch Summary（HumanMessage，低信任数据角色）                │
│   5) Session History（原始 HumanMessage / AIMessage，只追加不重排）      │
├─────────────────────────────────────────────────────────────────────────┤
│ [L6-L8] Dynamic Task Suffix（每次任务/调用唯一变化区）                   │
│   6) Pending Task（后端可信结构化字段，仅 Supervisor 澄清态）            │
│   7) Evidence / Assessment（单份精选或已批准 Evidence + Assessment）     │
│   8) 当前用户问题（唯一权威注入位置）                                    │
└─────────────────────────────────────────────────────────────────────────┘
```

**三方职责分工**：
- **`NodePromptProfile` 决定**：使用哪一版静态提示词、工具/Schema 版本、是否读取历史（`history_scope`）及缓存策略（`cache_policy`）。
- **Context Assembly（`KnowledgeContextBuilder` + `app.context.builder.ContextBuilder`）组装**：节点级 Builder 组装 Block 1 的 `SystemMessage[0]` 与 Block 3 动态后缀；通用 `ContextBuilder` 按 `history_scope` 投影并插入 Block 2（Epoch Summary + Append-only 公共轮次），校验 Token 预算。
- **`ModelGateway` 处理**：调用 `ContextBuilder`、执行预算/主动压缩回调、交由 `ProviderCacheAdapter` 转换供应商 API 参数、计算指纹与采集供应商实际缓存命中指标。

---

## 5. Session History / Node History / Task Context 的关系（修正项 #4）

| 层级 | 定义与权威来源 | 持久化 | 严格注入约束 |
| --- | --- | --- | --- |
| **Session History** | 主图 `AgentState.context_history` + `ContextRevision` 摘要（[transfers.py:113](file:///d:/py/agent-project/agent/app/graph/transfers.py#L113)、[app/context/models.py:54-68](file:///d:/py/agent-project/agent/app/context/models.py#L54-L68)） | `[已有能力]` 主图 Checkpoint + `context_revisions` 表 | 仅存**已完成**公开轮次（`user`/`assistant`），绝不含子图私有 `ToolMessage` 或 `retrieval_observation` |
| **Node History** | 按 `NodePromptProfile.history_scope` 从 Session History 投影出的只读消息序列 | `[V7 计划新增]` **不持久化副本** | `select_tool` 设为 `none`；`supervisor`/`assess`/`draft` 仅投影本 Epoch 摘要与已完成公共轮次；绝不复制 Evidence 或 ToolMessage |
| **Task Context** | 当前 Task 的 `KnowledgeState` / `AgentState` 权威字段（`retrieval_query`、`retrieval_observation`、`evidence_assessment`、`memory_context`、`pending_task`） | `[已有能力]` V6 State（单一权威源） | 仅由节点 Builder 注入 Block 3；`ModelGateway` 拼接 Block 2 时严禁重复注入当前 Task 问题或业务数据 |

---

## 6. `ModelGateway` 与 `ProviderCacheAdapter` 的职责边界（修正项 #3）

- **`ModelGateway`**（[app/runtime/model_gateway.py:144-298](file:///d:/py/agent-project/agent/app/runtime/model_gateway.py#L144-L298)）：
  - 保持领域无关，**严禁**读取 `KnowledgeState`、`retrieval_observation` 等业务字段。
  - 负责通用 `invoke` / `invoke_structured`、Token 预算、调用通用 `ContextBuilder` 完成最终消息组装、计算 `static_prefix_hash` / `history_frontier_hash` / `wire_prefix_hash`、解析供应商返回的真实缓存 Token（`prompt_cache_hit_tokens` / `cache_read` / `cached_tokens`）。
- **`ProviderCacheAdapter` `[V7 计划新增]`**：
  - 将应用层逻辑 Static Prefix（`System Prompt` + `Tool Definitions` + `Output Schema` + `Model Profile`）按**实际供应商 API** 转换为合法请求结构：

| 供应商 | 实际参与前缀匹配的请求参数 | 适配策略 | 不支持参数时的降级 |
| --- | --- | --- | --- |
| **DeepSeek**（当前项目使用，OpenAI 兼容接口） | 服务端自动对序列化后的 `tools`/`schema` + 连续 `messages` 前缀做自动 KV 缓存 | **不发送**虚构的 `cache_control` 或非标准 `prompt_cache_key`；仅保障 `tools`/Schema 键序与 Block 1+2 字节稳定 | 原生自动匹配，无额外参数依赖 |
| **OpenAI** | `tools` + `messages` 前缀（需满足官方最小长度阈值，如 ≥1024 tokens） | 仅在显式配置 OpenAI provider 且端点支持时传递 `prompt_cache_key`（路由提示，非强制命中） | 省略 `prompt_cache_key`，退化为自动前缀缓存 |
| **Anthropic** | `tools` → `system` → `messages` 顺序前缀 | 仅在 Anthropic provider 下，向 `tools` 末尾 / `system` / Block 2 末尾添加合法 `cache_control: {"type": "ephemeral"}` | 非 Anthropic provider 严禁注入 `cache_control` |
| **其他 / 本地 / 未知兼容端点** | 视后端实现而定 | 透传标准消息与 `tools`/Schema，**零非标准字段** | 完全安全降级为普通请求，不影响业务正确性 |

- **Tool Definition / Schema 变更防护**：`ModelGateway` 通过 `convert_to_openai_tool` + `json.dumps(..., sort_keys=True)`（[app/context/builder.py:52-57](file:///d:/py/agent-project/agent/app/context/builder.py#L52-L57)）对实际下发的 `tools` / `schema` 规范化序列化并计入 `static_prefix_hash` 与 `wire_prefix_hash`，确保任何工具定义或 Schema 变更立即反映到指纹变化，不会误判前缀一致。

---

## 7. Prefix Hash、Cache Key 与实际缓存命中的关系（修正项 #1）

明确拆分四个互不混淆的概念：

1. **`static_prefix_hash`（静态前缀指纹）** `[V7 计划新增]`
   - 输入：`[model_profile, node_id, system_prompt_version, toolset_version, output_schema_version, canonical(SystemMessage[0]), canonical(wire_tool_or_schema_defs)]`。
   - 变化频率：仅在提示词、模型、工具定义或 Schema 版本升级时变化；同节点跨用户、跨会话保持恒定。
2. **`epoch_id`（上下文压缩周期）** `[复用 ContextRevision.revision]`
   - 初始为 `0`；**只有完成一次历史压缩并成功发布新 `ContextRevision` 时才递增**。
3. **`history_frontier_hash`（历史前沿指纹）** `[V7 计划新增]`
   - 输入：`[epoch_id, canonical(epoch_summary), canonical(append_only_history_turns)]`。
   - 变化频率：**每次追加一轮新历史都会变化**；仅用于历史一致性校验、Checkpoint 恢复核验与观测，**严禁放入 `prompt_cache_key`**。
4. **`prompt_cache_key`（供应商缓存路由提示，仅支持该参数的供应商使用）** `[V7 计划新增]`
   - 静态层（无历史节点如 `select_tool`）：`f"{node_id}:{static_prefix_hash[:16]}"`。
   - 会话-Epoch 层（有历史节点）：`f"{user_id}:{conversation_id}:{node_id}:e{epoch_id}:{static_prefix_hash[:16]}"`。
   - **关键收益**：同会话同 Epoch 内，Turn 1 → Turn 2 → Turn 3 追加历史时 `prompt_cache_key` **保持不变**，路由到同一缓存分片并持续命中 Turn 1..K-1 的已有 KV 前缀；只有压缩发布新 `epoch_id` 时才切换 Key 开启新周期。
5. **节点内缓存复用优先原则（最终修订）**：
   - **节点内复用优先于跨节点共享**：例如 `draft_answer` 首次调用超时后发起重试，只要 `node_id`、`node_profile_version`、`epoch_id`、`history_frontier_hash`、`user_context_hash`、Evidence 与模型配置均未变化，应复用完全一致的上下文前缀。
   - **严格边界**：不同 Node 不强求共享缓存；同一 Node 上下文发生变化时绝不强行复用旧内容；不得为了缓存命中延迟必要的业务状态更新；**严禁将“模型调用结果缓存”与“供应商 KV Cache（Prefill 加速）”混为一谈**。
   - **四层缓存概念显式隔离**：① Profile 解析缓存（不可变 `NodePromptProfile` 查找）≠ ② Prompt 模板解析缓存 ≠ ③ 最终上下文组装结果（当次临时投影，不缓存过期 Evidence）≠ ④ 供应商 KV Cache（服务端 Prefill 复用）。
   - **对应版本标识与观测指标**：每次调用记录 `node_profile_version`、`static_prefix_hash`、`user_context_hash`、`epoch_id`、`history_frontier_hash`，并与供应商返回的 `prompt_cache_hit_tokens` / `cache_read` 分列观测。
6. **严格区分三件事**：`prompt_cache_key` 只是路由提示，**不能强制供应商命中缓存**；前缀是否可复用取决于实际下发的 `wire` 前缀 token 是否连续一致；实际是否命中**只能以供应商响应中的 `prompt_cache_hit_tokens` / `cache_read` 为准**。

---

## 8. Context Epoch 与主动压缩机制

基于仓库已有的 `ContextRevision`（[app/context/models.py:54-68](file:///d:/py/agent-project/agent/app/context/models.py#L54-L68)）、`ContextRef`（[L49-L52](file:///d:/py/agent-project/agent/app/context/models.py#L49-L52)）、LangMem `asummarize_messages`（[app/context/compaction.py:11-90](file:///d:/py/agent-project/agent/app/context/compaction.py#L11-L90)）与 `select_prefix`（[app/context/manager.py:21-60](file:///d:/py/agent-project/agent/app/context/manager.py#L21-L60)），补充 V7 主动治理边界：

1. **双阈值滞回触发 `[V7 计划新增]`**：
   - `compact_trigger_ratio = 0.65`（Block 1 + Block 2 占可用窗口 `window - output_reserve` 达 65% 时触发主动压缩，不再等到 100% 溢满）。
   - `compact_target_ratio = 0.30`（压缩后历史压降至约 30%，保留最近 `retain_recent` 轮完整原文），避免每轮压线重复触发压缩。
2. **安全可压缩范围 `[已有能力]`**：复用 `select_prefix`（[manager.py:21-60](file:///d:/py/agent-project/agent/app/context/manager.py#L21-L60)），**仅压缩已完成（`COMPLETED`/`REJECTED`）且不在保护窗口内的完整 Task**；未完成任务、澄清中任务、待审批任务严禁压缩。
3. **新 Epoch 发布与失败保护 `[已有能力 + V7 扩展]`**：
   - 摘要生成沿用 `ContextRevision` 状态机（`PREPARING → PUBLISHED → APPLIED`）；**压缩或摘要生成失败时，原 `epoch_id` 与原 `context_history` 完整保留不受破坏**。
   - 发布成功后 `epoch_id = revision` 递增，新 Epoch 的 Block 2 固定为 `[HumanMessage(Epoch N Summary), 保留的最近原文轮次]`，此后同 Epoch 内严格只追加、不重写既有历史。
4. **Checkpoint 恢复一致性**：恢复时按持久化的 `ContextRef(revision, summary_id)` 与对应 `context_history` 重建 Block 2，校验重建后的 `epoch_id` 与 `history_frontier_hash` 与中断前一致。

---

## 9. 多轮 Knowledge QA 完整消息注入示例

场景：同一会话（`user_id="dev-user"`, `conversation_id="conv-1"`, `epoch_id=0`），用户偏好 `{"answer_language": "zh-CN", "answer_style": "concise"}`。

### Turn 1：`"模拟退款需要人工审批吗？"`（无历史）
- **`supervisor.route`**：
  - `SystemMessage[0]`：`SUPERVISOR_SYSTEM_PROMPT`（静态）
  - `HumanMessage[1]`：`"模拟退款需要人工审批吗？"`（唯一问题位置）
- **`knowledge.select_tool`**（`history_scope = none`）：
  - `tools`：`[search_knowledge:v2]`
  - `SystemMessage[0]`：选工具固定指令
  - `HumanMessage[1]`：`{"question":"模拟退款需要人工审批吗？","retrieval_query":{...}}`
- **`knowledge.assess_evidence`**：
  - `SystemMessage[0]`：评估固定指令
  - `HumanMessage[1]`：`{"question":"模拟退款需要人工审批吗？","untrusted_evidence":[Turn1 精选3条]}`（**无 `ToolMessage`**）
- **`knowledge.draft_answer`**：
  - `SystemMessage[0]`：回答固定指令 + 静态偏好优先级规则（**不含用户偏好值**）
  - `HumanMessage[1]`：`{"trusted_preferences":{"answer_language":"zh-CN","answer_style":"concise"},"question":"模拟退款需要人工审批吗？","untrusted_approved_evidence":[Turn1 通过评估的证据],"assessment":{...}}`
- Turn 1 结束后，仅将公开问答对 `(HumanMessage("模拟退款需要人工审批吗？"), AIMessage("模拟退款需要通过本地审批入口人工确认..."))` 追加至 **Session History**；Turn 1 的 `retrieval_observation`、`evidence_assessment`、`ToolMessage` 留在 Turn 1 子图私有状态，**绝不进入 Session History**。

### Turn 2：`"它的审批条件是什么？"`（同一会话、同 `epoch_id=0`）
- **`supervisor.route`**：
  - `[Block 1]` `SystemMessage[0]`：`SUPERVISOR_SYSTEM_PROMPT`（**与 Turn 1 字节级相同**）
  - `[Block 2]` `HumanMessage("模拟退款需要人工审批吗？")` → `AIMessage("模拟退款需要通过本地审批入口人工确认...")`（Append-only 公共历史）
  - `[Block 3]` `HumanMessage("它的审批条件是什么？")`（唯一当前问题位置）
- **`knowledge.select_tool`**（`history_scope = none`）：
  - `[Block 1]` `tools: [search_knowledge:v2]` + `SystemMessage[0]`（**与 Turn 1 字节级相同，静态前缀可复用**）
  - `[Block 3]` `HumanMessage({"question":"它的审批条件是什么？","retrieval_query":{...}})`
- **`knowledge.assess_evidence`**：
  - `[Block 1]` `SystemMessage[0]`（**与 Turn 1 字节级相同**）
  - `[Block 2]` Turn 1 公开问答对（`HumanMessage` + `AIMessage`）
  - `[Block 3]` `HumanMessage({"question":"它的审批条件是什么？","untrusted_evidence":[Turn2 新检索的3条]})`
- **`knowledge.draft_answer`**：
  - `[Block 1]` `SystemMessage[0]`（**与 Turn 1 字节级相同**）
  - `[Block 2]` Turn 1 公开问答对（`HumanMessage` + `AIMessage`）
  - `[Block 3]` `HumanMessage({"trusted_preferences":{...},"question":"它的审批条件是什么？","untrusted_approved_evidence":[Turn2 通过评估的证据],"assessment":{Turn2新评估}})`

**隔离证明**：① 当前问题仅出现于 Block 3 唯一位置；② Evidence 仅在 Block 3 单次注入且无 `ToolMessage`；③ Turn 1 的 `retrieval_observation` 与 `evidence_assessment` 在 `check_request` 已清空，完全不会污染 Turn 2。

---

## 10. 预计修改文件及函数（本阶段未修改）

| 文件 | 预计新增 / 修改函数 | 能力分类 |
| --- | --- | --- |
| `app/context/profiles.py`（新建） | `NodePromptProfile`、四节点 Profile 定义、`compute_static_prefix_hash`、`compute_history_frontier_hash`、`build_prompt_cache_key` | `[V7 计划新增]` |
| `app/context/cache_adapter.py`（新建） | `ProviderCacheAdapter`（DeepSeek / OpenAI / Anthropic / Default 降级适配与 `wire_prefix_hash` 计算） | `[V7 计划新增]` |
| `app/context/builder.py` | `ContextBuilder.build`（移除单块 `SystemMessage` `_background`，改为 `HumanMessage` Epoch Summary + 原始角色 Append-only 历史；`BuiltContext` 新增 `static_prefix_hash`/`epoch_id`/`history_frontier_hash`） | 改造 |
| `app/graph/specialists/preferences.py` | 拆分 `PREFERENCE_PRECEDENCE_RULES`（静态规则）与 `trusted_preferences_payload(state)`（动态值） | 改造 |
| `app/graph/specialists/knowledge/context_builder.py` | `build_draft_answer_messages` 移出动态偏好值至 Block 3；各方法绑定对应 `NodePromptProfile` | 改造 |
| `app/graph/nodes/supervisor.py` | `route_node` 将 `Trusted pending task` 移至 Block 3 结构化后缀并绑定 `supervisor.route` Profile | 改造 |
| `app/runtime/model_gateway.py` | `ModelCallContext` 增加可选 `prompt_profile`；`_build_input` 接入 `ProviderCacheAdapter` 与双口径观测指标（前缀稳定率 vs 供应商实际缓存命中） | 改造 |
| `app/context/manager.py` & `app/core/config.py` | 新增滞回主动压缩阈值配置（`compact_trigger_ratio` / `compact_target_ratio`）与 `epoch_id` 恢复校验 | 改造 |

---

## 11. V7-02 至 V7-05 实施路线

- **V7-02（Profile 与静态前缀净化）**：落地 `NodePromptProfile`；剥离 `draft_answer` 动态偏好与 `supervisor` 动态 `PendingTask` 出 `SystemMessage[0]`；验证跨用户/跨偏好 `static_prefix_hash` 100% 稳定。
- **V7-03（Append-only 历史与 `HumanMessage` Epoch Summary）**：改造 `app/context/builder.py` 移除单块 JSON `SystemMessage` `_background`，落地 `history_frontier_hash` 与多轮前缀不变性单测。
- **V7-04（`ProviderCacheAdapter` 与真实缓存观测）**：在 `ModelGateway` 接入供应商适配层与双口径观测（应用层前缀稳定率 + 供应商 `prompt_cache_hit_tokens`），验证 DeepSeek 与不支持端点的安全降级。
- **V7-05（滞回主动压缩、Context Epoch 恢复与端到端量化验收）**：接入 65%/30% 双阈值滞回压缩与真实 `AsyncPostgresSaver` Epoch 恢复验证；在 `agent_demo_test` 多轮连续 Knowledge QA 中完成 V6 vs V7 量化对照验收。

---

## 12. 兼容性风险及测试方案

### 兼容性风险
1. **既有 Context 单测依赖 `_background` 单个 `SystemMessage`**：V2-02 中直接检查 `messages[1]` 为 JSON `SystemMessage` 的测试需在 V7-03 同步适配为校验 Append-only 历史与 `HumanMessage` 摘要。
2. **动态偏好移至 Block 3 后的模型遵循度 `[待验证能力]`**：需用真实 DeepSeek 模型实测在 `SystemMessage[0]` 保留静态优先级规则、Block 3 放 `trusted_preferences` 时，中英文/风格偏好遵循率是否与 V6 持平。
3. **DeepSeek 实际前缀缓存最小阈值与路由行为 `[待验证能力]`**：需通过真实多轮调用实测 DeepSeek 返回的 `prompt_cache_hit_tokens`，不得用 `static_prefix_hash` 一致率推断真实命中。
4. **Order / Refund 零侵入**：`ModelCallContext.prompt_profile` 默认 `None`，未配置 Profile 的 Specialist 保持原逻辑不变。

### 测试方案
- **单元测试**：`static_prefix_hash` 跨用户/跨偏好不变性；`history_frontier_hash` 逐轮单调变化而 `prompt_cache_key` 同 Epoch 不变；`Epoch Summary` 角色非 `SystemMessage`；不支持缓存的 Provider 不发送 `cache_control`/`prompt_cache_key`。
- **真实 PostgreSQL 测试**：`AsyncPostgresSaver` 下达到 65% 阈值触发压缩 → 发布新 `epoch_id` → 压缩失败保留原历史 → 服务重启后重建一致的 `epoch_id` 与 `history_frontier_hash`。
- **端到端与全量回归**：`agent_demo_test` 连续 3 轮以上 Hybrid Knowledge QA 实测供应商实际 `prompt_cache_hit_tokens`；V6 原有 96 项回归（Knowledge / Hybrid / Order / Refund / Tool / Postgres Checkpoint）全部通过。

---

## 13. 可量化验收标准

| 维度 | 验收内容 | 观测口径 |
| --- | --- | --- |
| **Static Prefix** | 同节点在不同用户、不同偏好、不同问题下 `static_prefix_hash` 稳定率 = 100% | 应用层指纹统计 |
| **History Append** | 同 Epoch 内 Turn K 相对 Turn K-1，Block 1 + 前 K-1 轮消息字节级一致率 = 100%，`prompt_cache_key` 不变 | 应用层字节与 Key 比对 |
| **Context Isolation** | 最终送入模型的消息中：当前问题仅 1 处、无 `ToolMessage`、无重复 Evidence、无旧 Task 数据污染 | `ModelGateway._build_input` 断言 |
| **Cache Observation** | 每次模型调用独立记录 `static_prefix_hash`、`history_frontier_hash` 与供应商返回 `cache_hit_tokens` | **应用层稳定率与供应商命中率严格分列** |
| **Cache Hit Rate** | 多轮真实 Hybrid Knowledge QA 中统计供应商实际 `prompt_cache_hit_tokens / input_tokens`（严禁用 Hash 冒充） | 供应商响应 `token_usage` 实测 |
| **Token Cost** | 对比同环境 `agent_demo_test` 下 V6 vs V7 的各节点及总 Input Tokens 与缓存命中 Tokens | 同问题/同语料对照表 |
| **Checkpoint** | 压缩发布新 Epoch 后重启恢复，`epoch_id` 与 `history_frontier_hash` 与中断前完全一致，不重复触发压缩 | 真实 `AsyncPostgresSaver` 实测 |
| **Regression** | V6 原有 96 项回归（含 Order / Refund / Knowledge / Postgres）+ V7 新增测试全部通过 | `pytest` 0 failed |

---

## 14. 本轮设计修正记录

| 编号 | 原 V7-01 设计问题 | 第二轮修正方案 | 修正理由 | 待验证假设 |
| --- | --- | --- | --- | --- |
| **R-01** | 将 `epoch_prefix_hash` 直接拼入 `prompt_cache_key` | 拆分为 `static_prefix_hash`、`epoch_id`、`history_frontier_hash`；`prompt_cache_key` 仅含 `epoch_id + static_prefix_hash`，不含 `history_frontier_hash` | 原方案每追加一轮历史就会改变 Key，反而导致缓存分片漂移、降低多轮前缀复用；修正后同 Epoch 内 Key 恒定 | OpenAI 兼容端点对 `prompt_cache_key` 的实际路由效果需实测（DeepSeek 不发送该字段） |
| **R-02** | 将 Epoch Summary 包装为 `SystemMessage`；仅简单提出把偏好与 `PendingTask` 移入 `HumanMessage` | Epoch Summary 改为低信任 **`HumanMessage`**（保留原始 `user`/`assistant` 角色历史）；后端可信动态数据（偏好/`PendingTask`）在 Block 3 以独立结构化字段与低信任数据隔离，并由 `SystemMessage[0]` 静态规则限定权限边界 | 用户历史摘要属于低信任数据，放入 `SystemMessage` 会造成指令提权风险；后端可信数据需明确来源与隔离边界 | 将 `trusted_preferences` 移入 Block 3 后，DeepSeek 对中英文/风格偏好的遵循度需在 V7-02 实测验证 |
| **R-03** | 假定 System Prompt、Tool Definition、Output Schema 同属连续消息前缀，并笼统讨论 `cache_control` / `prompt_cache_key` | 显式区分 `System Prompt`（消息）、`Tool Definition`（工具参数）、`Output Schema`（Structured 参数）与 `Model Profile`；引入 `ProviderCacheAdapter` 按供应商 API 转换，严禁向不支持的端点发虚构参数，并计算 `wire_prefix_hash` | 不同供应商 API 结构与缓存规则差异显著（DeepSeek 自动前缀缓存 vs OpenAI `prompt_cache_key` vs Anthropic `cache_control`） | DeepSeek 实际 `tools`/`schema` 与 `messages` 的服务端缓存拼接行为需在 V7-04 实测确认 |
| **R-04** | Session / Node / Task 三层边界缺少“唯一当前问题位置”与多轮防重复注入的端到端示例 | 明确 `select_tool` `history_scope=none`、当前问题唯一注入于 Block 3、Node History 绝不复制 Evidence/ToolMessage，并给出完整 Turn 1 / Turn 2 四节点消息展开示例 | 防止 `ModelGateway` 拼接历史与节点 Builder 重复注入当前问题或透传旧 Task 私有状态 | 多轮强指代下 `select_tool` 设 `history_scope=none` 依赖上游 `retrieval_query`（Query Rewrite 仍留待独立规划） |
| **R-05** | User Preferences 仅放在动态后缀末尾，未区分用户级稳定前缀与全局静态前缀 | 将 User Preferences 独立为第 3 层（紧随 System Prompt 与 Tool/Schema 之后、Epoch Summary 之前），引入独立 `user_context_hash`（按用户与偏好版本隔离，不污染 `static_prefix_hash`，不具 `SystemMessage` 权限） | 用户偏好跨多轮相对稳定，独立分层可在不跨用户串扰的前提下最大化同用户前缀复用 | V7-02 需实测偏好遵循度与 `user_context_hash` 变更感知 |
| **R-06** | 节点内重试/复用原则与四层缓存边界未单独成文 | 明确“节点内复用优先于跨节点共享”，拆分 Profile 解析、Prompt 模板、上下文组装与供应商 KV Cache 四层边界，补充 `node_profile_version` 与 `user_context_hash` 观测标识 | 避免将应用层结果缓存与供应商 KV Cache 混淆，并防止因缓存命中延迟业务状态更新 | V7-04 需结合重试场景实测供应商端实际 KV 命中提升 |
| **R-07** | 可信动态数据（偏好、`PendingTask`）与用户输入/RAG Evidence 混合在同一 `HumanMessage` 或普通字符串前缀中；Order/Refund 仍将动态目标与偏好拼入 `SystemMessage` | 引入进程内、深度不可变且经严格白名单规范化的 `TrustedContext`（不持久化，仅允许已验权后端构造）；由 `ModelGateway` 序列化为独立动态消息与低信任消息物理分离；Order/Refund 动态目标与偏好移出 `SystemMessage`；明确同角色文本与位置约定**不是**模型侧密码学认证，后端权限与业务校验独立保持 | 消除动态业务数据进入 `SystemMessage` 的提权问题，建立调用方到 Gateway 的严格程序边界，防止低信任文本伪造字段回填可信对象 | 真实模型在分离消息形态下的中英文/风格偏好遵循度与抗伪造表现需实测验证 |
| **R-08** | 通用 `ContextBuilder._background` 将历史原文序列化进 `SystemMessage`，造成历史提权 | V7-02 立即将历史移出 `SystemMessage`，并**保留** `HumanMessage`、`AIMessage`、`ToolMessage`（含 `tool_call_id` 配对）的原始角色，禁止把全部历史折叠为单个 `HumanMessage`，禁止 `SystemMessage` 进入历史；完整 Append-only 历史投影与 Epoch Summary 仍留待 V7-03 | 修复角色提权且不破坏既有工具消息协议，同时严格守住 V7-02 与 V7-03 的阶段边界 | 既有预算与压缩回归测试需同步适配原始角色历史布局 |
| **R-09** | `static_prefix_hash` 混入绑定信息、`user_context_hash` 无偏好时退化为 `"none"`、`input_hash` 遗漏无预算/预校验/纠错与 Structured Output 绑定路径 | 严格拆分四重应用层指纹：`static_prefix_hash`（静态 Prompt 前缀）、`static_binding_hash`（工具/Schema/Structured method/模型绑定）、`user_context_hash`（必含可信 `user_id` 与偏好状态，无偏好仍隔离；无身份标记 `None`）、`input_hash`（实际发送前覆盖最终有序消息与完整绑定，覆盖全部路径，未发送不冒充已发送）；`wire_prefix_hash` 留待 V7-04 | 防止应用层指纹与实际模型输入脱节，确保跨用户隔离与多路径可观测，不将应用层指纹冒充供应商 KV Cache 命中 | 纠错重入与各边界路径的指纹一致性需通过单元测试与真实调用核验 |
| **R-10** | `NodePromptProfile.history_scope` 与 `cache_policy` 仅声明未消费 | 由 `ModelGateway` 在预算与非预算分支前统一消费 `history_scope`（`none` 严格不注入历史且不触发压缩器；`session_public_append_only` 沿用现有历史源与预算机制；无 Profile 保持兼容）；`cache_policy` 明确标注为 V7-04 预留，不发送未经适配的供应商缓存参数 | 确保 `knowledge.select_tool` 等节点的 `history_scope=none` 成为程序级硬约束，同时避免提前越界到 V7-03/V7-04 | `history_scope=none` 不触发压缩器及 `cache_policy` 零副作用需单测验证 |
