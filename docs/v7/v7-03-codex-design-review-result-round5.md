# V7-03 第五轮架构设计最终定稿独立复审报告（Codex CLI）

> **审查工具**：`codex-cli 0.175.0` | **模型**：`gpt-6.1-terra` | **推理等级**：`high` | **沙盒**：`read-only`  
> **审查基线**：`c088f51ceb1132f3d2c7110da966a6d384e0f893`  
> **审查日期**：2026-12-12

## 1. 总体裁决：**FAIL**

第五轮修订解决了第四轮报告中的多处具体设计缺口，但 **R4 P1-01 尚未完全关闭**：恢复矩阵假定 `ainvoke(None, config)` 消费 pending writes 后会停在指定检查点，已安装的 LangGraph 实现并不提供这一默认停顿。恢复执行可能继续经过屏障和后续业务节点，使对账器回到调用点时面对另一个 Intent 或更晚的 Checkpoint。

另有两个 P2 级协议缺口：pending writes 的节点归属尚未定义可执行的校验方法，以及 SSE 失败路径与现有 `_fail_uncertain` 的调用关系存在文字冲突。当前**未达到 V7-03 正式开发门禁**。

本次依据只读检查作出裁决；仓库 HEAD 为 `c088f51`。设计文档和第四轮报告均为工作区未跟踪文件，因此本次审查对象是工作区当前内容，而非该提交中已跟踪的文档。未修改文件或执行 Git 写操作。

## 2. 六项逐条审查结论

1. **两项 P1：一项未关闭，一项屏障设计方向成立但依赖恢复协议修正。**

   - **R4 P1-01 未关闭。** 第 5 节已明确禁止在匹配的 pending writes 存在时直接 `ABORTED`，状态 3、6 也要求保留 Intent；但状态 3 随后调用 `ainvoke(None, config)`，假定其完成 `aput` 后交回对账器执行 TX #2。见 [设计文档：状态 2–7](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:259)。实际 loop 会重新应用 pending writes 并继续调度后续任务，除非设置明确中断条件，见 [LangGraph `_loop.py:673`](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:673)。因此矩阵状态 3→4 及第 10 节时序没有被该调用保证。
   - **R4 P1-02 的正常执行路径得到针对性修正。** 新异步屏障位于条件路由之前，并要求 adoption 的 TX #2 完成后才进入下游，见 [设计文档：4.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:211)。现有运行时使用 `durability="sync"`，已安装 LangGraph 在下一轮前等待 checkpoint 写入，见 [agent_runtime.py:1323](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1323) 和 [LangGraph `main.py:3546`](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3546)。但恢复路径仍受上述 P1 影响，不能据此认定所有恢复情况下单活跃 Intent 冲突已经彻底消除。

2. **四项 P2：原始缺口大部分有明确修订，但不能全部判定完成闭合。**

   - **R4 P2-01：成功交付顺序已修订。** 文档要求 TX #2 成功后才发布成功 SSE，见 [设计文档：4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:235)。不过失败路径表述与现有代码存在冲突，见下方 P2-02。
   - **R4 P2-02：设计已列出父类关键写入行为。** `_DeltaSnapshot`、blob 和 checkpoint UPSERT，以及 `WRITES_IDX_MAP` 分支均与安装版本对应；同连接事务加 Lease 行锁也已写明。见 [设计文档：6.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:282)、[已安装 Saver：`aput`](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:258) 和 [`aput_writes`](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312)。这是设计约束，完整兼容性仍须通过实现和真实 PostgreSQL 验证。
   - **R4 P2-03：原报告指出的原子迁移空洞已补齐。** 设计要求同一事务写 Anchor 和带 `legacy_migrated=true` 的 Override，并在第 5 态处理旧快照无引用的情形，见 [设计文档：7.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:303) 和 [7.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:312)。事务失败、旧快照 ID 与 Root/Child 组合仍须实测。
   - **R4 P2-04：所列规则冲突已修正。** 两个角色对比向量均以 Human 开头、以 AI 结尾，拒绝表也覆盖此前的非法首条 AI，见 [设计文档：8.1–8.3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:329)。本次**未能独立复算**表内全部字节长度和摘要，因此不把文档中“实测可复算”的声明当作本次验证结果。

3. **P3-01 已修正。** 文档现在描述 `response_node` 读取 `final_answer` 并追加 AI 消息，Human 消息由初始状态创建；Supervisor 错误分支直接进入 `run_finish`。见 [设计文档：4.1](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:203)、[state.py:95](/D:/py/agent-project/agent/app/graph/state.py:95)、[response.py:8](/D:/py/agent-project/agent/app/graph/nodes/response.py:8) 和 [router.py:25](/D:/py/agent-project/agent/app/graph/router.py:25)。

4. **存在新的或未闭合的 P1/P2。** 详见下方问题清单；不能以修订声明替代恢复边界和归属校验的可执行定义。

5. **状态机、时序图与矩阵尚不完全一致。** 第 5 节状态 3 和第 10 节都把一次普通 `ainvoke(None)` 画成“仅消费 pending writes、落盘后返回”的步骤，实际图可能继续运行；第 4.4 节对 `_finalize` 的禁止表述也与其指定调用的 `_fail_uncertain` 的现有实现冲突。

6. **尚未达到开发门禁。** 正常路径的屏障和 Saver 设计与已检查的框架行为有对应依据，但恢复停止边界、pending writes 归属及失败交付契约尚未闭合，不能判定整体协议与当前 LangGraph 行为一致。

## 3. 问题清单

### P1-01：pending writes 恢复没有约束图在对账边界停止

**证据：** [设计文档：状态 3](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:261) 和 [恢复时序图](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:419) 要求 `ainvoke(None, config)` 完成目标 `aput` 后由调用方执行 TX #2；[LangGraph `_loop.py:673`](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:673) 则显示恢复会把 pending writes 重新应用到已完成任务并继续图调度。

**影响：** Supervisor 恢复可能进入 `confirm_adoption` 并继续执行 Specialist 和 `run_finish`；调用返回时原 adoption Intent 可能已经 Finalize，甚至已出现 completion Intent 或更晚 Checkpoint。对账器再按原状态 3→4 处理并不可靠，也不能证明不会提前发生后续业务动作。

**最小修复：** 明确并验证一个可执行的恢复停顿点，保证目标 checkpoint 落盘、TX #2 完成后才放行下游；或者将对应 Finalize 全部放进图内、重新定义对账器的返回状态。分别覆盖 Supervisor 与 `run_finish` 的 pending writes、二次崩溃和恢复重入。

### P2-01：Intent 与 pending writes 的节点归属校验缺少可执行映射

**证据：** [设计文档：2.2](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:93) 只保存 `source_node` 和 `base_checkpoint_id`，第 5 节要求检查写入及 frontier，但没有规定如何从 pending write 的 LangGraph **task ID** 证明其来自该节点，见 [设计文档：5.1](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:249)。已安装 Saver 的 `aput_writes` 接收的是 `task_id` 和 `task_path`，见 [aio.py:312](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312)。

**影响：** 相同 base 下有多个任务写入时，仅按通道和结果 hash 叠加不足以实现文档声称的节点归属验证；误分类会造成错误拒绝恢复或确认错误写入。

**最小修复：** 冻结从 checkpoint 的待执行任务元数据到 `(checkpoint_ns, task_id, source_node)` 的匹配规则，或在准备 Intent 时持久化可核验的任务标识；明确只应用匹配任务的有效写入，并覆盖其他任务及特殊写入混存的故障注入。

### P2-02：失败路径对 `_finalize` 的要求与现有实现冲突

**证据：** [设计文档：4.4](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:238) 要求 TX #2 失败时严禁调用 `_finalize(record)`，同时转入 `_fail_uncertain`；但当前 [_fail_uncertain](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1482) 自身调用 `_finalize`，以发布失败状态、错误和 done 并结束流。

**影响：** 按字面实现会与现有失败流关闭机制冲突，导致开发者无法从规范判断应禁止的是成功终态，还是所有终态发布。

**最小修复：** 明确“禁止以成功状态调用 `_finalize`”，允许 `_fail_uncertain` 将记录置为失败后调用现有终结逻辑；同时验证失败 SSE、流关闭、取消和 Lease 释放，以及成功结果回查的语义。

## 4. 实现期验证事项与门禁

修订上述问题后，还需要在正式门禁中验证：真实 PostgreSQL 上 Saver 的事务回滚与 fencing、两类节点在 `aput_writes`／`aput` 前后的崩溃及重复恢复、旧 Root/Child 快照迁移、TX #2 失败及断连时的 SSE 行为，以及表 A 九组向量的字节数和 SHA-256 独立复算。

这些验证不能代替当前 P1/P2 的设计闭合。**本轮裁决为 FAIL，不建议据此进入 V7-03 正式开发。**
