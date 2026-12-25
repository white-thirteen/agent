# V7-03 第三轮架构设计定稿独立复审报告（Codex CLI）

> **审查工具**：`codex-cli 0.175.0` | **模型**：`gpt-6.1-terra` | **推理等级**：`high` | **沙盒**：`read-only`  
> **审查基线**：`c088f51ceb1132f3d2c7110da966a6d384e0f893`  
> **审查日期**：2026-12-12

## 总体裁决：FAIL

**V7-03 尚未达到开发门禁。** 本轮发现 3 项 P1 和 4 项 P2。主要阻塞是：提交协议没有覆盖 Anchor 与 Intent 分步写入之间的真实崩溃窗口；正常时序要求在模型生成结果前确定包含该结果的目标哈希；跨实例 fencing 与模型用量持久化的覆盖范围也尚未闭合。

本次核对的仓库 `HEAD` 为 `c088f51ceb1132f3d2c7110da966a6d384e0f893`。待审设计文档在当前工作区中是**未跟踪文件**，因此本次审查对象是该文件的当前内容及 `c088f51` 基线源码，而不是该提交中已归档的设计。审查采用只读检查，并读取了当前 `.venv` 中安装的 `AsyncPostgresSaver` 方法实现；没有运行数据库故障注入或集成测试。

## 10 项逐条审查结论

1. **Commit Intent 闭环：不通过。**  
   [设计第 4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:237)依次要求更新 `CHECKPOINT_COMMITTED`、插入新 Anchor 并替换旧 Anchor、更新 `ANCHOR_ADVANCED`，但没有规定这些数据库更新处于同一事务。[九态矩阵](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:254)没有覆盖“Anchor 已推进、Intent 仍为 `CHECKPOINT_COMMITTED`”等合法断点。另见 P1-01、P1-02。

2. **合法提交窗口：部分覆盖，尚不能判定整体安全。**  
   对“Checkpoint 为 target、Revision 为 `PUBLISHED`/`APPLIED`、Anchor 为 base”，[矩阵第 3 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:258)明确要求验证后正向补齐，这是正确方向。当前 `_confirm_context` 也接受这两种 Revision 状态，见 [agent_runtime.py:900](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:900)。但相邻事务断点未定义、提交时序自身矛盾，不能据此认定恢复闭环已成立。

3. **真实漂移检测：原则覆盖，执行闭环不足。**  
   [矩阵第 6～9 行](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:261)规定拒绝无 Intent 不一致、非 base/target、Checkpoint 回退及父链断裂，并禁止覆盖旧 Anchor；这些原则明确。但合法提交中间态遗漏会造成误拒绝，且父链验证需明确检查当前有效头和完整链。Frontier 只覆盖指定公开历史字段，不证明 Checkpoint 其他状态没有回退。

4. **Fencing 写入边界：不通过。**  
   当前 Saver 使用独立的 `autocommit=True` 连接池，见 [checkpoint.py:47](/D:/py/agent-project/agent/app/infrastructure/checkpoint.py:47)。设计要求同连接、同事务锁 Lease 并写 Saver SQL，方向可行，但不能简单在外层持锁后调用原池化 Saver：实测读取的已安装实现中，`aput`/`aput_writes` 经 `_cursor` 自行获取连接，`aput` 返回的 `next_config` 只含 thread、namespace、checkpoint ID，未保留额外 token。设计还只要求副作用入口校验，存在检查后接管的竞态，见 [设计第 6.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:285)。详见 P1-03。

5. **Override 跨 Run 恢复：方向正确，仍有缺口。**  
   [局部唯一索引](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:174)排除 `DISCARDED`，配合 generation 唯一约束，可以解决该代废弃后重建时的索引冲突。设计也明确了 `continue`/`resume` 按 Task 查找、根图与子图传递 ID，见 [设计第 7 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:305)。但子图中断时 root 和 child 哪个 Checkpoint 是权威引用、`PREPARED` 恢复后何时绑定及发布并未完整规定；现有恢复确实会单独读取 child 状态，见 [agent_runtime.py:1268](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1268)。见 P2-02。

6. **模型调用和副作用重复：不通过。**  
   复用 `PREPARED` Override 可避免重复压缩，但**不能避免已发出的业务模型调用在节点重放时再次发生**。[设计第 7.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:316)声称 `before_attempt` 已将用量持久化；实际 [run_scope.py:127](/D:/py/agent-project/agent/app/runtime/run_scope.py:127) 仅在存在 `selection_reservation` 时预留，不能直接证明所有模型调用均持久计数。副作用还受 P1-03 的事务竞态影响。

7. **Anchor 防分叉：有基础，但不能单凭现有文字认定闭合。**  
   [Anchor 主键、父引用及每个父节点唯一子节点索引](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:118)，结合正确实现的 Lease 行锁和原子 CAS，可以限制并发分叉。然而规范未明确 Anchor 状态变更与 Intent 状态的事务原子性，也未把“唯一当前 COMMITTED 头、目标 revision 与父节点的关系、恢复时校验完整链”冻结为完整事务条件。见 P1-01。

8. **Frontier 确定性序列化：尚未完全冻结。**  
   [设计第 8 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:329)明确文本消息范围、NFC、JSON 参数及拒绝条件，已比仅使用 `str(content)` 更严格。但 `V5_nfc` 只给出两个字符串而没有完整载荷，不能从文档独立复算该测试向量；二维 `interactions` 如何从现有消息和 metadata 确定分组、空 interaction 与重复 ID 如何处理也未完整冻结。见 P2-03。

9. **旧 Checkpoint 兼容：可信起点声明准确，第三类恢复路径不足。**  
   [设计第 9 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:377)明确 `Anchor 1` 只能证明建锚时刻起的基线，这一限制准确。现有 [_verify_bound_history](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1033) 确实会验证摘要正文、归档读取和覆盖 ID；`_confirm_context` 校验 Revision 与热消息，见 [agent_runtime.py:900](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:900)。但第三类要求“只读兼容回放直至任务终结”，未说明如何与需要写 Checkpoint、审批和业务状态的实际恢复共存。见 P2-04。

10. **V7-02/V6 契约及内部一致性：不能通过。**  
    设计保留 `TrustedContext`、`NodePromptProfile.history_scope` 与四重指纹的意图，见 [设计第 8.4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:367)、[profiles.py:158](/D:/py/agent-project/agent/app/context/profiles.py:158)、[builder.py:88](/D:/py/agent-project/agent/app/context/builder.py:88)。但正常时序写成“计算**五重指纹**”，与四重指纹加独立观测字段的规定冲突，见 [设计第 10 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:404)。此外提交时序、旧状态恢复和用量声明存在上述实质冲突。

## 问题清单与最小修复建议

### P1-01：Anchor 推进与 Intent 状态之间存在未覆盖的合法崩溃窗口

**证据：**[设计第 4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:237)、[第 5 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:254)。

例如，新 Anchor 已插入、旧 Anchor 已变更，但进程在写 `ANCHOR_ADVANCED` 前崩溃，恢复时可能看到 `Checkpoint=target / Anchor=target / Intent=CHECKPOINT_COMMITTED`；矩阵没有定义此状态。若插入和旧 Anchor 标记也分别提交，还可能出现多个 `COMMITTED` 或无有效头。协议尚未规定事务边界，因此不能假设这些状态不可能发生。

**最小修复：**在同一个受 Lease 行锁保护的 PG 事务中，原子执行验证旧头、插入新 Anchor、替换旧头及推进 Intent 至 `ANCHOR_ADVANCED`；为唯一有效头增加数据库约束或明确等价的锁与 CAS。补充逐语句故障注入和恢复矩阵，包括每个事务提交前后、Finalize 各步的状态。

### P1-02：正常时序在模型生成结果前要求确定目标历史哈希

**证据：**[设计第 4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:233)要求预先计算 target；[第 10 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:400)把 `PREPARE` 排在模型调用前；[第 8 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:349)又将消息内容纳入哈希。现有图节点通过 Gateway 获得模型结果后才返回节点更新，见 [supervisor.py:104](/D:/py/agent-project/agent/app/graph/nodes/supervisor.py:104)。

对于包含本轮 AI 回复的目标历史，模型调用前无法知道目标内容和哈希；同时 Graph 可能产生多个中间 Checkpoint，规范没有定义哪些写入需要 Intent、如何在每个改变公共历史的实际写入之前取得完整 target。

**最小修复：**按真实 Graph 写入边界重写时序：在目标节点更新和完整 target 已知之后、相关 Checkpoint 持久化之前创建 Intent；明确 root/child、pending writes 和不改变 frontier 的 Checkpoint 如何处理，并验证不会在 Intent 确认前推进到下一次相关写入。

### P1-03：端到端 fencing 的写入边界不成立

**证据：**[设计第 6.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:285)、[checkpoint.py:47](/D:/py/agent-project/agent/app/infrastructure/checkpoint.py:47)、[manager.py:97](/D:/py/agent-project/agent/app/context/manager.py:97)。

Saver 同连接方案需要明确如何把实际 SQL 绑定到持锁连接；调用原池化 Saver 不自动满足这一条件。已安装 Saver 的返回 config 还会丢弃额外 fencing token，后续写入不能仅靠假设它自然传递。业务副作用仅在入口检查 token，旧实例可在检查后停顿，新实例接管后旧实例再提交；`operation_id` 幂等不能单独证明旧实例不会写入。现有 ContextManager 还涉及 Archive 文件发布及表写入，设计对这些写入和非 PG 文件发布的协调没有完整覆盖。

**最小修复：**冻结并验证实际 Saver 适配方式、token 在 root/child 及所有 `aput`/`aput_writes` 中的传播；对同库业务副作用和所有需保护的上下文表，在**写入事务内**锁定并验证同一 Lease。逐项列出文件或外部副作用的隔离、幂等与未知结果处理边界，不再笼统声明端到端单写者。用真实 PG 双实例和停顿故障注入验证。

### P2-01：模型调用重放和持久用量的声明超出源码保障

**证据：**[设计第 7.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:316)、[run_scope.py:127](/D:/py/agent-project/agent/app/runtime/run_scope.py:127)、[model_gateway.py:506](/D:/py/agent-project/agent/app/runtime/model_gateway.py:506)。

模型调用成功但节点 Checkpoint 未落盘时，复用摘要不等于复用模型结果；重放可能再次调用模型。当前预留依赖 `selection_reservation`，设计没有证明所有相关节点及重启路径均将 attempt 持久化并恢复。

**最小修复：**明确模型调用为至少一次、结果与 token 使用可能未知；指定所有适用调用的持久预留、恢复和预算合并机制，或者收窄承诺并对未知结果采取明确失败策略。覆盖崩溃前已发送但未收到结果的测试。

### P2-02：Override 的子图权威引用与绑定恢复未闭合

**证据：**[设计第 7.2 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:311)、[agent_runtime.py:1268](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1268)。

子图内生成 Override 后直接 interrupt 时，父图节点可能尚未返回；仅规定节点返回时传播 ID 不足以确定根快照、子快照和按 Task 查询发生冲突时的权威关系。`PREPARED` 复用后何时成为 `CHECKPOINT_BOUND`、如何在终态发布，也应显式定义。

**最小修复：**为根图和子图分别指定引用来源、所有权校验、优先级及冲突拒绝规则，并覆盖子图节点返回前崩溃、子图 interrupt、跨 Run resume、绑定后崩溃及最终发布的状态转移。

### P2-03：序列化向量和交互分组不足以独立复现

**证据：**[设计第 8.2～8.3 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:336)、[builder.py:79](/D:/py/agent-project/agent/app/context/builder.py:79)。

`V5_nfc` 未给出完整 payload；规范也没有完全定义从现有公开消息和 metadata 到二维 interaction 的分组、空组和重复 ID 处理。不同实现可能对同一实际状态得到不同哈希。

**最小修复：**给每个正向向量完整输入及规范化后的 UTF-8 JSON 字节；明确分组来源、顺序、空组、重复 ID 和摘要字段的合法性，并增加覆盖这些边界的固定向量。

### P2-04：旧在线压缩遗留的“只读回放”与继续任务语义冲突

**证据：**[设计第 9 节第三类](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:385)、[agent_runtime.py:516](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:516)、[agent_runtime.py:559](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:559)。

`NEEDS_INPUT` 的 continue 或 `WAITING_APPROVAL` 的 resume 会继续执行并可能写 Checkpoint、审批和业务状态；“只读兼容回放直至任务终结”没有定义这些写入是否被允许及其保护方式。第三类若已有 `context_ref`，还需明确它与第二类识别条件重叠时的优先级。

**最小修复：**先检测 root/child 未采纳摘要，再按互斥优先级分类；明确是仅供查看、拒绝继续，还是在完整 Lease/fencing 和可验证临时视图下继续执行，并为终态迁移定义具体步骤。

### P3-01：四重指纹与“五重指纹”表述冲突

**证据：**[设计第 8.4 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:373)、[第 10 节](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:406)。

**最小修复：**将时序图统一写为“四重应用层指纹加独立 `history_frontier_hash` 观测”，避免把后者解释为第五重指纹。

## 尚存风险与开发门禁

核心风险集中在**跨存储恢复、真实 Saver 连接行为、子图恢复和旧实例写入竞态**。当前检查确认了设计的若干原则和部分恢复场景，但没有通过真实 PG 的并发、崩溃注入或旧 Checkpoint 迁移验证；因此不能把文字方案视为已验证的运行保障。

**开发门禁结论：未通过。** 应先修复上述 P1/P2，统一第 1～15 节的事务、时序及兼容语义，再进行独立复审；本裁决不推导 V7-03 实施授权。
