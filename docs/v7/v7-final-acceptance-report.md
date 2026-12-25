# V7 整体联调与工程验收

| 裁决项 | 结论 |
| --- | --- |
| `V7_FUNCTIONAL_ACCEPTANCE` | **PASS**。隔离 Schema 012 的应用入口、三 Specialist、审批与恢复、计划压缩及回归门禁通过。 |
| `V7_CONTEXT_INTEGRITY` | **PASS**。八层逻辑有对应实现，近三轮保护、摘要低信任、Frontier、暂停恢复及旧写者拒绝已验证。 |
| `V7_CACHE_OBSERVABILITY` | **PASS**。真实供应商实报缓存用量、输出及 HTTP 耗时可观测，应用层指纹和供应商命中独立核对。 |
| `V7_COMPACTION_EFFECTIVENESS` | **INPUT_REDUCTION_VERIFIED / COST_PAYBACK_NOT_OBSERVED**。12 轮回答总输入减少 9.35%，两次摘要计入后总输入减少 0.32%，累计费用高 47.94%。在可比窗口未观察到成本回收点。 |
| `V7_DEPLOYMENT_READINESS` | **ISOLATED_REHEARSAL_PASS / FORMAL_CUTOVER_PENDING**。已验证备份恢复、011→012、候选启动及运行权限。正式环境仍需独立批准、接线归档及切换前置核对。 |

## 交付范围

| 阶段 | 交付与依据 |
| --- | --- |
| V7-01 | 总体设计冻结。定义静态前缀、可信动态数据、Epoch 与供应商缓存分列观测。[总体设计](v7-01-prompt-profile-and-kv-cache-design.md) |
| V7-02 | Prompt Profile、TrustedContext、节点历史范围及应用层四类指纹。偏好和已验权目标由独立消息传递。[最终实施与验收](../history/state-through-v7-02.md) |
| V7-03 | Append-only History、Frontier、Epoch 采纳、持久终态、Fencing 与恢复矩阵。Schema 012 隔离验收通过。[总体验收](v7-03-overall-acceptance-report.md) |
| V7-04 | DeepSeek 实报命中、未命中、用量与耗时。用户已验收。[KV Cache 实测](v7-04-kv-cache-optimization-result.md) |
| V7-05 | 65%/30% 主动压缩、近期对话保护、候选失败保护及复用 V7-03 采纳。用户已正式验收。[上下文压缩实测](v7-05-context-compaction-result.md) |

当前工作分支为 `v2`，交接基线 `c088f51ceb1132f3d2c7110da966a6d384e0f893`，后续 V7 交付尚在工作区。正式入口的门禁仍要求 Schema 011。隔离实例为 PostgreSQL 17.12，正式库未用于本轮验证。

## 八层逻辑与线上请求形态

下表按本轮验收要求列出八层逻辑。工具和 Schema 属于 API 参数，位置以 Chat Completions 请求结构为准。供应商内部 token 化顺序和缓存读取位置无法从 HTTP 字节顺序反推。

| 逻辑层 | 状态 | 源码、位置与变更条件 | 缓存影响 |
| --- | --- | --- | --- |
| 1. System Prompt | 已实现 | Supervisor 和 Knowledge 的 Prompt Profile 以及 Order、Refund 的固定节点提示构成 `messages[0]`。模板或节点职责调整时更新，用户和任务数据不进入该消息。[Profile](../../app/context/profiles.py) · [Supervisor](../../app/graph/nodes/supervisor.py) · [Order](../../app/graph/specialists/order/builder.py) · [Refund](../../app/graph/specialists/refund/builder.py) | 同节点静态前缀稳定，切换节点会改变提示。 |
| 2. Tool Schema | 已实现 | Registry 提供允许工具的当前有序 Schema。ModelGateway 用 `bind_tools` 或原生结构化输出绑定为请求顶层 `tools` 等参数。工具选择、版本、权限或 Schema 更新时变化。[Registry](../../app/tools/registry.py) · [Gateway](../../app/runtime/model_gateway.py) · [供应商适配](../../app/infrastructure/model.py) | 工具定义与顺序参与应用绑定指纹。不同工具集不假定共享供应商缓存。 |
| 3. 可信用户信息 | 已实现 | 后端白名单偏好、已验权的 PendingTask 字段和确定性目标由 `TrustedContext` 转成系统提示之后的独立 JSON Human 消息。程序内用用户和版本计算身份相关指纹，模型消息只序列化当前允许的字段。偏好、目标或待决状态变化时重建。[TrustedContext](../../app/context/profiles.py) · [偏好来源](../../app/graph/specialists/preferences.py) · [组装器](../../app/context/builder.py) | 内容稳定时复用前缀。该消息排在历史前，字段变化可影响之后的缓存。相同公开字段可能形成相同供应商前缀，应用指纹隔离与后端授权不依赖供应商缓存。 |
| 4. 历史压缩摘要 | 已实现 | Runtime 根据已发布并经采纳的 ContextRevision 从归档引用加载 Summary。组装器在历史前部渲染 `untrusted_epoch_summary` Human 消息。普通追加时摘要不变，新 Epoch 安全采纳才换正文或标识。[Runtime](../../app/runtime/agent_runtime.py) · [组装器](../../app/context/builder.py) · [后台维护](../../app/context/maintenance.py) | 同 Epoch 可作为稳定历史前缀。替换摘要会改变该点起的前缀。 |
| 5. 初始化状态快照 | 等效实现 | 没有额外的持久模型快照。新 Task 或 Epoch 使用可信身份绑定、已验权偏好和目标重建 `TrustedContext`，恢复使用 Checkpoint 和 `context_ref` 核对持久状态。模型仅接收上述允许字段，审批、退款和原 Checkpoint 继续由后端复核，模型摘要不产生权威业务状态。[Runtime](../../app/runtime/agent_runtime.py) · [TrustedContext](../../app/context/profiles.py) · [V7 协调器](../../app/runtime/v7_coordinator.py) | 快照所需的允许字段稳定时沿用层 3 的前缀。权威记录变化后只投影相关字段。 |
| 6. 追加历史交互 | 已实现 | Runtime 从已确认历史投影完整互动，原始 Human / AI 角色在摘要后按序追加。Frontier 校验 Epoch 和范围。Knowledge 工具选择节点通过 `history_scope=none` 主动省略历史。[Frontier](../../app/context/frontier.py) · [Runtime](../../app/runtime/agent_runtime.py) · [Gateway](../../app/runtime/model_gateway.py) | 同节点同 Epoch 的既有公开历史可保持相同字节。前次调用的动态证据尾部和后来加入的公共历史形态不同，不能推断整条请求可复用。 |
| 7. 任务动态上下文 | 已实现 | Supervisor 的模型派生待决草案是独立低信任 Human 消息。Knowledge 的选定证据、评估和问题由节点 Builder 写入当次尾部。Order / Refund 的已验证目标可经层 3，局部工具消息留在专业图。暂停、恢复、审批、退款结果由持久业务记录及运行态检查推进。[Supervisor](../../app/graph/nodes/supervisor.py) · [Knowledge 组装](../../app/graph/specialists/knowledge/context_builder.py) · [审批](../../app/workflows/approvals.py) | 普通证据与任务数据变化影响后缀，放在层 3 的可信目标变化可更早打断前缀。 |
| 8. 当前用户问题 | 已实现，选择节点存在重复表示 | Supervisor 使用当前 Human 消息，Knowledge 评估与草拟使用动态 JSON 尾部的 `question`。Knowledge 工具选择同时带 `question` 和精确的 `retrieval_query.query`，后者为工具参数权威来源。记录为 P3 请求冗余，未改变工具合同。[知识节点组装](../../app/graph/specialists/knowledge/context_builder.py) | 当前问题变化不会改写已确认历史。工具选择的重复字段仅增加当次请求体积。 |

## 完整业务链路

隔离容器内确认 PostgreSQL 17.12 和 pgvector 0.8.7。通过 FastAPI lifespan 和 HTTP 路由运行应用。编排、持久化、订单及退款服务、工具策略、真正的 Qwen 本地向量和 pgvector Dense 检索均参与演练。确定性模型用于业务回归，真实 DeepSeek 用于下节的同节点联合实验。运行角色与连接目标取自隔离实例，退款为一次性数据库内的模拟操作。

| 场景 | 结果 |
| --- | --- |
| Supervisor、Order、跨 Specialist 切换 | Schema 011 经 HTTP 生成订单任务和原 thread。迁移后复用该 thread 完成订单续问，再切至 Knowledge 和 Refund。 |
| Knowledge 两轮问答 | 使用真实 Qwen 生成 1024 维向量，同行入库和查询，pgvector 返回合成政策文档，两轮均输出对应来源。单测另验证证据裁剪和未选内容隔离。 |
| Refund 与 HITL | 同会话申请进入 `waiting_approval`，独立控制面提交审批，恢复后按 Run 查询返回完成。重复 resume 返回 200，数据库只有一条成功模拟退款。 |
| 暂停与恢复 | 暂停阶段保留原 Epoch 及已确认历史。恢复后持久 Frontier 继续包含审批前的公开消息，测试覆盖审批绑定冲突、过期和恢复窗口。 |
| 压缩与采纳 | 低于水位不登记，摘要截断时原 Epoch 保持。有效候选通过下一任务采纳，保护最近三轮。独立 Runtime 重建后验证了持久 Epoch、Anchor 和旧 lease 拒绝。 |

## KV Cache 与压缩联合实验

2026-12-24 UTC 09:55–09:58，两组会话在同一隔离库、相同 synthetic 业务资料和问题序列下使用各自的稳定 thread。两组均走真实 HTTP 和 Runtime，公开回答由确定性模型生成，以免回答波动改变后续历史。每个 Task 拿实际草拟节点输入，经 ModelGateway 发一次真实 `deepseek-flash` 请求；摘要也走真实供应商。对照停用后台主动压缩，保留整窗预算和紧急保护。实验组使用现有 65%/30%，测试窗口 3,750 Token，输出预留 384，最近三轮保留。

两组交替先发，用户偏好、当前问题、证据、角色和 `AnswerDraft` 工具 Schema 在实际请求中逐轮核查，同 Epoch 的已有消息前缀以字节摘要比对。供应商不提供清空缓存的接口，交替先发只减轻冷热偏差。同一账户可共享相同前缀，输出长度也有波动，费用差额不能全部归因于实现。第 13 轮对照触发紧急保护，结束无主动压缩的可比窗口，未将该轮计入下表。24 个进入比较的真实答复均通过证据引用和预定关键事实检查。

每组单元格按「总输入 / 命中 / 未命中 / 输出 Token / HTTP 毫秒」记录。实验组的累计费用含当轮触发的摘要。

| 轮 | 对照 | 实验 | 实验回答 Epoch | 累计费用 USD（对照 / 实验） |
| --- | --- | --- | ---: | --- |
| 1 | 962 / 768 / 194 / 128 / 2007 | 962 / 768 / 194 / 175 / 1137 | 0 | 0.000216408 / 0.000272808 |
| 2 | 1116 / 896 / 220 / 126 / 1084 | 1116 / 384 / 732 / 110 / 1230 | 0 | 0.000438984 / 0.000626712 |
| 3 | 1272 / 512 / 760 / 100 / 937 | 1272 / 1024 / 248 / 132 / 1312 | 0 | 0.000790056 / 0.000865656 |
| 4 | 1427 / 1280 / 147 / 95 / 858 | 1427 / 640 / 787 / 99 / 1026 | 0 | 0.000955836 / 0.001224396 |
| 5 | 1584 / 768 / 816 / 109 / 1034 | 1584 / 1408 / 176 / 123 / 1961 | 0 | 0.001336044 / 0.001433244 |
| 6 | 1739 / 1536 / 203 / 133 / 1335 | 1739 / 1024 / 715 / 142 / 1726 | 0 | 0.001565760 / 0.001824288 |
| 7 | 1893 / 1152 / 741 / 114 / 950 | 1893 / 1664 / 229 / 126 / 1016 | 0 | 0.001931772 / 0.002054172 |
| 8 | 2049 / 1915 / 134 / 100 / 1283 | 2049 / 1280 / 769 / 100 / 909 | 0 | 0.002103462 / 0.003077652 |
| 9 | 2204 / 1408 / 796 / 124 / 1208 | 1807 / 384 / 1423 / 96 / 1104 | 1 | 0.002499510 / 0.003622056 |
| 10 | 2361 / 1536 / 825 / 213 / 1489 | 1964 / 1152 / 812 / 102 / 972 | 1 | 0.003011826 / 0.003994968 |
| 11 | 2516 / 1792 / 724 / 143 / 1052 | 2119 / 1280 / 839 / 138 / 1091 | 1 | 0.003411378 / 0.005104848 |
| 12 | 2670 / 1920 / 750 / 153 / 1258 | 1823 / 384 / 1439 / 108 / 1110 | 2 | 0.003831498 / 0.005668452 |

| 汇总 | 调用数 | 总输入 | 命中 / 未命中 | 加权命中率 | 输出 | 折算费用 USD |
| --- | ---: | ---: | --- | ---: | ---: | ---: |
| 对照回答 | 12 | 21,793 | 15,483 / 6,310 | 71.05% | 1,538 | 0.003831498 |
| 实验回答 | 12 | 19,755 | 11,392 / 8,363 | 57.67% | 1,451 | 0.004318452 |
| 实验第 8 轮摘要，1659 ms | 1 | 993 | 0 / 993 | 0% | 306 | 0.000665100 |
| 实验第 11 轮摘要，1592 ms | 1 | 975 | 0 / 975 | 0% | 327 | 0.000684900 |
| 实验含摘要 | 14 | 21,723 | 11,392 / 10,331 | 52.44% | 2,084 | 0.005668452 |

采用实验所在峰值时段公开价，每百万命中、未命中、输出 Token 分别为 USD 0.006、0.30、1.20，未查账户实扣。两组回答 HTTP 中位数为 1146 ms 和 1107 ms，两次额外摘要共 3251 ms。对照窗口之外的一次输出上限校准和一次第 13 轮预算保护探针额外折算 USD 0.000671808。[定价](https://api-docs.deepseek.com/quick_start/pricing/) · [DeepSeek 缓存规则](https://api-docs.deepseek.com/guides/kv_cache/)

- 同 Epoch 已确认前缀保持稳定，供应商命中仍受缓存写入和预热影响。实验组第一次 Epoch 切换时命中由 1280 降至 384，接下来两轮重新升至 1152 和 1280。第二次切换又回到 384。
- 两次候选分别于第 8 和 11 轮结束触发，第 9 和 12 轮采纳。回答输入减少 2038 Token，摘要占 1968 Token。12 轮内累计成本始终没有回收；暂时无法估计可归因的回收轮数。65%/30% 在本样本为硬预算留出了空间，长历史下两次回落目标受保留轮次和摘要预算约束，且预热区间较短。单一负载不足以证明阈值最优，本轮保留现有阈值。
- 新 Epoch 的真实请求仍带有最近三轮完整案例，摘要保留了历史日期冲突和“未批准”的否定事实。所有配对回答的来源和关键政策结论正确，未观察到业务必要信息丢失。实验只覆盖给定资料和问题，摘要的语义完整性仍需结合实际业务校验。

## 正式部署准备与回滚

隔离演练先启动 Schema 011 真实应用并生成一条合法旧会话，保留订单、Checkpoint、Store 与知识索引。停用旧应用后，用 `pg_dump` 自定义格式生成备份，`pg_restore --exit-on-error` 恢复到另一个库。备份 68,507 字节，SHA-256 为 `2b6734da635ac1db8412facfdb830a5296c76c54afdd2ae466380f26c0e12618`。对照索引、业务、会话及 Checkpoint 等数据的行数与内容摘要一致。迁移脚本第一次新增 `[12]`，再次执行返回 `[]`，旧迁移及数据摘要继续匹配。当前应用拒绝 012，临时接线候选在 012 下健康检查通过并完成上述业务链路。还原的 011 应用能继续查询同一订单，且没有升级分支新增的模拟退款。

正式切换需按以下顺序，在独立授权后执行。

1. 先停写并停止接入 Task、审批和后台维护，核对无未决审批或状态不明的退款写入。备份目标库、Checkpoint、Store、外部归档目录及部署配置，保存校验和并核对恢复副本。确认当前 Schema 011 迁移序列及校验和、PG 及扩展版本、业务和历史数据完整。演练只有一条旧测试会话，正式数据量和停写窗口须独立核对。
2. 使用单独的受控迁移角色和目标 DSN 运行 [迁移脚本](../../scripts/migrate.py)。检查只有 012 新增、事务完成，以及 `schema_migrations` 记录的 012 校验和；在未授权的情况下不对正式库运行命令。先核对 [冻结 Migration 012](../../migrations/012_history_frontier_and_fencing.sql) 中的前置关联检查结果。
3. 应用侧同时把 `EXPECTED_SCHEMA_VERSION` 设为 `12`。正常图与仅检查状态的 gate 图都改用 `FencedPostgresSaver`，通过 `open_fenced_checkpoint_pool(..., verify_setup=True)` 使用非 autocommit 池。为 `V7ContextRepository` 提供独立的 `dict_row` 运行池，为 Runtime 提供每实例唯一 `owner_instance_id`，池的生命周期覆盖 Runtime 自身。保留旧 Memory 切换门禁、业务池、权限检查及汇报入口。[Schema 门禁](../../app/infrastructure/postgres.py) · [应用工厂](../../app/main.py) · [Saver](../../app/infrastructure/fenced_checkpoint.py)
4. 运行角色与迁移角色分开。应用 `grant_runtime_least_privileges` 的表级权限后，另补启动用的 `schema_migrations`、`checkpoint_migrations`、`store_migrations` 只读权限，知识的 `knowledge_documents`、`knowledge_chunks`、`knowledge_index_state` 只读权限，以及 Store 日常所需的 `store` SELECT / INSERT / UPDATE / DELETE。知识导入及初始化使用各自独立角色。隔离演练已核对真实运行角色不能执行 public DDL、写知识表或删除历史 Anchor。审批控制面只在批准的演示环境验证。[权限函数](../../app/context/v7_repository.py) · [Store 启动](../../app/infrastructure/store.py)
5. 受控启动后先查 `/health` 的应用、DB、Checkpoint、Store 和知识就绪，再做订单续问、有来源的知识检索、模拟审批与恢复、Run 结果查询及重启验证。打开写入前明确对账和回滚责任。迁移事务失败时先复查 Schema 和校验和，再决定重试；应用故障且尚未开放写入时，使用已验证的 011 恢复副本与对应旧应用切回。已开放写入时先停写并保全 012，完成增量和副作用对账后才决定恢复路径。此次演练验证到停写备份的恢复，真实流量切回和 012 写入后的增量回放待独立验证。

## 回归与问题处理

- 真 PostgreSQL V7 门禁 **74 项通过**。覆盖 Schema 012 正常迁移与失败事务、旧世代和旧 token 拒绝、Checkpoint 并发与恢复窗口、Epoch 采纳、SSE、HITL、退款幂等、三 Specialist、V7-05 摘要截断和保留近期历史。
- 本地定向回归 **283 项通过**。覆盖 Prompt Profile、可信数据、缓存观测、历史与 Frontier、上下文预算和摘要、RAG 隔离、Order / Refund 及工具权限。
- 定向回归复现了已记录的 `test_memory_reader.py` 偏好断言漂移。修正后的用例检查独立可信 Human 消息和完整白名单投影，同时保留静态提示、订单金额、工具调用和 Tool Schema 的断言。未变更业务实现。[回归修正](../../tests/test_memory_reader.py)
- 非阻断项保留 Knowledge 选择节点的问题重复表示、V7-03 已记录的最小权限查重和锁观测精度 P3，以及 LangGraph 依赖的弃用提示。更长会话的压缩成本回收点以本报告实测范围为限。

## 本轮文件

- [整体工程验收](v7-final-acceptance-report.md)、[当前状态](../STATE.md)、[开发索引](../README.md)、[V7-05 交付](v7-05-context-compaction-result.md)。
- [偏好回归](../../tests/test_memory_reader.py) 修正旧断言。业务源码、冻结设计、正式配置和迁移保持原状。部署探针与候选接线只在临时工作区执行，隔离数据库使用一次性名称，不执行 Git Commit / Push。
