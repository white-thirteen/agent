# V7-03 第六轮最终收敛独立复审报告（Codex CLI）

> **审查工具**：`codex-cli 0.175.0` | **模型**：`gpt-6.1-terra` | **推理等级**：`high` | **沙盒**：`read-only`  
> **审查基线**：`c088f51ceb1132f3d2c7110da966a6d384e0f893`  
> **审查日期**：2026-12-12

## 1. 总体裁决：**FAIL**

第六轮修订明确了第五轮提出的三个缺口，但尚不能认定全部关闭。最严重的问题是：设计要求以 `ainvoke(None, config, ...)` 重放 pending writes，却没有约束 `config` 不能携带显式 `checkpoint_id`。已安装的 LangGraph 会将这种调用视为时间旅行，重新执行节点，而非恢复其已完成写入。

此外，设计承诺客户端在 Runtime 崩溃后通过状态接口回查终态，但现有按 `run_id` 查询的记录只在进程内，设计也没有规定持久化或重建该查询结果的实现。

本次为只读静态复审：HEAD 为 `c088f51ceb1132f3d2c7110da966a6d384e0f893`；设计稿和第五轮报告均为工作区未跟踪文件。未修改文件，也未执行故障注入或运行时验证。

## 2. 八项逐条审查结论

1. **第五轮 P1-01：未关闭。**  
   [设计第 5.3 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:271)使用了受支持的 `interrupt_after` 与 `durability` 参数，也描述了 `aput` 前再次崩溃及 `aput` 后崩溃的分支。但 `config` 的内容未冻结：若传入含 `checkpoint_id` 的已保存配置，已安装 LangGraph 将 `None` 输入视为时间旅行，令 `is_replaying=True`，从而不重放已完成写入，见 [_loop.py:960](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:960) 和 [_loop.py:830](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:830)。因此“节点不重跑、零副作用”的保证目前不成立。

2. **第五轮 P2-01：部分关闭，仍需补全安全条件。**  
   [设计第 5.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:255)已规定 Root namespace、base ID、任务表、节点名和路径的映射；这比第五轮可执行得多。但它允许忽略其他任务的非 Frontier 写入，未要求同一 superstep 中其他任务均已完成或不存在。LangGraph 会在 `after_tick` 之前运行所有没有已恢复写入的任务，见 [main.py:3525](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3525)。因此仅验证目标 `tid` 无法独立保证停顿之前没有其他节点或副作用执行。

3. **第五轮 P2-02：原文字冲突已关闭；六类场景尚不能全部成立。**  
   [设计第 4.4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:235)正确区分了成功态终结和 `_fail_uncertain` 的失败态终结，符合现有 [_fail_uncertain 与 `_finalize`](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1482) 的调用关系。但其中崩溃后回查权威终态的承诺缺少持久化或重建方案，见下方 P2-02。

4. **引入新的 P1 / P2：有。**  
   本轮发现恢复配置导致节点重跑的 P1，以及恢复任务集合和崩溃后状态回查的 P2。详见问题清单。

5. **恢复协议与已安装 LangGraph：部分符合，尚不充分。**  
   `tick()` 会尝试重放已完成写入，`after_tick()` 随后应用写入并检查 `interrupt_after`，见 [_loop.py:674](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:674) 和 [_loop.py:726](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:726)。但是否重放取决于调用配置；中断还取决于 `should_interrupt` 的版本变化条件，见 [_algo.py:157](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_algo.py:157)。设计不应仅凭调用签名将其表述为无条件保证。

6. **Root / Child Graph 恢复边界：意图基本一致，仍须验证。**  
   [设计第 5.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:257)将 Commit Intent 限于 Root；[第 7.3 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:322)另行定义 Child Override 的恢复权威。没有发现两处直接互相授权 Child 写 Root Intent，但实际嵌套恢复、配置传播及两套矩阵交叉情况尚无运行证据。

7. **SSE 成功与失败语义：基本区分正确，回查语义有缺口。**  
   TX #2 失败时先置 `FAILED` 再发失败事件，与现有终结逻辑一致；重启后按原 `run_id` 查询终态则不能从现有实现推出，见 [agent_runtime.py:1617](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1617)。

8. **第 1～14 节一致性与开发门禁：未通过。**  
   [第 5.1 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:253)和[第 14 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:498)声称恢复停顿及第五轮问题已关闭，但该结论依赖目前未规定的调用配置和任务集合条件；第 4.4 节的崩溃回查承诺也缺少落地契约。尚未达到正式开发门禁。

## 3. 问题清单

### P1-01：受控恢复未排除显式 Checkpoint 配置，可能重跑已完成节点

**证据：** [设计第 5.3 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:271)仅写 `config`，而 [5.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:257)又使用带 checkpoint 标识的 `saved.config`。已安装实现中，显式 ID 加 `None` 输入可进入时间旅行路径，使 `is_replaying=True`；此时 `_reapplies_pending_writes` 为假，任务可能重新执行。见 [_loop.py:417](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:417)、[_loop.py:960](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:960)、[_loop.py:830](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:830)。

**最小修复：** 明确受控恢复必须使用指向线程最新 Root checkpoint、且不含显式 `checkpoint_id`、重放状态及相关 checkpoint map 的配置；在 Lease 下读取并确认最新 checkpoint 仍为 `base_checkpoint_id` 后调用。为显式 ID、最新头变化和重复崩溃增加故障注入验收，确认节点及 TX #1 不重跑。

### P2-01：未验证同一 Superstep 的其他待执行任务

**证据：** [设计第 5.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:260)只要求目标任务唯一，允许忽略其他任务的非 Frontier 写入；[LangGraph 调度循环](/D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/main.py:3525)会先运行所有 `not t.writes` 的任务，再调用 `after_tick()` 检查中断。因而即使目标任务的写入可重放，另一个未完成任务仍可能先执行。

**最小修复：** 冻结并验证目标 superstep 的完整任务集合：最简单的契约是仅允许目标 Root pull 任务存在；否则必须证明其余任务均已完成且重放安全。遇到未知、未完成或不满足约束的任务时拒绝自动恢复。

### P2-02：崩溃后按 Run 查询终态的承诺缺少实现契约

**证据：** [设计第 4.4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:241)要求客户端断开或 Runtime 崩溃后回查权威终态；现有 `get_run` 仅通过进程内 `_records` 查找，缺失时返回 `run_not_found`，见 [agent_runtime.py:103](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:103) 和 [agent_runtime.py:1617](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1617)。`get_state` 虽能读取 checkpoint，却是会话当前 Task 视图，不能自动等同于原 Run 的终态查询。

**最小修复：** 明确持久化原 Run 终态，或定义经身份与 `run_id` 校验、从持久化事实重建原 Run 结果的查询契约；同时定义 TX #2 失败后曾向客户端发送 `FAILED`、随后对账成功时的查询结果及其语义。

**P3：** 本次没有列出独立的 P3 问题。

## 4. 实现期验证与门禁

修订上述问题后，应在已安装版本和真实持久化 Saver 上，以故障注入验证：`aput_writes` 后崩溃、受控重放中再次崩溃、`aput` 后及 TX #2 前崩溃；检查节点调用次数、实际数据库副作用、最终 checkpoint 和 Anchor。还应覆盖显式 checkpoint 配置、同 superstep 未完成任务、Root/Child 恢复，以及失败 SSE 后重启和回查。

**目前未达到 V7-03 正式开发门禁。** 需要先修订并重新复审，不能依据现有文档中的“全部关闭”结论进入正式开发。
