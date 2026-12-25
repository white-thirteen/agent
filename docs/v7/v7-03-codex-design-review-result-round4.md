# V7-03 第四轮架构设计收敛独立复审报告（Codex CLI）

> **审查工具**：`codex-cli 0.175.0` | **模型**：`gpt-6.1-terra` | **推理等级**：`high` | **沙盒**：`read-only`  
> **审查基线**：`c088f51ceb1132f3d2c7110da966a6d384e0f893`  
> **审查日期**：2026-12-12

## 总体裁决：**FAIL**

第四轮修订对 Anchor 多头和事务中间态的处理有实质改进，但恢复协议仍遗漏了 LangGraph 的 **pending writes 已提交、完整 Checkpoint 尚未推进**这一可达窗口；此外，设计没有落实 Supervisor 节点落盘后、下一节点执行前的可靠 Finalize 屏障。这两项会破坏 Intent 与历史提交的对应关系，属于 P1，未达到 V7-03 开发门禁。

本次只读核对确认 HEAD 为 `c088f51ceb1132f3d2c7110da966a6d384e0f893`。未修改项目文件、执行 Git 写操作或运行真实数据库故障注入；以下结论基于文档、当前源码、安装包源码及只读哈希复算。

## 11 项逐条结论

1. **Commit Intent 时机：部分成立，未闭合。** 正常终结路径上，`response_node` 先生成 AI 消息，`run_finish` 再更新该 Task 的公开消息状态，目标内容可以在 `run_finish` 内确定；但 Supervisor adoption 的落盘后屏障未定义可执行机制。并且 `response_node` 并不生成 HumanMessage，也不调用模型。见 [设计:209](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:209)、[response.py:8](/D:/py/agent-project/agent/app/graph/nodes/response.py:8)、[run_finish.py:30](/D:/py/agent-project/agent/app/graph/nodes/run_finish.py:30)。见 P1-02、P3-01。

2. **Anchor 更新原子性：方案成立，原第三轮 P1-01 的事务拆分问题已在设计层关闭。** 旧头更新、新头插入、关联状态更新和 Intent Finalize 被放入同一事务；这不能单独证明外围提交和恢复协议正确。见 [设计:214](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:214)。

3. **合法提交窗口：未覆盖全部可达断点。** 矩阵仅按完整 Checkpoint 的 frontier 区分 base 和 target，遗漏节点结果作为 pending writes 已持久化而 Checkpoint 尚为 base 的情况。见 [设计:235](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:235) 和 [Saver aput_writes](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312)。见 P1-01。

4. **Anchor 多头：约束与事务方案在正常受控写入下闭合。** 单头部分唯一索引约束同时存在的 `COMMITTED` 头，线性链索引限制同一父节点的多个后继；事务避免旧头与新头切换中间态对外可见。见 [设计:149](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:149)、[设计:219](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:219)。这是设计判断，尚无真实 PG 并发证据。

5. **Checkpoint fencing：技术方向可行，但尚不能认定覆盖已证明。** 安装版 `aput` 分别写 blob 和 checkpoint，`aput_writes` 另写 pending writes；受控子类确实需要在同一事务复现这些语义。安装版还会按 writes 类型选择 UPSERT 或 INSERT，设计表中的实现描述只点名 INSERT，直接照写可能改变恢复语义。`ContextVar` 可避免 `next_config` 只保留固定字段的问题，但跨 root、child、恢复和后台任务的实际传播仍需实现验证。见 [Saver:265](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:265)、[Saver:285](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:285)、[Saver:328](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:328)、[设计:259](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:259)。见 P2-02。

6. **Lease 过期后的旧实例：边界声明基本合理，实际保护待验证。** 设计要求同库写入在同一事务锁 Lease，并承认文件和外部 LLM 不受 PG 事务约束；能否覆盖所有实际副作用入口，仍需逐入口实现与故障注入证明。见 [设计:265](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:265)。

7. **Root / Child Override：有明确改进，但尚未完全闭合。** 六态表明确了 child 独有引用和引用冲突；旧状态迁移生成 `CHECKPOINT_BOUND` 而原快照没有新 ID，与该表没有明确衔接。见 [设计:292](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:292)、[设计:345](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:345)。见 P2-03。

8. **模型至少一次语义：表述已改善。** 设计区分调用、持久计数、Checkpoint 等概念，并明确 `before_attempt` 的持久预留有条件；不再声称复用 Override 能消除业务模型重放。见 [设计:280](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:280)、[run_scope.py:127](/D:/py/agent-project/agent/app/runtime/run_scope.py:127)。

9. **Frontier 确定性：规则比第三轮完整，但向量契约仍有不一致。** 我对文档中七条直接列出完整 JSON 的向量逐字做了 UTF-8 SHA-256 复算，均与文档一致；V6 引用 V1，V8 是拒绝集合而非 JSON/SHA-256 向量。V3 又违反同节要求的组首必须为 Human 的规则。见 [设计:310](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:310)、[设计:323](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:323)。见 P2-04。

10. **旧 Checkpoint：分类优先级明确，但迁移后恢复契约未闭合。** 优先级 1 规定建立正式 Override，却未说明旧 root/child 无引用时如何进入六态表，且建锚与迁移之间的崩溃恢复也未规定。见 [设计:341](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:341)。见 P2-03。

11. **V7-02 / V6 契约：文档层面未发现直接冲突。** 设计保留四重应用层指纹，将 `history_frontier_hash` 定义为独立观测字段，并保留 `TrustedContext` 和 V6 `retrieval_observation` 的边界。见 [设计:12](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:12)、[设计:333](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:333)。这不等于已经完成集成回归。

## 问题清单

### P1-01：恢复矩阵遗漏 pending writes 已提交窗口

**证据：** 设计把“完整 Checkpoint 仍等于 base”直接判为 Intent 可 `ABORTED`，见 [设计:238](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:238)。安装版 Saver 单独持久化节点中间写入，见 [AsyncPostgresSaver.aput_writes](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312)。

**缺陷及影响：** 节点已执行 PREPARE 并返回，其更新可能已经作为 pending writes 落盘，而完整 Checkpoint 仍是 base。按现矩阵中止 Intent 后，恢复时框架可能复用已持久化节点写入，而不重新执行节点内 PREPARE，进而出现目标历史被提交却没有活跃 Intent 的状态。

**最小修复：** 将 pending writes 纳入 Intent 绑定和恢复协议；明确识别关联节点写入、恢复时保留或重建有效 Intent、以及何时可以安全 ABORT。补充 `aput_writes` 前后、`aput` 前后的真实崩溃注入，覆盖 adoption 和 completion。

### P1-02：Supervisor adoption 缺少可执行的 Finalize 屏障

**证据：** [设计:209](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:209) 要求 Supervisor Checkpoint 落盘后、进入下一节点前 Finalize，但只写“进入 `route_node` 之前（或节点完成回调中）”。实际条件路由是普通函数，见 [router.py:25](/D:/py/agent-project/agent/app/graph/router.py:25)；现有 `_confirm_context` 位于整个 `ainvoke` 完成后的 `finally`，见 [agent_runtime.py:1378](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1378)。

**缺陷及影响：** 设计没有确定可等待的落盘后钩子或图节点，也没有定义失败时如何阻止后续执行。仅指定 `durability="sync"` 保证写入时序，不会自动执行外部 TX #2。后续节点可继续执行，最终 completion 又需要另一个活跃 Intent，与单活跃 Intent 约束冲突。

**最小修复：** 冻结具体可等待的图内屏障或等价执行机制：确认 Supervisor Checkpoint 已提交、完成 TX #2 后才允许分派；定义失败与重启路径，并验证 adoption 后立即崩溃及紧接任务终结。

### P2-01：最终 SSE 可以早于 Anchor Finalize

**证据：** 当前运行时先调用 `_finalize(record)`，随后才进入 `finally` 调用 `_confirm_context`；后者异常只记录 warning。见 [agent_runtime.py:1363](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1363)、[agent_runtime.py:1378](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1378)。设计同时将 `_confirm_context` 指为 completion Finalize，见 [设计:211](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:211)。

**缺陷及影响：** Checkpoint 已落盘不等于 Anchor 和 Intent 已确认。若沿用现有位置，客户端可先收到完成事件，随后 TX #2 失败；设计没有明确这个可达交付状态。

**最小修复：** 明确将终结 TX #2 移到最终完成事件之前并规定失败处理；或者明确允许先交付并定义可观察的待确认状态及恢复保证。

### P2-02：Saver 重写未完整冻结已安装版本的写入语义

**证据：** 设计方案表描述执行 `INSERT_CHECKPOINT_WRITES_SQL`，见 [设计:259](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:259)；实际安装版根据 channel 选择 `UPSERT_CHECKPOINT_WRITES_SQL` 或 `INSERT_CHECKPOINT_WRITES_SQL`，见 [Saver:328](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:328)。

**缺陷及影响：** 按表中描述实现会改变特殊写入的覆盖语义，可能影响 pending writes 和恢复。仅列出 SQL 名称也不足以锁定 blob、序列化、metadata 与返回 config 等父类行为。

**最小修复：** 要求逐项保留当前安装版 `aput` / `aput_writes` 的全部行为，只在同连接事务内增加 Lease 锁与校验；对特殊 channel、重复写入、root/child 和中断恢复做真实 PG 定向验证。

### P2-03：旧 Override 迁移与六态恢复表之间存在缺口

**证据：** 旧在线压缩迁移直接建立 `CHECKPOINT_BOUND`，见 [设计:345](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:345)；而 root/child 均无 ID 的表项只处理 DB 中 `PREPARED` 的 Override，见 [设计:297](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:297)。

**缺陷及影响：** 旧 Checkpoint 原本不含新增的 `active_override_id`，迁移完成后自然可出现 root/child 均无新 ID、DB 为 `CHECKPOINT_BOUND` 的状态。若建 Anchor 后、迁移 Override 前崩溃，下一次又可能因已有 Anchor 而跳过旧状态分类。

**最小修复：** 定义可恢复、幂等的迁移标记和事务边界，明确 DB 已绑定但旧快照无引用时的权威选择与下一次写入绑定规则；覆盖迁移各提交点崩溃。

### P2-04：Frontier 向量与输入合法性规则冲突

**证据：** 分组要求每组以 Human 开头，见 [设计:314](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:314)；`V3_diff_role` 的首消息却为 AI，且给出成功哈希，见 [设计:326](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:326)。V6 引用 V1，V8 是一组异常描述，见 [设计:329](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:329)。

**缺陷及影响：** 独立实现者无法判断 V3 应被拒绝还是参与哈希；“九组完整 JSON/SHA-256”也与实际向量类型不符，容易产生不兼容的验收实现。

**最小修复：** 区分合法输入向量与拒绝向量；将 V3 改为符合分组规则的角色变化案例，或明确它只测试底层编码器而不经过历史校验；逐项列明规范化输入、预期 JSON、哈希或预期异常。

### P3-01：`response_node` 职责描述不准确

**证据：** [设计:211](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:211) 称该节点完成模型回复并写入 Human 与 AI；实际该节点只读取已有 `final_answer` 并写入 AI，见 [response.py:8](/D:/py/agent-project/agent/app/graph/nodes/response.py:8)，Human 初始化见 [state.py:95](/D:/py/agent-project/agent/app/graph/state.py:95)。

**最小修复：** 按实际写入方与调用顺序改写时序说明，并注明错误分支可直接路由至 `run_finish`，见 [router.py:25](/D:/py/agent-project/agent/app/graph/router.py:25)。

## 剩余风险与开发门禁

**尚未达到开发门禁。** 至少需要先修订 P1/P2 对应协议，再对修订结果复审。尤其是 pending writes、adoption 屏障、旧状态迁移及 Lease 竞争，最终都需要在指定版本的真实 PostgreSQL 与已安装 LangGraph 上验证；当前源码审查不能替代这些运行证据。
