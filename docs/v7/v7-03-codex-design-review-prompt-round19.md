# V7-03 第十九轮独立只读设计复审提示词

在全新独立只读会话中执行，不修改文件、数据库或 Git；禁止嵌套启动子 Agent，沙盒内无需自证外部 CLI 横幅。对静态设计作 PASS / FAIL 判定；实施、真实 PostgreSQL 并发和故障注入一律单列 IMPLEMENTATION_NOT_VERIFIED，不能以设计推演冒充实测。

主设计 `docs/v7/v7-03-append-only-history-and-epoch-design.md` 实测 1183 行。必须完整实读以下连续区间：每次工具调用严格只输出一个连续区间，禁止合并区间、禁止使用截断输出作为证据；中文文档每段最多 25 行且小于 8000 字节，Python/SQL 每段最多 80 行。实际字节数或行数变化时先报告并重新计算分段。

- 1–25（2865 字节）
- 26–50（1665 字节）
- 51–75（1087 字节）
- 76–100（2330 字节）
- 101–125（2400 字节）
- 126–150（1261 字节）
- 151–175（1660 字节）
- 176–200（1323 字节）
- 201–225（1102 字节）
- 226–250（2432 字节）
- 251–275（1540 字节）
- 276–300（1726 字节）
- 301–325（4841 字节）
- 326–350（2808 字节）
- 351–375（2540 字节）
- 376–400（1101 字节）
- 401–425（3226 字节）
- 426–450（4248 字节）
- 451–475（4704 字节）
- 476–500（5891 字节）
- 501–525（3542 字节）
- 526–550（5983 字节）
- 551–575（6290 字节）
- 576–600（3177 字节）
- 601–625（5156 字节）
- 626–650（5498 字节）
- 651–675（5503 字节）
- 676–700（4736 字节）
- 701–725（6147 字节）
- 726–750（4019 字节）
- 751–775（5099 字节）
- 776–800（2528 字节）
- 801–825（2403 字节）
- 826–850（4104 字节）
- 851–875（3914 字节）
- 876–900（4773 字节）
- 901–925（1649 字节）
- 926–950（2043 字节）
- 951–975（1185 字节）
- 976–1000（2012 字节）
- 1001–1025（1697 字节）
- 1026–1050（883 字节）
- 1051–1075（3154 字节）
- 1076–1100（2612 字节）
- 1101–1125（2842 字节）
- 1126–1150（2754 字节）
- 1151–1175（3514 字节）
- 1176–1183（1873 字节）

以下各文件逐段完整读取并记录实际区间，行数为当前实测；其中前 23 项为第十八轮核心文件及 001–011 迁移。实际不足或不同须报告，不得声称完整覆盖：

- 1. `app/runtime/agent_runtime.py`：1855 行
- 2. `app/runtime/models.py`：115 行
- 3. `app/runtime/context.py`：71 行
- 4. `app/runtime/refund_checkpoint.py`：185 行
- 5. `app/graph/state.py`：127 行
- 6. `app/graph/specialists/refund/builder.py`：919 行
- 7. `app/domain/refunds.py`：437 行
- 8. `app/tools/implementations/refunds.py`：250 行
- 9. `app/tools/policy.py`：200 行
- 10. `app/tools/executor.py`：798 行
- 11. `app/workflows/approvals.py`：406 行
- 12. `app/infrastructure/checkpoint.py`：81 行
- 13. `migrations/001_sessions.sql`：7 行
- 14. `migrations/002_deferred_thread_uniqueness.sql`：5 行
- 15. `migrations/003_demo_orders.sql`：12 行
- 16. `migrations/004_refund_approvals.sql`：59 行
- 17. `migrations/005_approval_subject_constraint.sql`：6 行
- 18. `migrations/006_knowledge_vectors.sql`：34 行
- 19. `migrations/007_knowledge_sparse.sql`：12 行
- 20. `migrations/008_context_archive.sql`：19 行
- 21. `migrations/009_context_compaction.sql`：38 行
- 22. `migrations/010_context_revision.sql`：15 行
- 23. `migrations/011_preference_control.sql`：14 行
- 24. `app/infrastructure/sessions.py`：59 行
- 25. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py`：791 行
- 26. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/__init__.py`：677 行
- 27. `app/streaming/subscription.py`：64 行
- 28. `app/streaming/events.py`：44 行
- 29. `app/streaming/formatter.py`：20 行
- 30. `app/streaming/response.py`：19 行
- 31. `app/api/routes/agent.py`：97 行
- 32. `app/services/agent_service.py`：104 行
- 33. `app/knowledge/embedding.py`：228 行
- 34. `app/knowledge/fusion.py`：91 行
- 35. `app/knowledge/retriever.py`：260 行
- 36. `app/knowledge/reranker.py`：136 行
- 37. `app/graph/specialists/knowledge/context_builder.py`：189 行
- 38. `app/graph/specialists/knowledge/builder.py`：655 行
- 39. `app/context/profiles.py`：449 行
- 40. `app/context/builder.py`：142 行
- 41. `app/context/models.py`：146 行
- 42. `app/runtime/model_gateway.py`：605 行
- 43. `app/graph/nodes/supervisor.py`：257 行
- 44. `docs/v7/v7-01-prompt-profile-and-kv-cache-design.md`：293 行
- 45. `docs/STATE.md`：277 行

逐项核查并引用具体文件和行号：
1. R18-P2-01：跨 Lease 生命周期 fencing、004 外键约束下物理删除与逻辑关闭和重建、旧世代历史隔离、全部十类写入口、Saver 同连接同事务及同步/删除旁路、锁后时钟、全局锁序与隐式锁。
2. Adoption TX #1 数据库回滚与提交后的协议安全 ABORT、成对槽位、永久记录、重复与 TX #2 并发和重发起。
3. 原有 15 类 Reconcile 与新增 12 类场景逐行覆盖和可执行性；核验 §9/§10/§11 Mermaid 嵌套，并实算 reconcile-binding-v1 向量。
4. SSE 全调用链及 V5/V6/V7-02 源码契约、V7-05 原始规划边界；不能用规划文档替代实际源码核查。

输出问题清单及严重度、具体触发过程、证据与修复建议，并逐项列出以下 12 项全局架构回归：History、Frontier、Anchor、Intent 与 Adoption、六项证明、Fencing、Override、迁移、Outcome 与身份、SSE、审批阻断及只读恢复、V5/V6/V7-02 兼容与 V7-05 边界。每项使用七列：设计章节 / 关键源码 / 实际读取区间 / 不变量 / 验证证据 / 结果 / 未解决问题。未读、截断或未证实必须标为 NOT_VERIFIED，不得推导 PASS。
