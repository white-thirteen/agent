# V7-03 第十八轮独立只读复审提示词

如发现设计不完整，明确 FAIL 和未核验范围。只读审查；禁止修改文件、数据库、Git，禁止嵌套启动子 Agent。沙盒内无需自证外部 CLI 启动横幅。

主设计 `docs/v7/v7-03-append-only-history-and-epoch-design.md` 当前 1081 行。每次工具调用严格只输出下列一个连续区间，禁止合并区间或使用截断输出作证据；逐段记录并核对 1..1081 无缺口。若行数改变，此清单失效，先重新生成。

`1-25 26-50 51-75 76-100 101-125 126-150 151-175 176-200 201-225 226-250 251-275 276-300 301-325 326-350 351-375 376-400 401-425 426-450 451-475 476-500 501-525 526-550 551-575 576-600 601-625 626-650 651-675 676-700 701-725 726-750 751-775 776-800 801-825 826-850 851-875 876-900 901-925 926-950 951-975 976-1000 1001-1025 1026-1050 1051-1075 1076-1081`

源码每段最多 80 行，每次调用只输出一个连续区间，记录每文件实读范围与覆盖率，未完整检查标 `NOT_VERIFIED`。以下为实测总行数；按 1-80、81-160 依次分段，最后一段截止各自总行数。无 `app/runtime/state.py`；`agent_run_outcomes` 是规划表。

| 文件 | 行数 |
| --- | ---: |
| app/runtime/agent_runtime.py | 1855 |
| app/runtime/models.py | 115 |
| app/runtime/context.py | 71 |
| app/runtime/refund_checkpoint.py | 185 |
| app/graph/state.py | 127 |
| app/graph/specialists/refund/builder.py | 919 |
| app/domain/refunds.py | 437 |
| app/tools/implementations/refunds.py | 250 |
| app/tools/policy.py | 200 |
| app/tools/executor.py | 798 |
| app/workflows/approvals.py | 406 |
| app/infrastructure/checkpoint.py | 81 |
| migrations/001_sessions.sql | 7 |
| migrations/002_deferred_thread_uniqueness.sql | 5 |
| migrations/003_demo_orders.sql | 12 |
| migrations/004_refund_approvals.sql | 59 |
| migrations/005_approval_subject_constraint.sql | 6 |
| migrations/006_knowledge_vectors.sql | 34 |
| migrations/007_knowledge_sparse.sql | 12 |
| migrations/008_context_archive.sql | 19 |
| migrations/009_context_compaction.sql | 38 |
| migrations/010_context_revision.sql | 15 |
| migrations/011_preference_control.sql | 14 |

逐项核验 R17-P2-01、模式与绑定持久化、唯一约束、复合外键与触发器、原 Run/Task/新 Run 身份、只读 Guard 重建、十阶段崩溃重入、源码锁序与并发、15 类故障、§9/§10 Mermaid 嵌套。另逐项建立 12 项回归表：history、frontier、anchor、intent、adoption、六项证明、fencing、override、迁移、outcome、SSE、审批阻断；各列包括设计章节、源码文件、实际审查范围、结果、未解决问题。输出 P1/P2/P3 数量、证据与最终显式 PASS 或 FAIL，未验证不得标通过。

同时单列核查 V5/V6/V7-02 兼容与 V7-05 边界，使用相同五列记录证据和缺口。
