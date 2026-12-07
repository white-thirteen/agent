# 知性 Agent · Agent Engine

[![Python](https://img.shields.io/badge/Python-3.13.7-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-Async%20SSE-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-Multi--Agent%20%26%20HITL-1C3C3C)](https://langchain-ai.github.io/langgraph/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17%20%7C%20pgvector%20%7C%20BM25-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Tests](https://img.shields.io/badge/Tests-322%20Passed-2EA043)](#质量与验证)

面向工程可靠性的多智能体引擎（**Agent Engine**），基于 **FastAPI + LangGraph + PostgreSQL** 构建。项目围绕电商客服典型场景（订单查询、高风险退款审批、知识库问答、跨会话偏好记忆），重点实践 **多智能体编排、混合检索 RAG、上下文工程治理、渐进式工具披露与 Human-in-the-Loop 可靠执行** 等核心 Agent 工程能力。

[整体架构](#整体架构) · [核心亮点](#核心亮点) · [核心 API](#核心-api-概览) · [目录结构](#项目目录结构) · [快速开始](#快速开始) · [详细文档](#详细文档导航)

---

## 整体架构

系统采用严格的单向分层架构 **`Route → Service → Runtime → Graph（Supervisor + Specialist Subgraphs）`**，将 HTTP/SSE 传输层、运行时执行治理层、图编排层与持久化存储层彻底解耦：

```mermaid
flowchart TB
    Client["Client / Postman / Web"] -->|HTTP / SSE| API["FastAPI Routes (SubscriptionRoute)"]
    API --> Service["AgentService (Session 持久绑定)"]
    Service --> Runtime["AgentRuntime (准入互斥 / 预算治理 / 后台独立执行 / 异常对账)"]
    Runtime -.->|有界队列 EventSubscription| API

    Runtime -->|durability=sync| Supervisor["Supervisor 主图 (结构化路由 / 澄清 / 汇总 / 结算)"]
    Supervisor --> Order["OrderAgent (7 节点有界查询环)"]
    Supervisor --> Refund["RefundAgent (18 节点审批与对账状态机)"]
    Supervisor --> Knowledge["KnowledgeAgent (8 节点受控 RAG 流水线)"]

    Order & Refund & Knowledge --> Gateway["ModelGateway (统一重试 / 超时 / Token 预算 / 在线压缩)"]
    Order & Refund & Knowledge --> Tools["ToolRegistry + ToolSelector + ToolPolicy + ToolExecutor"]

    Tools --> PG[("PostgreSQL 17<br/>业务表 / pgvector / BM25 / Checkpointer / Store")]
    Runtime --> PG
    Gateway --> Context["Context Engineering<br/>(ContextBuilder / LangMem / ContextRevision)"]
    Context --> Archive[("ArchiveStore<br/>本地不可变归档")]
    Knowledge --> LocalModels["本地 CPU 推理 (单槽位互斥)<br/>Qwen3-Embedding-0.6B + BGE-Reranker"]
```

---

## 核心亮点

### 1. 多智能体分层编排与独立运行时（`Supervisor + Specialist Subgraphs`）
- **职责与状态双隔离**：Supervisor 仅负责意图理解、澄清与分派，不持有全量业务工具；三大领域子图（Order / Refund / Knowledge）拥有各自私有 `State`，通过显式契约（`SpecialistInput` / `SpecialistResult`）与白名单映射交互，**子图内部的 `ToolMessage` 与工具轨迹绝不合并回主图**，避免消息污染与快照膨胀。
- **独立运行时治理（`AgentRuntime`）**：
  - 清晰的四层 ID 语义：`thread_id`（PG `sessions` 表持久绑定）→ `task_id`（Runtime 唯一生成，澄清与审批恢复复用）→ `run_id`（单次执行标识）→ `request_id`（进程内幂等去重）；
  - 线程级互斥锁 `_claims` 与全局并发上限控制，防止同会话并发写冲突；
  - **SSE 与后台执行彻底解耦**：Graph 运行在独立的 `asyncio.Task` 中，客户端断连仅回收 `EventSubscription` 不取消后台任务；支持基于 `run_id` 重连推送当前状态快照 + 后续实时事件，有界队列满时自动断开慢消费者保护主协程。
- **跨轮累计预算（`RunScope`）**：通过非持久化上下文通道穿透主子图，统一追踪并限制单任务累计模型尝试次数、工具调用次数与活跃耗时（挂起等待用户输入/人工审批不计入活跃超时）。

### 2. RAG 全链路与混合检索优化（`Dense + BM25 + RRF + BGE Reranker`）
- **离线入库与版本化发布**：
  - 受控 Manifest 解析 → Markdown 标题层级追踪 + Unicode 安全二分 Token 切块（`cl100k_base ≤ 500 tokens`，附带标题路径与原始行号）→ 本地 `Qwen3-Embedding-0.6B`（1024 维 L2 归一化，Query/Document 不对称编码）；
  - 通过 PostgreSQL Advisory Lock 事务原子替换文档与分块，同步维护 `search_text` 与 `watermark`，并基于 `pg_textsearch` + `zhparser`（中文分词 `public.chinese`）构建 BM25 稀疏索引。
- **在线混合召回与重排（`HybridRetriever`）**：
  - 在单个 `REPEATABLE READ READ ONLY` 事务快照内执行 **Dense（pgvector 精确余弦 `<=>` Top 10）+ Sparse（BM25 `<@>` Top 10）** 双路召回，确保两路看到一致的文档版本；
  - 经 **RRF（倒数排名融合，$k=60$）** 消除余弦分数与 BM25 负分量纲差异，再由本地 **BGE CrossEncoder** 对头部候选做局部语义重排（`local_rerank_order`），最后按 `top_k` 与 `2400 tokens / 24 KiB` 预算打包证据；
  - 本地 Embedding 与 Reranker 共享非阻塞 CPU 槽位信号量 `cpu_capacity`（Fail-Fast），防止高并发推理队列雪崩。
- **防幻觉与终审溯源闭环（8 节点流水线）**：
  - 文档证据统一作为低信任数据载荷传入（Prompt Injection 防护），经 `assess_evidence` 评估充分性（不足/冲突直接拒答）；
  - 生成带引用草稿后，在 `validate_sources` 回查 PostgreSQL 核验 `(document_id, document_version, chunk_id, content_hash)` 四元组，若期间知识变更则拒绝输出，确保对外回答与引用来源真实一致。

### 3. Context Engineering 上下文治理与统一模型网关
- **五段式上下文治理链路**：`上下文隔离 → Token 预算 → 历史卸载 → LangMem 增量压缩 → 延迟生效与按需恢复`。
- **不可变归档与原子落盘（`ArchiveStore`）**：仅卸载已终结（`COMPLETED`/`REJECTED`）且完整的历史 Task 前缀（绝不拆分单个 Task）；采用 `DB PREPARING → 同目录临时文件 + fsync + os.link 原子无覆盖发布 → 回读校验 SHA-256 → DB READY` 两阶段发布，支持 `ContextManager.recover()` 按摘要/任务/消息有界还原原文。
- **解决 LangMem 静默裁剪丢消息**：通过 `_GatewayModel` 将 `langmem.short_term.asummarize_messages` 桥接到 `ModelGateway`，在调用前强制预算预检、检测 `finish_reason="length"` 输出截断，并在返回后强校验 `summarized_message_ids == expected` 全集覆盖，任何遗漏立即拒绝落库。
- **`ContextRevision` 延迟生效防漂移**：后台维护压缩（独立预算：最多 2 次 / 30s）只发布 `PUBLISHED` 候选版本，不直接改写 Checkpoint；待下轮新任务经 `adoption_plan()` 双快照前缀证明后，在 `supervisor_node` 内同一步同步写入 `context_ref` 与 `RemoveMessage` 裁剪热消息，落盘后标记 `APPLIED`。暂停/恢复中的任务锁定原有绑定历史并校验所有归档依赖，杜绝上下文漂移。
- **统一模型网关（`ModelGateway`）**：关闭底层 SDK 隐式重试（`max_retries=0`），统一收口超时、分类重试、Token 预算构建（超窗自动触发在线应急压缩）、`Reserve-Before-Call` 预算预扣（失败亦记账）与安全错误归一化。

### 4. ToolRegistry 受控渐进式工具披露与策略治理
- **启动期冻结与版本指纹**：`ToolRegistry.freeze()` 预计算轻量元数据 `ToolBrief`、完整 Function Schema、`schema_digest` 与全局 `catalog_version`，运行期只读零锁竞争。
- **受控渐进式披露（`ToolSelector`）**：
  1. `list_brief()` 按 `AgentType`、权限 Scope、可发现性与业务目的（`PurposeSpec`）过滤，仅返回元数据目录；
  2. 确定性目标与单候选直接短路（零额外 LLM 开销），多候选时在预算门控下由 Selector 模型结构化筛选，支持同任务复用与重发现上限（`max_rediscoveries=1`）；
  3. `resolve_binding()` 校验版本与权限后按需绑定完整 Schema，降低模型上下文开销与误调风险。
- **策略与执行分离**：纯函数 `ToolPolicy` 统一执行权限、来源（`model`/`node`）、参数硬约束、预算与高风险审批校验；`ToolExecutor` 负责批量预检、串行失败短路、读操作有限重试与写操作禁止自动重试。

### 5. Human-in-the-Loop 高风险退款审批与可靠执行
- **精准中断与三元组绑定**：Refund 子图在 `plan_refund_call` 通过 `uuid5` 确定性派生 `operation_id / application_id / approval_id`，固化 14 字段 `subject_snapshot` 与 `subject_digest`（审批严格绑定具体调用与金额，非通用放行令牌）；在 `approval_gate` 调用 LangGraph `interrupt()` 同步落库 Checkpoint，并由 Runtime 通过 CAS 将 `(interrupt_id, checkpoint_ns, checkpoint_id)` 绑定到审批表（支持崩溃漏绑修复 `repair-binding`）。
- **审批恢复与执行前五重重校验**：经控制面 `/admin/approvals/{id}/decision` 核验 `subject_digest` 落库审批后，通过 `/resume` 以 `Command(resume=...)` 唤醒原中断点；执行前重新校验审批有效性、订单归属、支付/退款状态与金额一致，并在真正写库前先将 `PreparedToolAttempt` 同步落盘到 Checkpoint。
- **防死锁事务与双重 Reconciliation 对账**：
  - 领域层 `MockRefundService.execute_original()` 在单事务内按固定顺序加行锁（`demo_orders → refund_requests → approvals` `FOR UPDATE`），已 `SUCCEEDED` 直接幂等返回；
  - 高风险写工具强制 `max_retries=0`，超时或进程崩溃后分别走图内 `reconcile_operation` 与 Runtime `post_gate / reconcile` 对账流程——对账查库先锁 `demo_orders` 等待在途事务结束再读最终状态，已提交直接收敛结果，彻底杜绝重复退款。

---

## 技术栈

| 层次 | 技术选型 |
| :--- | :--- |
| **Web & 流式传输** | Python 3.13.7、FastAPI、Uvicorn、sse-starlette、Pydantic v2 |
| **Agent 编排 & 记忆** | LangChain、LangGraph（`StateGraph`、`interrupt`、`Command`、`AsyncPostgresSaver`、`AsyncPostgresStore`）、LangMem |
| **数据与检索存储** | PostgreSQL 17、`pgvector`（精确余弦）、`pg_textsearch` + `zhparser`（中文 BM25）、`psycopg3` 异步连接池 |
| **模型与本地推理** | OpenAI 兼容 Chat SDK（已验证 DeepSeek `function_calling`）、本地 CPU `Qwen3-Embedding-0.6B`、`BGE-Reranker` |
| **工程与测试** | `pytest`、`ruff`、自定义 pytest 凭据脱敏插件、OpenAPI / Postman / Apifox 集合 |

---

## 核心 API 概览

| 接口 | 方法 | 说明 |
| :--- | :--- | :--- |
| `/agent/chat` | `POST` | 提交对话/澄清续接/新任务（`input_mode`: `auto` / `new_task`），返回 SSE 事件流（`status` / `token` / `workflow_paused` / `error` / `done`） |
| `/agent/runs/{run_id}/events` | `POST` | 断线重连订阅指定 Run 的当前状态快照及后续实时事件 |
| `/agent/runs/{run_id}/status` | `POST` | 只读查询 Run 执行视图、用量与结果 |
| `/agent/tasks/current` | `POST` | 查询当前会话最新持久化 Task 状态与阻塞/审批信息 |
| `/agent/refunds/{application_id}/status` | `POST` | 查询模拟退款申请与执行结果 |
| `/agent/preferences/read` · `/mutations` | `POST` | 跨会话用户偏好记忆（语言/风格）显式读取与版本化变更 |
| `/admin/approvals/{id}/decision` · `/resume` · `/repair-binding` | `POST` | 人工审批决策、中断恢复与绑定修复控制面（仅 `development`/`test` 本机回环启用） |
| `/health` | `GET` | 服务存活与数据库、Checkpoint、Store、模型、Embedding、知识索引就绪状态探针 |

> 完整接口契约与集合见 [apifox/](apifox/) 及 [接口使用文档](docs/v1/v1-06/apifox-api-guide.md)。

---

## 项目目录结构

```text
agent/
├── app/
│   ├── main.py                # FastAPI 工厂、lifespan 单例资源装配与优雅退出
│   ├── api/                   # HTTP 路由、Schema 校验与身份依赖注入
│   ├── services/              # Session 持久绑定、AgentService 与偏好服务协调
│   ├── runtime/               # AgentRuntime、ModelGateway、RunScope、审批快照分类
│   ├── graph/                 # Supervisor 主图、State/Contract/Router 与三大 Specialist 子图
│   ├── agents/                # AgentType / TaskType 枚举与 Prompt 定义
│   ├── tools/                 # ToolRegistry、ToolSelector、ToolPolicy、ToolExecutor 与工具实现
│   ├── knowledge/             # 文档切块、Qwen Embedding、BM25 稀疏索引、RRF、BGE Reranker、Retriever
│   ├── context/               # ContextBuilder、ArchiveStore、LangMem 压缩、ContextRevision、后台维护
│   ├── domain/                # 模拟订单与模拟退款领域服务（带真实 PG 事务与幂等）
│   ├── workflows/             # ApprovalService（审批持久化、三元组绑定与执行核验）
│   ├── memory/                # 基于 LangGraph Store 的用户隔离长期偏好管理
│   ├── infrastructure/        # PostgreSQL 连接池、Checkpointer 序列化器、Session/Store 资源管理
│   └── streaming/             # SSE 事件信封、有界队列订阅与 SubscriptionRoute 生命周期管理
├── migrations/                # 显式编号 SQL 迁移脚本（含 SHA-256 校验）
├── scripts/                   # 数据库初始化、迁移、Checkpoint/Store 建表、种子数据与知识导入脚本
├── tests/                     # 单元、集成、PG 持久化、崩溃恢复与质量回归测试
├── apifox/                    # OpenAPI 导出与 Postman/Apifox 测试集合
└── docs/                      # V1 / V2 详细设计、交付报告、独立 QA 与验收文档
```

---

## 快速开始

### 1. 环境准备（Windows / Python 3.13.7）

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item -LiteralPath .env.example -Destination .env
```

在 `.env` 中配置 LLM 连接信息（`AGENT_MODEL_NAME`、`AGENT_MODEL_BASE_URL`、`AGENT_MODEL_API_KEY`）与 PostgreSQL 连接串（`AGENT_DATABASE_URL`）。

### 2. 数据库初始化与知识库导入

准备支持 `pgvector`（及可选 `pg_textsearch` + `zhparser`）的 PostgreSQL 17 实例后，按顺序显式执行初始化（Web 启动仅检查就绪状态，不自动执行 DDL 或写入数据）：

```powershell
.\.venv\Scripts\python.exe -m scripts.init_databases
.\.venv\Scripts\python.exe -m scripts.migrate --target development
.\.venv\Scripts\python.exe -m scripts.setup_checkpoint --target development
.\.venv\Scripts\python.exe -m scripts.setup_store --target development
.\.venv\Scripts\python.exe -m scripts.seed_orders --target development
.\.venv\Scripts\python.exe -m scripts.ingest_knowledge --target development --root data/knowledge --manifest data/knowledge/manifest.json
```

> 如需启用本地向量/混合检索，下载固定版本 `Qwen3-Embedding-0.6B`（及混合模式所需的 `BGE-Reranker`）权重后，在 `.env` 中设置 `AGENT_EMBEDDING_ENABLED=true` 与 `AGENT_KNOWLEDGE_RETRIEVAL_MODE=hybrid`。

### 3. 启动服务（单 Worker）

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --loop app.infrastructure.postgres:selector_event_loop
```

启动后访问：
- Swagger 文档：`http://127.0.0.1:8000/docs`
- 健康检查：`http://127.0.0.1:8000/health`

---

## 质量与验证

```powershell
# 运行测试套件（默认不触发外部真实 LLM 计费调用）
.\.venv\Scripts\python.exe -m pytest -q

# 代码规范与格式检查
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```

- **V1（01～06 阶段）**：六阶段全部完成开发、独立 QA 与验收（`ACCEPTED`），涵盖基础工程、AgentRuntime & SSE、工具治理与模拟订单、HITL 审批与退款幂等、本地 Qwen RAG & Store 长期记忆、全链路装配与重启故障恢复。
- **V2（01～03 阶段）**：完成 PG 17.12 + BM25 混合检索与 BGE 重排、Context Engineering 上下文治理、ToolRegistry 渐进式披露三阶段开发与独立 QA 验证（完整隔离回归 **322 passed / 0 failed / 0 skipped**）。

> **说明**：本项目定位为面向工程能力的 Agent Engine Demo；订单与退款为具有真实数据库状态的模拟业务（不涉及真实支付），运行时并发控制与本地归档面向单进程单机边界，认证与本地审批控制面仅用于受控演示环境。

---

## 详细文档导航

- [开发文档总览](docs/README.md) · [当前状态 STATE](docs/STATE.md) · [开发规范 AGENTS.md](AGENTS.md)
- **V1 基线与验收**：[V1 总览](docs/v1/README.md) · [项目定位与架构方案](docs/v1/agent-engine-demo-plan.md) · [V1 路线图](docs/v1/development-roadmap.md) · [最终验收](docs/v1/v1-06/final-acceptance.md) · [演示步骤](docs/v1/v1-06/demo-walkthrough.md)
- **V2 演进交付**：[V2 总览](docs/v2/README.md) · [V2-01 混合检索验收](docs/v2/v2-01/v2-01-stage-acceptance.md) · [V2-02 上下文治理交付](docs/v2/v2-02/v2-02-stage-delivery-report.md) · [V2-03 工具渐进式披露交付](docs/v2/v2-03/v2-03-stage-delivery-report.md)
- **协议参考**：[Graph 协议说明](docs/graph-protocol.md) · [Apifox / OpenAPI 指南](docs/v1/v1-06/apifox-api-guide.md)
