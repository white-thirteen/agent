# V7-03 第九轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **Session ID**：`01a26dc7-6a85-7e73-8997-21f7a40f49d3`
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round9.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

# V7-03 第九轮架构设计独立只读审查报告

## 1. 总体结论

**FAIL：P1 0 项，P2 5 项，P3 0 项。**

第九轮对多 Commit、Adoption 后失败状态和 SSE 命名作了实质补充，但仍有阻断设计冻结的问题：规范编码对 `StrEnum` 的判定顺序及 NFC 键冲突未定义，消息摘要未覆盖完整消息对象；Adoption 后崩溃遇到待审批 interrupt 时，旧 Run 的持久化收敛不完整；SSE 的 `NOT_ATTEMPTED` 在发布后崩溃窗口可能错误地表示确定事实。

本次审查严格只读；未修改文件，未执行 Git 写操作或数据库操作。已使用项目 `.venv` 的 `JsonPlusSerializer` 对 `TaskStatus`、`RemoveMessage`、`HumanMessage`、`AIMessage` 和带时区 `datetime` 做进程内往返检查，观察到类型保留。**没有实现设计中的摘要编码器，也没有执行真实 PostgreSQL Saver 往返或故障注入**；因此不能将对象类型保留等同于完整摘要协议已验证。

## 2. 第八轮问题关闭核验

| 问题 | 判定 | 依据 |
|---|---|---|
| R8-01：输出摘要与写入完整性 | **未关闭** | [设计:404](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:404>) 增加类型协议和通道检查；但 `StrEnum` 判定、NFC 键碰撞、消息字段覆盖仍有缺口。图边值与 [LangGraph state.py:1551](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/graph/state.py:1551>) 一致。见 R9-01～03。 |
| R8-02：Adoption 后崩溃恢复 | **部分关闭** | [设计:443](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:443>) 拆出 5a，普通无 interrupt 路径已有旧 Run 收敛方案；待审批 interrupt 分支未明确旧 Run 的持久化收敛。见 R9-04。 |
| R8-03：已提交 Adoption 与失败状态 | **关闭原问题** | [设计:232](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:232>) 分离提交槽位；[设计:304](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:304>)～306 规定挂起和失败时保留 Adoption，`FAILED / COMMITTED` 有映射。仍须在实施阶段验证事务及查询。 |
| R8-04：SSE 可观测边界 | **部分关闭** | [设计:280](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:280>) 明确不声称客户端收到；但 [设计:359](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:359>) 允许发布后仍显示 `NOT_ATTEMPTED`，该状态语义不可靠。见 R9-05。现有 [subscription.py:18](</D:/py/agent-project/agent/app/streaming/subscription.py:18>) 不返回入队结果。 |

## 3. 十二项核查逐项评审

1. **规范序列化：未通过。** [设计:405](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:405>) 规定 JSON 格式、NFC、UTC 微秒、容器归一化和未知类型拒绝；但 `str` 与 `StrEnum` 的匹配优先级未冻结，NFC 后相同的字典键也未规定拒绝或处理规则。详见 R9-01、R9-02。

2. **对象往返与摘要：尚未证明。** 已安装的 [jsonplus.py:330](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/serde/jsonplus.py:330>) 通过 Pydantic model 序列化，[:424](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/serde/jsonplus.py:424>) 和 [:494](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/serde/jsonplus.py:494>) 分别处理 `datetime`、`Enum`。本次内存检查证明上述五种样本往返后类型保留；未独立执行 `RouteDecision`、`PendingTask` 的摘要往返验证。设计的消息字段投影还存在 R9-03，因此不能认定完整输出摘要一致且完整。

3. **通道重复、顺序和边值：设计基本成立。** [设计:421](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:421>)、[:431](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:431>) 要求单通道、非负 `idx` 连续和边值为 `None`。已安装 [state.py:1551](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/graph/state.py:1551>) 对非 `END` 边写 `branch:to:<node>`，对 `END` 不添加该边写入；[aio.py:312](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py:312>) 和 [postgres/base.py:819](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/postgres/base.py:819>) 显示写入和索引路径。当前图尚未安装设计中的 `confirm_adoption` 边，见 [builder.py:38](</D:/py/agent-project/agent/app/graph/builder.py:38>)；结论仅针对计划图。

4. **Adoption 提交后崩溃：部分闭环。** [设计:441](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:441>)～444 区分 pending writes、已落 checkpoint、5a 和 5b；无审批分支规定保留 Adoption 并将旧 Run 置为 `FAILED / COMMITTED`。已安装 [_loop.py:725](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/pregel/_loop.py:725>)～773 显示先应用写入、安排 checkpoint，再检查 `interrupt_after`。待审批分支仍有 R9-04；真实恢复与再次崩溃幂等性尚待实现验证。

5. **Run、Task、Thread：原则区分清楚，审批分支未闭环。** [设计:443](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:443>) 指定旧 `run_id`、新 `run_id` 与审批恢复保留原 `task_id`；[contracts.py:32](</D:/py/agent-project/agent/app/graph/contracts.py:32>) 将 `workflow_id` 约束为 `task_id` 同值。Lease/Fencing 属计划实现，不能据此认定实际防双写已成立；审批分支的旧 Run 状态见 R9-04。

6. **多 Commit：表达基本清楚。** [设计:116](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:116>)、[:119](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:119>) 分别约束活跃 Intent 和按 Run 查询；[:232](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:232>)～237 分离 Adoption、Completion 和 active 槽位。普通索引本身不保证每种 Commit 至多一条，实施时需落实设计所述状态约束。

7. **`FAILED / COMMITTED`：设计映射已补齐。** [设计:272](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:272>)、[:306](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:306>) 指定保留 Adoption、实际错误和用量，并映射到失败的 `RunView`；现有字段见 [models.py:50](</D:/py/agent-project/agent/app/runtime/models.py:50>)。尚无已实现持久化可验证。

8. **已提交事实覆盖：主要路径已保护。** [设计:298](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:298>)、[:301](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:301>)、[:304](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:304>)～306 规定 Completion TX #1、Abort、挂起和失败保留 `adoption_*`。拒绝自动恢复场景应在实现和独立 QA 中验证字段未被覆盖。

9. **SSE 可观测边界：未完全通过。** “入队不等于客户端收到”的修订正确。现有 [subscription.py:18](</D:/py/agent-project/agent/app/streaming/subscription.py:18>) 在关闭或队满时也返回 `None`，[agent_runtime.py:1538](</D:/py/agent-project/agent/app/runtime/agent_runtime.py:1538>) 不获取入队结果；实现必须增加明确的服务端结果反馈。崩溃状态的歧义见 R9-05。

10. **既有设计与契约：无法全面确认无回归。** [设计:18](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:18>) 和 [:470](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:470>) 保留 Canonical Context 与 Fencing 意图；[STATE.md](</D:/py/agent-project/agent/docs/STATE.md>) 记录 V7-02 冻结状态。本次未逐条完成 V6/V7-02 全部执行链和真实 PG 兼容验证，不能给出全面通过结论。

11. **新 P1/P2：存在。** 见下列五项 P2；本次未发现 P1。

12. **编码门禁：未达到。** 存在影响完整性证明、审批恢复或持久化状态可信度的未关闭 P2，不能冻结设计进入正式实施。

## 4. 新发现问题清单

### R9-01｜P2：`StrEnum` 与 `str` 的编码分支存在歧义

**证据与根因：** [设计:411](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:411>) 先列 `str`，[:412](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:412>) 再列 `Enum / StrEnum`，却只显式规定 `bool` 先于 `int`。[models.py:30](</D:/py/agent-project/agent/app/runtime/models.py:30>) 的 `TaskStatus` 是 `StrEnum`，[run_finish.py:37](</D:/py/agent-project/agent/app/graph/nodes/run_finish.py:37>) 将其作为写入值。按常见 `isinstance` 顺序实现时，它可能被编码为普通字符串，也可能被编码为带类名的枚举。

**最小修复：** 明确 `Enum` 必须先于其基础类型匹配，并冻结精确类型判定顺序；增加 `TaskStatus` 与同值普通字符串的规范字节及真实 Serializer 往返测试。

### R9-02｜P2：NFC 规范化后的字典键碰撞未定义

**证据与根因：** [设计:415](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:415>) 要求键 NFC 化后排序，却未定义两个不同原始键规范化为同一键时的行为。[contracts.py:54](</D:/py/agent-project/agent/app/graph/contracts.py:54>) 和 [:80](</D:/py/agent-project/agent/app/graph/contracts.py:80>) 允许字符串键 JSON 字典。相同规范键的相对顺序可能依赖原字典插入顺序，破坏确定性。

**最小修复：** 规范化后检测重复键并 fail-closed；通道名也明确在规范化后检测重复与排序。加入组合字符碰撞和不同插入顺序测试。

### R9-03｜P2：消息编码投影不足以证明完整输出相等

**证据与根因：** [设计:417](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:417>) 对 `HumanMessage`、`AIMessage` 只编码列出的部分字段；它们是 Pydantic 消息对象，经 [jsonplus.py:330](</D:/py/agent-project/agent/.venv/Lib/site-packages/langgraph/checkpoint/serde/jsonplus.py:330>) 使用 `model_dump()` 保存。未纳入投影的消息字段发生变化时，完整对象可以不同而摘要相同；这与 [设计:432](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:432>) 对全序列完整性证明的目的不一致。[run_finish.py:43](</D:/py/agent-project/agent/app/graph/nodes/run_finish.py:43>) 的 `context_history` 可包含消息。

**最小修复：** 为受支持消息类型冻结完整、经 Serializer 往返稳定的字段集合；或者严格限制并验证其余字段均为指定默认值。以非默认消息字段及往返后的摘要差异建立测试。

### R9-04｜P2：Adoption 后崩溃且存在合法审批 interrupt 时，旧 Run 未明确收敛

**证据与根因：** [设计:443](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:443>) 的 5a 对“存在合法待审批 HITL interrupt”只要求保留审批契约并在审批后新建 Run；明确将 `old_run_id` 收敛为失败的动作写在“否则”分支。若崩溃发生在 interrupt 已持久化但旧 Run 的挂起 outcome 尚未落盘时，旧 Run 可能仍为 `RUNNING / COMMITTED`，新 Run 已可恢复，旧 Run 查询结果缺少确定转换。现有审批暂停还需核验真实 child interrupt 和关联，见 [agent_runtime.py:1409](</D:/py/agent-project/agent/app/runtime/agent_runtime.py:1409>)。

**最小修复：** 冻结该窗口的判定顺序、原 Task/审批绑定验证及旧 Run 的事务性终态或挂起态转换；明确新 Run 创建条件、Lease 接管与重复崩溃幂等规则，并覆盖绑定前后两个崩溃点。

### R9-05｜P2：`NOT_ATTEMPTED` 在发布后崩溃时可能变成错误断言

**证据与根因：** [设计:228](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:228>) 以 `NOT_ATTEMPTED` 为默认值，而 [设计:359](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:359>) 允许发布后、记录前崩溃仍保留该值。此时 DB 无法区分“确未尝试”与“已入队但未记录”，与 [设计:281](</D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:281>) 对状态的字面区分冲突。

**最小修复：** 在可能发布前先持久化保守的 `UNKNOWN` 或“可能已尝试”状态；只有能证明尚未进入发布窗口时才保留 `NOT_ATTEMPTED`。明确状态写入失败与崩溃的查询投影，并为入队成功提供明确返回值。

## 5. 最终进入编码实施门禁判定

**未达到冻结并进入 V7-03 编码阶段的条件。**

应先修订 R9-01～R9-05，再进行独立只读复审。设计通过后，仍需在编码阶段以真实 PostgreSQL、已安装 LangGraph 和故障注入验证 Saver 同事务 fencing、规范摘要往返、待审批恢复及多次崩溃幂等性；本报告不将计划行为视为已实现行为。
