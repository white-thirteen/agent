# V7-03 架构设计规范：Append-only History、Epoch、Frontier Anchor 与单写者恢复协议

> **文档状态**：**第二十轮候选定稿（唯一权威规范，待独立复审、人工确认与实施期真实 PG 验证）**  
> **代码基线**：`v2` 分支 `c088f51ceb1132f3d2c7110da966a6d384e0f893`（V7-02 PASS / FROZEN）  
> **规范效力声明**：本文第 1～14 节覆盖第一至十九轮历史废弃条款；第 15 节仅供追溯。`[已证实源码]` 与 `[V7-03 计划实现]` 分别表示现状与规划。  
> **本轮边界**：定向修订 R19-P2-01、R19-P2-02、R19-P3-01 和 Saver 全方法封堵；设计待独立复审与人工确认，真实 PG 验证属于实施期，不修改业务代码、Schema 或数据库。

---

## 1. 唯一权威架构

V7-03 在完全保留 V5（Hybrid RAG）、V6（`retrieval_observation` 单一权威源与轻量回执）、V7-02（`NodePromptProfile`、`TrustedContext`、四重应用层指纹、`history_scope`）及 V2-02（`context_archive`、`context_summary`、`context_revision`、`AgentState.context_ref`）的基础上，建立**受控子类化 `FencedPostgresSaver` + 后置 Commit Intent + 图内 `confirm_adoption` 屏障 + Pending Writes 恢复 + 单事务原子 Anchor 推进 + Task 级持久化 Override** 的历史治理与恢复闭环。

### 1.1 五大核心组件职责边界

| 组件 | 唯一职责 | 严禁越界 |
| --- | --- | --- |
| **Canonical Context** | 跨 Task 正式历史（Checkpoint `context_ref` + `context_history_anchor` 唯一 `COMMITTED` 头锚点） | 严禁由未采纳的在线压缩直接覆写 |
| **Task-scoped Override** | 单个逻辑任务（`thread_id + task_id + generation`）在在线压缩后使用的持久化临时历史视图；数据库记录为内容唯一权威 | 严禁跨 `task_id` 继承；严禁采用 Root/Child 谁晚信谁 |
| **Commit Intent & History Anchor** | 在目标公开历史完全确定后、对应 Checkpoint 落盘前写入意图，结合 `pending_writes` 识别与单 PG 事务原子完成 Anchor 切换与 Finalize | 不等同于密码学防篡改；严禁重算当前 Hash 覆盖旧 Anchor 掩盖漂移 |
| **Context Builder** | 将已校验的 `HistoryView` 按 8 层顺序渲染为模型输入；仅在最终渲染边界将 `summary.text` 封装为低信任 JSON | 不修改持久化历史、Checkpoint 或 `context_summary` |
| **ModelGateway** | 消费 `NodePromptProfile.history_scope`；保持 **V7-02 四重指纹**（`static_prefix_hash`、`static_binding_hash`、`user_context_hash`、`input_hash`）与 `TrustedContext` 契约零改动，另输出 **V7-03 独立历史观测字段** `history_frontier_hash` | 不读取领域 State；不把 `history_frontier_hash` 混入未来 `prompt_cache_key`；不宣称供应商 KV Cache 命中 |

### 1.2 总体架构图（显式区分事务边界，无跨存储原子假设）

```mermaid
flowchart TD
    subgraph Lock["并发所有权层（同一 PG 库）"]
        LS["session_leases (PG)<br/>(thread_id, thread_generation, fencing_token)"]
        CV["Python ContextVar<br/>(thread_id, thread_generation, fencing_token)<br/>免疫 next_config 键剥离"]
        LS --> CV
    end

    subgraph StoreA["存储边界 A：PostgreSQL Checkpoint"]
        FS["FencedPostgresSaver (受控子类)<br/>独立非 autocommit 事务池，完整保留父类 aput/aput_writes 语义<br/>同连接单事务 FOR UPDATE 验 Token"]
        CP["Checkpoint + Pending Writes (Root / Child)<br/>messages + public_message_metadata + context_ref + active_override_id"]
        FS --> CP
    end

    subgraph StoreB["存储边界 B：PostgreSQL 上下文业务表 (同 PG 库)"]
        V2["既有表 (009/010)<br/>context_archive / context_summary / context_revision<br/>(保持 summary:{id} 与 summary.text)"]
        CI["context_commit_intent (012 规划)<br/>PREPARED (含冻结标记) → FINALIZED / ABORTED"]
        AN["context_history_anchor (012 规划)<br/>单 COMMITTED 头唯一索引 + 线性父链 CAS"]
        OV["context_run_override (012 规划)<br/>(thread_id, task_id, generation) + legacy_migrated"]
        AB["approval_conflict_blocks (012 规划)<br/>会话级审批冲突阻断与永久终止记录"]
    end

    subgraph Graph["LangGraph 执行与图内屏障"]
        SUP["Superstep 1: supervisor<br/>(若有 adoption plan: TX #1 写 Intent)"] --> BAR["Superstep 2: confirm_adoption 屏障<br/>(校验 Saver 已提交 → TX #2 原子切 Anchor+Finalize)"]
        BAR -->|"route_after_supervisor"| SPEC["Specialist / clarification / response / run_finish"]
        SPEC --> FIN["run_finish<br/>(若 COMPLETED/REJECTED: TX #1 写 Intent)"]
    end

    subgraph Runtime["AgentRuntime 对账与 SSE 交付"]
        REC["启动/恢复/终结对账器<br/>查 Checkpoint + pending_writes + Anchor + Intent<br/>先 TX #2 原子确认，再 _finalize(record) 发最终 SSE"]
    end

    CV -->|"aput / aput_writes 单事务验 Token"| FS
    CV -->|"业务表/同库副作用同事务 FOR UPDATE 验 Token"| StoreB
    SUP -->|"Saver TX (durability=sync)"| FS
    FIN -->|"Saver TX (durability=sync)"| FS
    CP --> REC
    StoreB --> REC
    REC -->|"TX #2: 单事务原子切换 Anchor + Finalize"| StoreB
```

---

## 2. 完整数据模型（复用 `001`/`009`/`010` + 规划迁移 `012`）

> 以下 `012_history_frontier_and_fencing.sql` 为 **`[V7-03 计划实现]`** 迁移，**本轮不执行任何迁移**。保留既有数据；Summary、Revision 等键按下列协议迁移，不再声称表结构不变。

### 2.1 `thread_lifecycle_generations` 与 `session_leases`
```sql
CREATE TABLE thread_lifecycle_generations (
    thread_id uuid PRIMARY KEY,
    current_generation bigint NOT NULL CHECK (current_generation >= 1),
    lifecycle_state text NOT NULL CHECK (lifecycle_state IN ('ACTIVE', 'DELETED')),
    updated_at timestamptz NOT NULL DEFAULT now()
);
```
世代权威行永久保留，不随 Session 或 Lease 删除，禁止级联删除；数据库触发器禁止删除及 `current_generation` 回退。写者身份为 `(thread_id, thread_generation, fencing_token)`。以下均为规划 DDL，触发器及权限须在实施时实现并验证。

| 维度 | A：thread 永不复用墓碑 | B：持久世代 |
| --- | --- | --- |
| 旧写者 | 新 thread 拒绝旧身份 | 三元组拒绝旧世代 |
| UUID5 | 须改变确定性 ID 策略 | 可保留现有生成规则 |
| 删除重建 | 必须新 ID | 同 ID 世代递增 |
| 001/002 | 不依赖可延迟键 | 不依赖可延迟键 |
| 永久状态 | 已使用 thread 墓碑 | 世代权威行 |
| 写路径 | 禁止所有复用入口 | 每个写事务验证世代 |
| 旧历史 | 新 ID 隔离 | 必须显式隔离旧历史 |
| 风险 | 漏查墓碑可复用 | 漏验世代或隔离可串扰 |

选 B，保留现有 Session 确定性身份和 002 约束；跨世代历史隔离是额外强制条件。未决审批、未知或在途退款、活动冲突阻断、未终结或冻结 PREPARED Intent 存在时禁止删除。安全删除在锁定世代行的单事务内重新证明条件，置 DELETED、删除 Lease，并安全清理旧世代关联状态或将其置于隔离命名空间；无法证明隔离则回滚。重建同 ID 在锁定世代行的同一事务递增世代并置 ACTIVE，创建 Session 和新世代 Lease；任何旧 Checkpoint、Anchor、Intent 均不得进入新世代。历史隔离的具体物理实现及约束须在实施前定型，不得仅依靠 generation 字段声称实现。
既有 `sessions.thread_id` 唯一约束由迁移 002 改为可延迟约束，不能作为 PostgreSQL 外键目标；Lease 的 thread 由获取事务核验对应 `sessions` 行，不增加非延迟唯一索引以保留既有延迟约束语义。会话删除须在同一事务先清理其 Lease；相关生命周期须由编码阶段验证。
```sql
CREATE TABLE session_leases (
    thread_id uuid PRIMARY KEY,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    FOREIGN KEY (thread_id) REFERENCES thread_lifecycle_generations(thread_id) ON DELETE RESTRICT,
    owner_instance_id text NOT NULL,
    fencing_token bigint NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    lease_expires_at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('ACTIVE', 'RELEASED')),
    updated_at timestamptz NOT NULL DEFAULT now()
);
```
获取、续租、接管及写入校验按世代行、Session、Lease 锁序执行，核验 Lease 世代等于当前 ACTIVE 世代；获取锁之后用 `clock_timestamp()` 校验期限，释放亦须核对完整写者身份。

**删除和重建的唯一隔离方案**：存在未终结 RUNNING Run、活跃或冻结 PREPARED Intent、活跃阻断、未决审批、PENDING 或未知退款时禁止删除；证据缺失也拒绝。受控删除以非 autocommit 连接按 §4.3 锁序取得世代、Session、Lease 与涉及业务锁，重新证明安全条件，同事务删除该 thread 的 checkpoints、checkpoint_blobs、checkpoint_writes 和 Lease，并置世代 DELETED；禁止调用裸 delete_thread 或 adelete_thread，任一步失败回滚。仅当 `NOT EXISTS (SELECT 1 FROM refund_requests WHERE user_id = $u AND conversation_id = $c)` 且其他外键许可时才可物理删除 Session。若存在历史退款审计行，遵守 004 外键并保留 Session，严禁删除审计行；此时为逻辑生命周期关闭。重建锁定世代行并核验 Saver 三表均为空，否则 fail-closed；同事务 generation 加一、置 ACTIVE，复用保留的 Session 或创建 Session，初始化新世代 Lease。旧权威审计记录仅按旧 generation 只读追溯。

所有会话或线程范围活跃唯一索引、父链键、读取、外键及冲突查询均须包含 generation，包括 Intent、Anchor、Override、阻断、Outcome 和引用它们的绑定；跨表身份一致性及既有数据回填须以真实 PG 验证。

**既有表事实和保留策略**（U、C、T、G 分别为 user_id、conversation_id、thread_id、thread_generation；均为当前字段，G 均不存在）：

| 表 | 当前主键、唯一键和外键 | 身份与风险 | 保留 |
| --- | --- | --- | --- |
| refund_requests | PK application_id；UQ operation_id、(U,task_id)、(T,task_id,call_id)；成功 order_id 部分唯一；FK (U,C)→sessions、(order_id,U)→demo_orders | U/C/T；技术调用冲突 | 永久业务审计，订单成功唯一性全局保留 |
| approvals | PK approval_id；UQ application_id；FK application_id→refund_requests | 无 U/C/T；经申请关联 | 永久审计，与申请同世代 |
| context_archive | PK (U,C,segment_id)；UQ (U,C,archive_ref)；无 FK | U/C；键及文件路径碰撞 | 旧元数据和文件只读保留 |
| context_summary | PK (U,C,summary_id)；UQ (U,C,input_hash,version,source_checkpoint_id,policy_version,model_version,prompt_version)；父 Summary 自引用 | U/C；父链串世代 | 旧世代只读 |
| context_maintenance | PK maintenance_id；UQ (U,C,content_hash,policy_version)；Summary FK | U/C；恢复扫描可能接续旧工作 | 旧工作只读保留 |
| context_maintenance_attempt | PK attempt_id；FK maintenance_id→context_maintenance | 无 U/C/T；经父工作关联 | 用量及尝试只读保留 |
| context_revision | PK (U,C,revision)；Summary FK、base_revision 自引用 | U/C；版本及父链碰撞 | 旧版本只读保留 |
| preference_command_receipt | PK (U,operation_id)；UQ command_id；U 上未解决状态部分唯一；无 FK | 仅 U；用户级，非会话级 | 不随会话重置或删除 |

**012 键及引用迁移契约**：所有以下世代列为 bigint NOT NULL CHECK (thread_generation >= 1)。Summary 的 PK 替换为 `(U,C,G,summary_id)`，输入去重唯一键加 G，父 Summary FK 改为 `(U,C,G,parent_summary_id) → (U,C,G,summary_id)`；该 PK 为非延迟唯一引用目标。Revision PK 改为 `(U,C,G,revision)`，其 Summary FK 和 `(U,C,G,base_revision)` 自引用均限定 G。Archive PK 改为 `(U,C,G,segment_id)`、archive_ref 唯一键改为 `(U,C,G,archive_ref)`，排序索引及所有读写均带 G。Maintenance 的去重键加入 G，Summary FK 引用四列 Summary 键；增加 `(maintenance_id,U,C,G)` 非延迟唯一键，attempt 增加 U/C/G 并以四列 FK 引用父工作，保留全局 attempt_id 主键。退款增加 G，将技术唯一键改为 `(U,G,task_id)` 和 `(T,G,task_id,call_id)`，保留 application_id、operation_id 及成功 order_id 全局唯一；增加 `(application_id,U,C,T,G)` 非延迟唯一键。approvals 增加 U/C/T/G，以对应五列 FK 引用退款并保留 application_id 唯一。所有旧记录的新身份须从可证明的父记录回填。

新 Intent、Anchor、Override 的 Summary 外键均为 `(U,C,G,summary_id)`；各新表对 Intent、Outcome、Anchor、审批和退款的引用必须同时约束 U/C/T/G 以及适用的 task_id，引用端增加对应非延迟复合唯一键；不可仅凭单列 ID 推断身份。Outcome 的三个 Intent 槽位与阻断表引用同样改为复合 FK；reconcile 绑定的审批和 operation 必须引用同一世代的审批及退款。按既有状态机的双向延迟约束触发器处理需要延迟校验的状态关系，不建立循环外键。任何 FK 不引用 002 的可延迟 thread 唯一键；锁内核对 Session 与世代权威行的绑定。Archive refs 为数组，不能使用普通数组 FK：写入和恢复时在同一 fenced 事务逐项验证 `(U,C,G,archive_ref)`、覆盖及文件哈希，拒绝缺失或跨世代引用。所有 repository 查询、冲突处理、manager 身份传递、maintenance 的 ready 子查询、扫描 JOIN、领取及回执更新都限定 G；恢复扫描只处理当前 ACTIVE 世代。

**零猜测停写迁移**：停止入口及后台维护并等待全部写事务退出，保持旧服务停写至新版本成功切换；不允许旧、新代码并行写。单事务依次：①新增可空世代及必要身份列；②检查每个旧会话唯一绑定、孤儿、父子闭包、Summary 父链、Revision 和 Archive 引用及审批退款对应；无法证明 Session 归属或闭包不完整则 fail-closed，导出人工处理清单并中止，绝不以 G=0 伪造 thread；③仅对唯一匹配 Session 且通过闭包检查的既有单生命周期记录按父子关系回填 G=1，初始化各 thread 的权威行为 `(current_generation=1, ACTIVE)`；④施加 NOT NULL 与 G>=1 检查；⑤建立非延迟复合唯一键；⑥切换并验证复合 FK；⑦删除不再适用的旧非世代约束；⑧核对行数、闭包、唯一性、身份、全局订单成功约束和活跃查询隔离。任何失败整事务回滚，保持停写；文件不移动、不覆盖、不删除。未来若另建明确隔离审计区，只能只读，活跃查询 G>=1 永不命中；不能将未知 thread 填成虚构值。

**迁移 012 第一步：停写后的孤儿及闭包预检 SQL**。迁移器须先停止所有应用和维护工作、确认现有数据确为单生命周期，并在同一事务锁表至提交或回滚。预检失败时事务回滚；由迁移器在只读连接导出对应孤儿清单并交人工处理，不能自动填补身份。以下 SQL 仅在这些前提下执行，检查既有关系及 Archive 引用：

```sql
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM context_archive a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_summary a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM refund_requests r LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL OR r.thread_id IS DISTINCT FROM s.thread_id)
    OR EXISTS (SELECT 1 FROM approvals a LEFT JOIN refund_requests r USING(application_id) WHERE r.application_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance_attempt a LEFT JOIN context_maintenance m USING(maintenance_id) WHERE m.maintenance_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_summary c LEFT JOIN context_summary p ON (p.user_id,p.conversation_id,p.summary_id)=(c.user_id,c.conversation_id,c.parent_summary_id) WHERE c.parent_summary_id IS NOT NULL AND p.summary_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision r LEFT JOIN context_summary s USING(user_id,conversation_id,summary_id) WHERE s.summary_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision r LEFT JOIN context_revision p ON (p.user_id,p.conversation_id,p.revision)=(r.user_id,r.conversation_id,r.base_revision) WHERE r.base_revision IS NOT NULL AND p.revision IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance m LEFT JOIN context_summary s USING(user_id,conversation_id,summary_id) WHERE m.summary_id IS NOT NULL AND s.summary_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_summary x CROSS JOIN LATERAL unnest(x.archive_refs) z(ref) LEFT JOIN context_archive a ON (a.user_id,a.conversation_id,a.archive_ref)=(x.user_id,x.conversation_id,z.ref) WHERE z.ref IS NULL OR a.archive_ref IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance x CROSS JOIN LATERAL unnest(x.archive_refs) z(ref) LEFT JOIN context_archive a ON (a.user_id,a.conversation_id,a.archive_ref)=(x.user_id,x.conversation_id,z.ref) WHERE z.ref IS NULL OR a.archive_ref IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision x CROSS JOIN LATERAL unnest(x.archive_refs) z(ref) LEFT JOIN context_archive a ON (a.user_id,a.conversation_id,a.archive_ref)=(x.user_id,x.conversation_id,z.ref) WHERE z.ref IS NULL OR a.archive_ref IS NULL)
  THEN RAISE EXCEPTION 'legacy context identity or reference closure invalid'; END IF;
END $$;
```

**迁移 012 的列与回填 SQL**（以下依赖上方预检通过，及 §2.1 的 `thread_lifecycle_generations` 表已在同一事务创建；尚不包括后续键切换，不能作为完整迁移单独运行）：

```sql
-- 步骤 2：先加可空列。
ALTER TABLE context_archive ADD COLUMN thread_generation bigint;
ALTER TABLE context_summary ADD COLUMN thread_generation bigint;
ALTER TABLE context_revision ADD COLUMN thread_generation bigint;
ALTER TABLE context_maintenance ADD COLUMN thread_generation bigint;
ALTER TABLE refund_requests ADD COLUMN thread_generation bigint;
ALTER TABLE context_maintenance_attempt ADD COLUMN user_id text, ADD COLUMN conversation_id text, ADD COLUMN thread_generation bigint;
ALTER TABLE approvals ADD COLUMN user_id text, ADD COLUMN conversation_id text, ADD COLUMN thread_id uuid, ADD COLUMN thread_generation bigint;

-- 步骤 3：预检证明单生命周期之后回填；子记录只从父记录复制。
INSERT INTO thread_lifecycle_generations(thread_id,current_generation,lifecycle_state)
SELECT thread_id,1,'ACTIVE' FROM sessions;
UPDATE context_archive SET thread_generation=1;
UPDATE context_summary SET thread_generation=1;
UPDATE context_revision SET thread_generation=1;
UPDATE context_maintenance SET thread_generation=1;
UPDATE refund_requests SET thread_generation=1;
UPDATE context_maintenance_attempt a SET user_id=m.user_id, conversation_id=m.conversation_id, thread_generation=m.thread_generation
  FROM context_maintenance m WHERE a.maintenance_id=m.maintenance_id;
UPDATE approvals a SET user_id=r.user_id, conversation_id=r.conversation_id, thread_id=r.thread_id, thread_generation=r.thread_generation
  FROM refund_requests r WHERE a.application_id=r.application_id;

-- 步骤 4：NOT NULL 与活跃世代范围。
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['context_archive','context_summary','context_revision','context_maintenance','context_maintenance_attempt','refund_requests','approvals'] LOOP
    EXECUTE format('ALTER TABLE %I ALTER COLUMN thread_generation SET NOT NULL',t);
    EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (thread_generation >= 1)',t,t || '_generation_positive');
  END LOOP;
END $$;
ALTER TABLE context_maintenance_attempt ALTER COLUMN user_id SET NOT NULL, ALTER COLUMN conversation_id SET NOT NULL;
ALTER TABLE approvals ALTER COLUMN user_id SET NOT NULL, ALTER COLUMN conversation_id SET NOT NULL, ALTER COLUMN thread_id SET NOT NULL;
```

**步骤 ⑤：新世代唯一键**。这些约束均非延迟；先建立引用目标再建立新外键。现有全局 application_id、operation_id 以及成功订单的部分唯一索引保留。

```sql
ALTER TABLE context_archive ADD CONSTRAINT archive_generation_segment_uq UNIQUE(user_id,conversation_id,thread_generation,segment_id), ADD CONSTRAINT archive_generation_ref_uq UNIQUE(user_id,conversation_id,thread_generation,archive_ref);
ALTER TABLE context_summary ADD CONSTRAINT summary_generation_id_uq UNIQUE(user_id,conversation_id,thread_generation,summary_id), ADD CONSTRAINT summary_generation_input_uq UNIQUE(user_id,conversation_id,thread_generation,input_hash,version,source_checkpoint_id,policy_version,model_version,prompt_version);
ALTER TABLE context_revision ADD CONSTRAINT revision_generation_uq UNIQUE(user_id,conversation_id,thread_generation,revision);
ALTER TABLE context_maintenance ADD CONSTRAINT maintenance_generation_id_uq UNIQUE(maintenance_id,user_id,conversation_id,thread_generation), ADD CONSTRAINT maintenance_generation_content_uq UNIQUE(user_id,conversation_id,thread_generation,content_hash,policy_version);
ALTER TABLE refund_requests ADD CONSTRAINT refund_generation_task_uq UNIQUE(user_id,thread_generation,task_id), ADD CONSTRAINT refund_generation_call_uq UNIQUE(thread_id,thread_generation,task_id,call_id);
```

以下复合引用目标属于同一步骤，执行一次：

```sql
ALTER TABLE refund_requests
  ADD CONSTRAINT refund_application_identity_uq
    UNIQUE (application_id, user_id, conversation_id, thread_id, thread_generation),
  ADD CONSTRAINT refund_operation_application_identity_uq
    UNIQUE (operation_id, application_id, user_id, conversation_id, thread_id, thread_generation);
ALTER TABLE approvals
  ADD CONSTRAINT approval_application_identity_uq
    UNIQUE (approval_id, application_id, user_id, conversation_id, thread_id, thread_generation),
  ADD CONSTRAINT approval_refund_identity_fk
    FOREIGN KEY (application_id, user_id, conversation_id, thread_id, thread_generation)
    REFERENCES refund_requests (application_id, user_id, conversation_id, thread_id, thread_generation);
```

**步骤 ⑥：先建立并验证新外键**：

```sql
ALTER TABLE context_summary ADD CONSTRAINT summary_generation_parent_fk FOREIGN KEY(user_id,conversation_id,thread_generation,parent_summary_id) REFERENCES context_summary(user_id,conversation_id,thread_generation,summary_id);
ALTER TABLE context_revision ADD CONSTRAINT revision_generation_summary_fk FOREIGN KEY(user_id,conversation_id,thread_generation,summary_id) REFERENCES context_summary(user_id,conversation_id,thread_generation,summary_id), ADD CONSTRAINT revision_generation_parent_fk FOREIGN KEY(user_id,conversation_id,thread_generation,base_revision) REFERENCES context_revision(user_id,conversation_id,thread_generation,revision);
ALTER TABLE context_maintenance ADD CONSTRAINT maintenance_generation_summary_fk FOREIGN KEY(user_id,conversation_id,thread_generation,summary_id) REFERENCES context_summary(user_id,conversation_id,thread_generation,summary_id);
ALTER TABLE context_maintenance_attempt ADD CONSTRAINT attempt_generation_parent_fk FOREIGN KEY(maintenance_id,user_id,conversation_id,thread_generation) REFERENCES context_maintenance(maintenance_id,user_id,conversation_id,thread_generation);
```

**步骤 ⑦：删除旧外键及旧会话范围唯一键，再切换主键**。通过 catalog 的实际列集合识别旧约束，避免依赖 PostgreSQL 自动截断的名称；匹配数量不符即回滚。新外键依赖步骤 ⑤ 的唯一约束，故主键使用另建索引，不能直接使用已属于唯一约束的索引。不得删除退款全局 operation_id、application_id、订单成功唯一索引及订单/Session 外键。

```sql
DO $$
DECLARE r record; n integer := 0; cols text[];
BEGIN
 FOR r IN SELECT c.oid,c.conrelid,c.conname,c.contype FROM pg_constraint c
   WHERE c.conrelid IN ('context_summary'::regclass,'context_revision'::regclass,
      'context_maintenance'::regclass,'context_maintenance_attempt'::regclass,
      'approvals'::regclass) AND c.contype='f'
 LOOP
   SELECT array_agg(a.attname::text ORDER BY k.ord) INTO cols
     FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY k(attnum,ord)
     JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum WHERE c.oid=r.oid;
   IF (r.conrelid='context_summary'::regclass AND cols=ARRAY['user_id','conversation_id','parent_summary_id'])
      OR (r.conrelid='context_revision'::regclass AND cols IN (ARRAY['user_id','conversation_id','summary_id'],ARRAY['user_id','conversation_id','base_revision']))
      OR (r.conrelid='context_maintenance'::regclass AND cols=ARRAY['user_id','conversation_id','summary_id'])
      OR (r.conrelid='context_maintenance_attempt'::regclass AND cols=ARRAY['maintenance_id'])
      OR (r.conrelid='approvals'::regclass AND cols=ARRAY['application_id']) THEN
     EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',r.conrelid::regclass,r.conname); n:=n+1;
   END IF;
 END LOOP;
 IF n<>6 THEN RAISE EXCEPTION 'expected 6 legacy foreign keys, found %',n; END IF;
END $$;
DO $$
DECLARE r record; n integer := 0; cols text[];
BEGIN
 FOR r IN SELECT c.oid,c.conrelid,c.conname FROM pg_constraint c
   WHERE c.conrelid IN ('context_archive'::regclass,'context_summary'::regclass,
     'context_maintenance'::regclass,'refund_requests'::regclass) AND c.contype='u'
 LOOP
   SELECT array_agg(a.attname::text ORDER BY k.ord) INTO cols
     FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY k(attnum,ord)
     JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum WHERE c.oid=r.oid;
   IF (r.conrelid='context_archive'::regclass AND cols=ARRAY['user_id','conversation_id','archive_ref'])
    OR (r.conrelid='context_summary'::regclass AND cols=ARRAY['user_id','conversation_id','input_hash','version','source_checkpoint_id','policy_version','model_version','prompt_version'])
    OR (r.conrelid='context_maintenance'::regclass AND cols=ARRAY['user_id','conversation_id','content_hash','policy_version'])
    OR (r.conrelid='refund_requests'::regclass AND cols IN (ARRAY['user_id','task_id'],ARRAY['thread_id','task_id','call_id'])) THEN
     EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',r.conrelid::regclass,r.conname); n:=n+1;
   END IF;
 END LOOP;
 IF n<>5 THEN RAISE EXCEPTION 'expected 5 legacy unique constraints, found %',n; END IF;
END $$;
CREATE UNIQUE INDEX archive_generation_pk_idx ON context_archive(user_id,conversation_id,thread_generation,segment_id);
CREATE UNIQUE INDEX summary_generation_pk_idx ON context_summary(user_id,conversation_id,thread_generation,summary_id);
CREATE UNIQUE INDEX revision_generation_pk_idx ON context_revision(user_id,conversation_id,thread_generation,revision);
ALTER TABLE context_archive DROP CONSTRAINT context_archive_pkey, ADD PRIMARY KEY USING INDEX archive_generation_pk_idx;
ALTER TABLE context_summary DROP CONSTRAINT context_summary_pkey, ADD PRIMARY KEY USING INDEX summary_generation_pk_idx;
ALTER TABLE context_revision DROP CONSTRAINT context_revision_pkey, ADD PRIMARY KEY USING INDEX revision_generation_pk_idx;
```

运行簿须在停写前核验 001、004、008–010 的相关表未经手动物理删表重建且只有一个可证明生命周期；无法证明即中止，不能由当前 Session 存在推导历史归属。

**Archive 引用触发器设计 SQL（实施前须完成整套迁移及并发验证）**：以下仅负责 Summary 和 Maintenance 的引用存在性，不能代替 fenced 事务、READY 状态及内容覆盖校验；旧行须在安装前逐项预检。Archive 被引用后的删除和身份变更必须由数据库权限或相应约束禁止，避免检查通过后引用失效。

```sql
CREATE FUNCTION validate_context_archive_refs() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM unnest(NEW.archive_refs) AS refs(ref)
        WHERE refs.ref IS NULL OR NOT EXISTS (
            SELECT 1 FROM context_archive a
            WHERE a.user_id = NEW.user_id
              AND a.conversation_id = NEW.conversation_id
              AND a.thread_generation = NEW.thread_generation
              AND a.archive_ref = refs.ref
        )
    ) THEN
        RAISE EXCEPTION 'archive reference not found in generation'
            USING ERRCODE = '23503';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER summary_archive_refs_check
BEFORE INSERT OR UPDATE ON context_summary
FOR EACH ROW EXECUTE FUNCTION validate_context_archive_refs();
CREATE TRIGGER maintenance_archive_refs_check
BEFORE INSERT OR UPDATE ON context_maintenance
FOR EACH ROW EXECUTE FUNCTION validate_context_archive_refs();
```

**步骤 ⑧ 验证**：迁移器应在同一事务执行以上触发器 SQL 一次，再运行以下核验；复合外键已经即时验证，以下还检查约束验证状态及世代权威绑定。校验失败时整事务回滚；Archive 文件始终原路径保留。

```sql
DO $$
DECLARE t text; bad boolean;
BEGIN
 FOREACH t IN ARRAY ARRAY['context_archive','context_summary','context_revision','context_maintenance','context_maintenance_attempt','refund_requests','approvals'] LOOP
   EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I WHERE thread_generation IS NULL OR thread_generation < 1)',t) INTO bad;
   IF bad THEN RAISE EXCEPTION 'invalid generation in %',t; END IF;
 END LOOP;
 IF EXISTS (SELECT 1 FROM sessions s FULL JOIN thread_lifecycle_generations g ON g.thread_id=s.thread_id WHERE s.thread_id IS NULL OR g.thread_id IS NULL OR g.current_generation<>1 OR g.lifecycle_state<>'ACTIVE')
   OR EXISTS (SELECT 1 FROM pg_constraint WHERE conname IN ('summary_generation_parent_fk','revision_generation_summary_fk','revision_generation_parent_fk','maintenance_generation_summary_fk','attempt_generation_parent_fk','approval_refund_identity_fk') AND NOT convalidated)
   OR (SELECT count(*) FROM pg_constraint WHERE conname IN ('summary_generation_parent_fk','revision_generation_summary_fk','revision_generation_parent_fk','maintenance_generation_summary_fk','attempt_generation_parent_fk','approval_refund_identity_fk') AND convalidated) <> 6
   OR NOT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE c.relname='refund_requests_order_succeeded' AND i.indrelid='refund_requests'::regclass AND i.indisunique AND i.indisvalid AND pg_get_expr(i.indpred,i.indrelid) = '(status = ''SUCCEEDED''::text)')
 THEN RAISE EXCEPTION 'migration invariant failed'; END IF;
END $$;
```

**关闭与重建事务**：按世代→Session→Lease→业务锁的既定锁序互斥，锁后重查所有未完成 Run、Intent、阻断、审批及未知退款；存在或无法证明安全则回滚。安全时同一 PG 事务删除该 thread 的 Saver 三表数据和 Lease，标记世代 DELETED；若存在退款 FK 或其他保留引用则 Session 逻辑关闭并保留，否则可物理删除 Session。退款、审批、Archive、Summary、Revision、Maintenance/attempt 及已终结 V7 审计保留为旧世代只读；用户级 preference 不动。重建同一事务锁世代行及保留 Session，确认旧 Saver 三表为空、无活动阻断，generation 递增、设 ACTIVE、复用或创建 Session 并初始化 Lease；新查询只读取新世代。旧写者在同一事务验完整三元组而被拒绝；并发关闭与重建经行锁串行化，崩溃由事务回滚或提交结果重读判定，不跨事务猜测完成。

### 2.2 `context_commit_intent`（3 态：`PREPARED → FINALIZED / ABORTED`，含冻结标记）
```sql
CREATE TABLE context_commit_intent (
    commit_id text PRIMARY KEY,
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    task_id text NOT NULL,
    run_id text NOT NULL,
    commit_kind text NOT NULL CHECK (commit_kind IN ('EPOCH_ADOPTION', 'TASK_COMPLETION')),
    source_node text NOT NULL CHECK (source_node IN ('supervisor', 'run_finish')),
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    base_checkpoint_id text,
    base_anchor_revision integer,
    target_anchor_revision integer NOT NULL CHECK (target_anchor_revision > 0),
    base_epoch_id integer NOT NULL CHECK (base_epoch_id >= 0),
    target_epoch_id integer NOT NULL CHECK (target_epoch_id >= base_epoch_id),
    base_frontier_hash text,
    target_frontier_hash text NOT NULL,
    output_digest_version text NOT NULL DEFAULT 'pending-output-v1',
    expected_output_channels text[] NOT NULL,
    expected_output_digest text NOT NULL,
    target_summary_id text,
    target_hot_message_ids text[] NOT NULL,
    source_override_id text,
    bound_checkpoint_id text,
    status text NOT NULL CHECK (status IN ('PREPARED', 'FINALIZED', 'ABORTED')),
    recovery_blocked boolean NOT NULL DEFAULT false,
    CHECK (NOT recovery_blocked OR status = 'PREPARED'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (user_id, conversation_id, thread_generation, target_summary_id)
        REFERENCES context_summary(user_id, conversation_id, thread_generation, summary_id)
);
CREATE UNIQUE INDEX uq_active_commit_intent
    ON context_commit_intent (user_id, conversation_id, thread_generation)
    WHERE status = 'PREPARED';
CREATE INDEX idx_commit_intent_run_id
    ON context_commit_intent (run_id, created_at ASC);
```
- **新增列必要性**：
  - `recovery_blocked` 是持久冻结标记；仅 PREPARED 可为 true。true 时拒绝自动恢复、新 Run 与新 Commit，直到 §5.3 人工对账退出；局部唯一索引仍覆盖此行。
  - `source_node` 与 `base_checkpoint_id` 用于在恢复时精确绑定并校验 LangGraph `pending_writes` 是否属于当前活跃 `Commit Intent`。
  - `output_digest_version`（冻结为 `'pending-output-v1'`）、`expected_output_channels`（去重升序的目标节点全部业务通道 + 确定性图边触发通道）与 `expected_output_digest`（对完整 `(channel, value)` 序列按 `pending-output-v1` 计算的 SHA-256，包含确定性图边值校验），用于**关闭 R8-01**。
  - `idx_commit_intent_run_id` 支持按 `run_id` 查询单次 Run 的全部历史 Commit（至多 2 次：`EPOCH_ADOPTION` + `TASK_COMPLETION`）。

### 2.3 `context_history_anchor`（单 `COMMITTED` 头 + 线性父链）
```sql
CREATE TABLE context_history_anchor (
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    anchor_revision integer NOT NULL CHECK (anchor_revision > 0),
    parent_anchor_revision integer,
    parent_frontier_hash text,
    checkpoint_id text NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    epoch_id integer NOT NULL CHECK (epoch_id >= 0),
    summary_id text,
    summary_content_hash text,
    hot_message_ids text[] NOT NULL,
    last_message_id text,
    serialization_version text NOT NULL DEFAULT 'history-frontier-v2',
    frontier_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('COMMITTED', 'SUPERSEDED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, conversation_id, thread_generation, anchor_revision),
    FOREIGN KEY (user_id, conversation_id, thread_generation, parent_anchor_revision)
        REFERENCES context_history_anchor(user_id, conversation_id, thread_generation, anchor_revision),
    FOREIGN KEY (user_id, conversation_id, thread_generation, summary_id)
        REFERENCES context_summary(user_id, conversation_id, thread_generation, summary_id),
    CHECK ((anchor_revision = 1) = (parent_anchor_revision IS NULL)),
    CHECK ((parent_anchor_revision IS NULL) = (parent_frontier_hash IS NULL)),
    CHECK ((epoch_id = 0) = (summary_id IS NULL))
);
CREATE UNIQUE INDEX uq_history_anchor_linear_chain
    ON context_history_anchor (user_id, conversation_id, thread_generation, COALESCE(parent_anchor_revision, 0));
CREATE UNIQUE INDEX uq_history_anchor_single_head
    ON context_history_anchor (user_id, conversation_id, thread_generation)
    WHERE status = 'COMMITTED';
```

### 2.4 `context_run_override`（含 `legacy_migrated` 标记）
```sql
CREATE TABLE context_run_override (
    override_id text PRIMARY KEY,
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    task_id text NOT NULL,
    generation integer NOT NULL CHECK (generation > 0),
    created_by_run_id text NOT NULL,
    last_used_run_id text NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    base_epoch_id integer NOT NULL CHECK (base_epoch_id >= 0),
    base_frontier_hash text NOT NULL,
    base_checkpoint_id text NOT NULL,
    summary_id text NOT NULL,
    summary_content_hash text NOT NULL,
    covered_message_ids text[] NOT NULL,
    remainder_message_ids text[] NOT NULL,
    override_frontier_hash text NOT NULL,
    bound_checkpoint_id text,
    published_revision integer,
    legacy_migrated boolean NOT NULL DEFAULT false,
    status text NOT NULL CHECK (status IN ('PREPARED', 'CHECKPOINT_BOUND', 'PUBLISHED', 'DISCARDED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (thread_id, thread_generation, task_id, generation),
    FOREIGN KEY (user_id, conversation_id, thread_generation, summary_id)
        REFERENCES context_summary(user_id, conversation_id, thread_generation, summary_id)
);
CREATE UNIQUE INDEX uq_active_task_override
    ON context_run_override (thread_id, thread_generation, task_id)
    WHERE status IN ('PREPARED', 'CHECKPOINT_BOUND');
```
- **新增列必要性**：`legacy_migrated` 用于在 Root/Child 恢复矩阵中精确区分“旧在线压缩迁移后尚无新 `active_override_id` 字段的合法绑定记录”与“非迁移路径下 Checkpoint 丢失引用的异常记录”（解决 P2-03）。

### 2.5 `agent_run_outcomes`（Run 终态持久化权威表、多 Commit 关联与服务端可观测 SSE 状态，关闭 R8-02 / R8-03 / R8-04）
- **`[已证实源码]` 现状缺口**：
  - [agent_runtime.py:1617-1630](../../app/runtime/agent_runtime.py#L1617-L1630) 的 `get_run` 仅查进程内 `self._records`（重启或跨实例即返回 `run_not_found`）；
  - `get_state`（[agent_runtime.py:1640-1670](../../app/runtime/agent_runtime.py#L1640-L1670)）返回会话当前 Task 视图，且新 Turn 会覆盖 Checkpoint 中的旧 `run_id`，不能重建任意历史 `run_id` 的终态；
  - [app/runtime/models.py:30-65](../../app/runtime/models.py#L30-L65) 定义 `RunView` 必含 13 项字段：`run_id`、`task_id`、`workflow_id`（与 `task_id` 同值）、`run_status`（`RunStatus` 6 态）、`task_status`（`TaskStatus` 8 态）、`final_answer`、`sources`、`error`、`model_call_usage`（`ModelCallUsage`）、`run_usage`（`RunUsage`）、`usage_complete`、`started_at`、`ended_at`（重建时必须将 JSONB 用量反序列化回 `ModelCallUsage` 与 `RunUsage` 数据类实例）；
  - [app/streaming/subscription.py:18-26](../../app/streaming/subscription.py#L18-L26) 中 `EventSubscription.publish` 返回 `None`，仅调用 `self._queue.put_nowait(event)`（队满则置 `slow=True` 并 `close()`），**无客户端 ACK 机制**，服务端无法证明客户端实际收到事件。
- **`[V7-03 计划实现]` 完整持久化表（纳入规划迁移 `012`，同库单事务与 TX #1 / TX #2 协同）**：
```sql
CREATE TABLE agent_run_outcomes (
    run_id text PRIMARY KEY,
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    task_id text NOT NULL,
    execution_mode text NOT NULL DEFAULT 'NORMAL' CHECK (execution_mode IN ('NORMAL', 'RESUME', 'RECONCILE')),
    task_run_seq integer NOT NULL CHECK (task_run_seq > 0),
    workflow_id text NOT NULL CHECK (workflow_id = task_id),
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    -- 三维严格分离：Execution State / Context Commit State / Server-side SSE Publish State
    execution_status text NOT NULL CHECK (execution_status IN (
        'RUNNING', 'PAUSED', 'WAITING_INPUT', 'WAITING_APPROVAL',
        'COMMIT_PENDING', 'COMPLETED', 'FAILED', 'REJECTED'
    )),
    task_status text NOT NULL CHECK (task_status IN (
        'running', 'paused', 'needs_input', 'waiting_approval',
        'completed', 'rejected', 'failed', 'superseded'
    )),
    context_commit_status text NOT NULL CHECK (context_commit_status IN (
        'NONE', 'PENDING', 'COMMITTED', 'FAILED'
    )),
    -- 严格限定为服务端可观测的发布状态（绝不宣称客户端已收到，关闭 R8-04）
    sse_publish_status text NOT NULL DEFAULT 'NOT_ATTEMPTED' CHECK (sse_publish_status IN (
        'NOT_ATTEMPTED', 'UNKNOWN', 'ENQUEUED', 'INCOMPLETE'
    )),
    -- 多 Commit 独立槽位：保护已提交的 EPOCH_ADOPTION 事实不被后续失败覆盖（关闭 R8-03）
    adoption_commit_id text,
    adoption_anchor_revision integer,
    completion_commit_id text,
    completion_anchor_revision integer,
    active_commit_id text,
    final_answer text,
    sources jsonb NOT NULL DEFAULT '[]'::jsonb,
    error jsonb,
    model_call_usage jsonb NOT NULL DEFAULT '{"model_attempts": 0}'::jsonb,
    run_usage jsonb NOT NULL DEFAULT '{"tool_calls": 0, "active_elapsed_ms": 0}'::jsonb,
    usage_complete boolean NOT NULL DEFAULT false,
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    reconciled_at timestamptz,
    reconciliation_note text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (adoption_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
        REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (completion_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
        REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (active_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
        REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    CHECK ((adoption_commit_id IS NULL) = (adoption_anchor_revision IS NULL)),
    CHECK ((completion_commit_id IS NULL) = (completion_anchor_revision IS NULL))
);
CREATE INDEX idx_run_outcomes_owner_task
    ON agent_run_outcomes (user_id, conversation_id, task_id, started_at DESC);
```
- **多 Commit 与 `agent_run_outcomes` 关系契约（关闭 R8-03）**：
  1. 单次 Run（`run_id`）至多产生 2 个 `context_commit_intent` 行（由 `idx_commit_intent_run_id` 保存完整历史）：可选的 `EPOCH_ADOPTION` 与可选的 `TASK_COMPLETION`，受 `confirm_adoption` 屏障与 `uq_active_commit_intent` 约束永不并发处于 `PREPARED`。
  2. `adoption_commit_id` 与 `adoption_anchor_revision` 一旦在 `EPOCH_ADOPTION` TX #2 提交即**不可逆保留**，绝不因后续 Specialist 失败、预算耗尽或 `TASK_COMPLETION` 失败而被清空或改写为 `NONE`。
  3. `active_commit_id` 仅在存在活跃 `PREPARED` Intent 时指向该 `commit_id`（TX #2 成功或 Intent `ABORTED` 后置 `NULL`）。
  4. `context_commit_status` 聚合不变量：
     - `NONE`：尚未发起任何 Commit；
     - `PENDING`：`active_commit_id IS NOT NULL`（存在待决 `PREPARED` Intent）；
     - `COMMITTED`：无活跃/失败 Commit，且 `adoption_anchor_revision IS NOT NULL` 或 `completion_anchor_revision IS NOT NULL`（**即使后续 Specialist 失败使 `execution_status = 'FAILED'`，只要未发起失败的 `TASK_COMPLETION` Intent，仍保持 `context_commit_status = 'COMMITTED'`！**）；
     - `FAILED`：最近一次 Commit Intent 已 `ABORTED` 且指针为空；已提交 adoption 字段保留。
- **独立双维状态组合与 `RunView` 兼容映射表（关闭 R8-03；重建时反序列化 `ModelCallUsage`/`RunUsage`）**：

| `context_commit_status` | `execution_status` | `task_status` | 映射 `RunView.run_status` / `task_status` | DB 字段变化与允许操作（续跑 / 重试 / 人工对账） |
| --- | --- | --- | --- | --- |
| `NONE` | `RUNNING` | `running` | `RUNNING` / `RUNNING` | 正常执行中；允许继续执行，拒绝并发新 Run |
| `COMMITTED` | `RUNNING` | `running` | `RUNNING` / `RUNNING` | `EPOCH_ADOPTION` TX #2 已提交（`adoption_commit_id`/`adoption_anchor_revision` 非空），下游 Specialist 执行中；若进程崩溃按 §5.3 状态 5a 收敛 |
| `PENDING` | `RUNNING` | `running` | `RUNNING` / `RUNNING` | `EPOCH_ADOPTION` TX #1 已写 `active_commit_id`，等待 Superstep 1 落盘与屏障 TX #2 |
| `PENDING` | `COMMIT_PENDING` | `running` | `FAILED` / `FAILED` + `error.code="context_commit_pending"`，其余标识见下方契约 | 可逆保守投影；TX #2 尚未确认，禁止新业务推进，须先对账 |
| `COMMITTED` | `COMPLETED` | `completed` | `COMPLETED` / `COMPLETED` | 终态（包含对账成功）；允许下一轮新 Task |
| `COMMITTED` | `REJECTED` | `rejected` | `COMPLETED` / `REJECTED` *(与 `agent_runtime.py:1354-1357` 一致)* | 终态（业务拒绝非引擎故障）；允许下一轮新 Task |
| `COMMITTED` | `FAILED` | `failed` | `FAILED` / `FAILED` + 实际业务/模型/中断 `error` + `context_commit_status="COMMITTED"` | 保留 adoption 槽位；旧 run_id 不可续跑。仅无活跃审批冲突阻断、无活跃 Intent 且完成旧 Run 对账时，可在已采纳 Epoch 上请求新 Run；准入还须通过 §4.3.1。 |
| `NONE` / `COMMITTED` | `PAUSED` / `WAITING_INPUT` / `WAITING_APPROVAL` | `paused` / `needs_input` / `waiting_approval` | 1:1 映射 `PAUSED` / `WAITING_INPUT` / `WAITING_APPROVAL` | 挂起态（保留是否已提交 adoption）；按既有 `continue` / HITL `resume` 契约创建新 `run_id` 沿用原 `task_id` |
| `NONE` | `FAILED` | `failed` | `FAILED` / `FAILED` | 终态；普通重试须无活跃审批阻断、无活跃 Intent 且旧 Run 已权威收敛，并通过 §4.3.1。 |
| `FAILED` | `FAILED` | `failed` | `FAILED` / `FAILED` + `error.code="context_commit_aborted"` | `ABORTED` 可安全发起新 Run 重试；已提交 adoption 字段保留 |
| `PENDING` | `FAILED` | `failed` | `FAILED` / `FAILED` + `error.code="context_commit_rejected"`，其余标识见下方契约 | 可逆保守投影；Intent 为 `PREPARED` 且 `recovery_blocked=true`，指针保留；仅人工对账可解除阻断 |

**客户端契约（R13-01，方案 C，计划实现）**：保持现有 13 字段 `RunView`，在上述两种保守投影的 `error` 对象中同时返回 `context_commit_status="PENDING"` 和 `reconcilable=true`；这两个字段是公开响应的一部分，不是新增顶层 RunView 字段。`FAILED` 只有在此组合下可逆，客户端不得把它缓存为不可逆终态或停止权威轮询；普通 `FAILED`、`ABORTED` 不带该组合且不可逆。冻结时重复 `get_run` 对未变化的 PG 快照返回同一投影、同一 `run_id` / `task_id`，禁止新 Run 和新 Commit。解除后同一身份继续，`get_run` 按实际持久状态返回 `RUNNING/RUNNING`（adoption）或上述 `context_commit_pending` 投影（completion），随后返回真实终态；解除过程不得以空中间状态暗示已完成。查询只读，存储不可用时返回可重试错误，不伪造状态。对账成功的持久 `reconciled_at` 可作为独立诊断信息，非客户端判断正确性的必需字段。

审批冲突独立于上述可逆投影：受身份校验的会话阻断查询从 PG 读取活跃阻断及状态、版本和关联标识；准入被阻断返回 `approval_interrupt_conflict`，存储不可用返回 `state_unavailable`，不得由旧 Run 状态或缓存推断放行。普通 FAILED/NONE 和 FAILED/COMMITTED 重试一律以无活跃审批冲突阻断、无活跃 Intent 和旧 Run 已权威收敛为前提。

退款成功对账专用的 `run_interrupted_reconcile_required` 是不可逆旧 Run 的失败记录，不授予普通重试；原 Task 必须按 §5.3 受控 reconcile。成功退款本身不改变 Commit 状态或 RunView 为完成。

**四维单调性**：内部 execution 是有向状态机，冻结专门允许 `FAILED/PENDING → RUNNING/PENDING` 或 `COMMIT_PENDING/PENDING`，普通终态不可逆；单个 Intent 的 Commit 状态只允许 `PREPARED → FINALIZED / ABORTED`，冻结标记可受控 true → false，聚合 `context_commit_status` 可因后续新 Intent 从 COMMITTED 到 PENDING，已提交 Anchor 和槽位不可回退。公开投影在带上述标识时允许 FAILED → RUNNING / FAILED(PENDING) → 最终状态，其余 FAILED 不可逆。SSE 状态是单次终态序列发布窗口的聚合证据：`NOT_ATTEMPTED → UNKNOWN → ENQUEUED | INCOMPLETE`，已定格结果不可回退；不表示客户端接收，不得重新发布来消除未知。可对账失败后续权威对账保留原发布诊断，不回退为 `NOT_ATTEMPTED`。

人工对账及其后台恢复期间无论本进程是否存在活跃 task，`get_run` 一律跳过内存缓存查 PG；仅恢复为普通在线执行且缓存已与提交状态同步后，才适用下方活跃缓存规则。原 Run 在线执行后的普通故障仍按状态机落为不可逆终态。

- **数据库权威与内存 `_records` 缓存契约（已关闭核心问题）**：
  1. **PostgreSQL 唯一权威**：`agent_run_outcomes` 是所有已结束、挂起、`COMMIT_PENDING` 或不确定 Run 的唯一权威来源；进程内 `self._records` 仅作活跃流式订阅与在途运行期缓存。
  2. **精确 `get_run` 读取顺序**：仅当 `run_id in self._records` 且该记录在本进程仍在途活跃执行（`record.task is not None and not record.task.done() and record.ended_at is None and record.context.thread_id not in self._uncertain`）时返回内存 `RunView`（先验 `(user_id, conversation_id)`）；其余全部情况（含 `ended_at is not None`、`_uncertain`、跨实例、重启后）均跳过 `_records` 按 `(run_id, user_id, conversation_id)` 直查 PG `agent_run_outcomes` 并反序列化重建完整 13 字段 `RunView`（不匹配返回 `run_not_found`）。
  3. **服务端 SSE 发布状态语义（关闭 R8-04）**：
     - 四态定义与转换见 §4.4：`NOT_ATTEMPTED` 仅在发布窗口前；`UNKNOWN` 为屏障已落盘但序列结果未确认；`ENQUEUED` 为完整序列成功入队且未被满队关闭清空；`INCOMPLETE` 为明确至少一事件未入队或触发满队清空。均不证明客户端收到。

---

### 2.6 `[V7-03 计划实现]` `approval_conflict_blocks`

```sql
ALTER TABLE agent_run_outcomes
  ADD CONSTRAINT outcome_binding_identity_unique UNIQUE (run_id, user_id, conversation_id, thread_id, thread_generation, task_id);
CREATE TABLE approval_conflict_blocks (
    block_id uuid PRIMARY KEY,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    task_id text NOT NULL,
    old_run_id text NOT NULL,
    adoption_commit_id text,
    adoption_anchor_revision integer CHECK (adoption_anchor_revision > 0),
    conflict_type text NOT NULL,
    evidence_summary jsonb NOT NULL CHECK (jsonb_typeof(evidence_summary) = 'object'),
    status text NOT NULL CHECK (status IN ('ACTIVE', 'RECONCILING', 'RESOLVED', 'TERMINATED')),
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    FOREIGN KEY (old_run_id, user_id, conversation_id, thread_id, thread_generation, task_id)
      REFERENCES agent_run_outcomes(run_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (adoption_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
      REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    CHECK ((adoption_commit_id IS NULL) = (adoption_anchor_revision IS NULL)),
    CHECK ((status IN ('ACTIVE', 'RECONCILING') AND closed_at IS NULL) OR
           (status IN ('RESOLVED', 'TERMINATED') AND closed_at IS NOT NULL))
);
CREATE UNIQUE INDEX uq_approval_conflict_active_thread ON approval_conflict_blocks(thread_id, thread_generation)
    WHERE status IN ('ACTIVE', 'RECONCILING');
```

身份三元组必须在持 Lease 的事务中与 `sessions` 同一行核对；独立外键本身不足以证明三者对应。证据摘要仅存可核验的 Approval、ToolCall、operation_id 标识、版本和冲突原因，或经权威审批及退款表关联查询，不复制大对象。原 Run 的 Task、会话必须逐项核验；有 Adoption 时核验 Intent、Anchor 及其 ID/revision，两个字段均非空；无 Adoption 时两字段均为空并核验 outcome 同样为空。索引只兜底并发，不替代 Lease。终止记录永久保留，作为原 Task 和审批恢复禁止的权威墓碑。

`OPERATION_CONFLICT` 同样写入此表，`conflict_type` 和证据记录明确可验证的退款关联矛盾；沿用上述可空配对 CHECK，未知不得伪造冲突。

活动 `approval_conflict_blocks` 或适用终止墓碑存在时，禁止新建或推进 Reconcile 绑定；持 Lease 核验阻断与墓碑后才能接管，证据不足维持阻断。

### 2.7 `[V7-03 计划实现]` reconcile_run_bindings
`reconcile-binding-v1` 的字段、编码和既有向量保持不变；新增 source_application_id 不加入该版本摘要，复合外键与运行时权威交叉校验强制审批和退款的申请身份一致。绑定事务额外核验 source 与 reconcile 两侧 Outcome 的 thread 和 generation 均等于当前 ACTIVE 世代及 Lease 世代，任何不一致拒绝。摘要不承担世代认证。

本节选择独立 `reconcile_run_bindings` 表，并在 `agent_run_outcomes` 增加不可变的 `execution_mode`，取值仅 `NORMAL`、`RESUME`、`RECONCILE`。对比直接扩展 Outcome，独立表避免普通 Run 带大量可空退款字段及 PostgreSQL NULL 唯一性陷阱；代价是需要跨表约束与固定锁序。两表均为规划，现有 Runtime 尚未持久化这些信息；问题关闭待独立复审。

下列为计划实现的关系约束；触发器及迁移 DDL 须在实施期经真实 PG 验证：

```sql
ALTER TABLE agent_run_outcomes
  ADD CONSTRAINT outcome_task_sequence_unique UNIQUE (user_id, conversation_id, thread_generation, task_id, task_run_seq);
CREATE UNIQUE INDEX outcome_task_completed_unique
  ON agent_run_outcomes (user_id, conversation_id, thread_generation, task_id)
  WHERE execution_status = 'COMPLETED' AND context_commit_status = 'COMMITTED';

CREATE TABLE reconcile_run_bindings (
  reconcile_run_id text PRIMARY KEY,
  source_run_id text NOT NULL UNIQUE,
  user_id text NOT NULL,
  conversation_id text NOT NULL,
  thread_id uuid NOT NULL,
  thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
  task_id text NOT NULL,
  operation_id uuid NOT NULL UNIQUE,
  source_approval_id uuid NOT NULL,
  source_application_id uuid NOT NULL,
  source_call_id text NOT NULL,
  expected_call_digest text NOT NULL,
  binding_digest text NOT NULL,
  checkpoint_ns text NOT NULL,
  checkpoint_id text NOT NULL,
  FOREIGN KEY (thread_id) REFERENCES thread_lifecycle_generations (thread_id) ON DELETE RESTRICT,
  FOREIGN KEY (reconcile_run_id, user_id, conversation_id, thread_id, thread_generation, task_id)
    REFERENCES agent_run_outcomes (run_id, user_id, conversation_id, thread_id, thread_generation, task_id),
  FOREIGN KEY (source_run_id, user_id, conversation_id, thread_id, thread_generation, task_id)
    REFERENCES agent_run_outcomes (run_id, user_id, conversation_id, thread_id, thread_generation, task_id),
  FOREIGN KEY (operation_id, source_application_id, user_id, conversation_id, thread_id, thread_generation)
    REFERENCES refund_requests (operation_id, application_id, user_id, conversation_id, thread_id, thread_generation),
  FOREIGN KEY (source_approval_id, source_application_id, user_id, conversation_id, thread_id, thread_generation)
    REFERENCES approvals (approval_id, application_id, user_id, conversation_id, thread_id, thread_generation),
  CHECK (source_run_id <> reconcile_run_id)
);
```

类型核查：`001` 的 session 标识为 text、thread 为 uuid；`004` 的 operation 和 approval 标识为 uuid、call 为 text；`005` 检查 subject 中 task/workflow 为非空字符串。以上 DDL 的对应列类型与这些迁移一致；`agent_run_outcomes` 与绑定均为规划表，尚未在 PostgreSQL 执行迁移验证。

摘要编码 `reconcile-binding-v1`：以对象字段 `version`、`reconcile_run_id`、`source_run_id`、`user_id`、`conversation_id`、`thread_id`、`task_id`、`operation_id`、`source_approval_id`、`source_call_id`、`expected_call_digest`、`checkpoint_ns`、`checkpoint_id` 为输入；UUID 使用标准小写连字符形式，其余字符串 Unicode NFC，使用 UTF-8、`ensure_ascii=False`、`sort_keys=True` 和紧凑分隔符 `(',', ':')` 编码 JSON 后计算 SHA-256 小写十六进制。实施时须验证跨实现测试向量与 §8 的约束。

使用项目 `.venv` Python 实算的单组正向向量（不代替跨实现验证）：

```json
{"checkpoint_id":"cp","checkpoint_ns":"child","conversation_id":"c","expected_call_digest":"abc","operation_id":"00000000-0000-0000-0000-000000000002","reconcile_run_id":"r2","source_approval_id":"00000000-0000-0000-0000-000000000003","source_call_id":"call","source_run_id":"r1","task_id":"t","thread_id":"00000000-0000-0000-0000-000000000001","user_id":"u","version":"reconcile-binding-v1"}
```

UTF-8 字节的 SHA-256：`290bd220bd20d01798ba1b3a271c76c564cba2ed2980506b0e7dcbd8a2ffeca0`。校验方须对每个字符串先做 NFC 后计算；仅 Unicode 表示形式不同但 NFC 相同不应拒绝。若规范化后任一绑定字段改变而摘要未同步更新，比较必须失败；重新计算的摘要也须同权威绑定及业务记录交叉校验。

触发器约束待实施验证：禁止修改模式、任务序号和所有绑定身份字段，禁止删除绑定；在 Outcome 与绑定两侧设置 `DEFERRABLE INITIALLY DEFERRED` 约束触发器，提交时检查每个 RECONCILE 恰有一条绑定、每个其他模式没有绑定。验证须覆盖插入次序、删除与更新，以及并发事务，不能仅以应用层检查代替。

- 绑定包含 `reconcile_run_id` 主键、非空且各自唯一的 `source_run_id` 与 `operation_id`，以及非空 `task_id`、`thread_id`、`user_id`、`conversation_id`、`source_approval_id`、`source_call_id`、`expected_call_digest`、`binding_digest`、`checkpoint_ns`、`checkpoint_id`。摘要的版本和规范编码须在实施前冻结，不能将用户输入或模型 State 当权威身份。不可删除绑定或在终态后重建；重试读取原绑定。
- 绑定以 thread_id 外键引用永久世代权威行，持 Lease 事务锁定 Session 并核验 user、conversation、thread 和 generation；两条复合外键强制原 Run 与新 Run 的完整身份和世代一致。双向延迟触发器保证 RECONCILE 恰有一个绑定，受限角色不得绕过。
- 创建和接管时以审批及退款申请的权威数据交叉核验绑定、原调用摘要和 checkpoint 引用；缺失或不一致则阻断并人工对账。唯一冲突后回滚当前事务，在仍有效的 Lease 保护下重读既有绑定，复用该 Run 或返回终态；不得再生成另一条绑定。执行中 `RefundRecoveryContext`、scope、已验证结果与权限由后端临时构造，不能直接信任 Checkpoint 中的身份。
- `agent_run_outcomes.task_status` 是该 Run 结束时的快照：原 Run 的 `FAILED` 不可回写。原 Task 权威状态以同一 Task 的有效完成记录为准：先核验活动阻断和终止墓碑；无阻断时存在经 TX #2 提交的 `COMPLETED/COMMITTED` 完成记录则为 completed，否则按受 Lease 保护的任务执行顺序读取最新有效 Run。该顺序须以持久化、事务内分配的单调序号定义，不用时间戳或 UUID 排序；同 Task 最多一个有效完成记录。阻断时返回阻断状态而非猜测 completed。

## 3. 完整状态机

SSE 发布诊断的四态单调性遵循 §2.5 与 §4.4：`NOT_ATTEMPTED → UNKNOWN → ENQUEUED | INCOMPLETE`，终态不回退；后续权威对账保留原诊断。

Adoption 的已提交槽位始终配对；Completion 同理。两种 TX #1 均只设置 active 指针，TX #2 才同时设置对应 ID 和 revision 并清空指针。

| Adoption 阶段 | Intent / active | adoption ID / revision | outcome 与动作 |
| --- | --- | --- | --- |
| TX #1 数据库回滚 | 不存在新 Intent / 原值 | 原值，通常均 NULL | 无协议 ABORT 记录；按原状态重新准入 |
| TX #1 提交 | PREPARED / cid | NULL / NULL | RUNNING / PENDING；等待 Checkpoint |
| 安全 ABORT 提交 | 永久 ABORTED / NULL | NULL / NULL | FAILED / FAILED；保留错误与记录 |
| TX #2 提交 | FINALIZED / NULL | cid / revision | RUNNING / COMMITTED；下游失败也保留 |
| 证据不足 | PREPARED 冻结 / cid | NULL / NULL | FAILED / PENDING；禁止推测 ABORT |

安全 ABORT 只在同一 fenced 事务证明 base 未变、无目标常规写入且 NULL_TASK_ID 合规后执行，不得删除写入制造条件。重复 ABORT 校验身份并返回原 ABORTED 结果；ABORT 和 TX #2 按同一锁序锁 Intent，均以 PREPARED 状态 CAS，先提交者唯一获胜，另一个锁后读取终态而不反向改写。ABORT 后旧 Run 保持终态；只有新 Run 经完整准入、安全重验和新 commit_id 才可重发 Adoption。

Reconcile 的 `execution_mode` 自创建后不可变；原 Run 的 FAILED 是不可逆历史，原 Task 状态按 §2.7 的阻断、完成记录及 `task_run_seq` 顺序判断。创建前、创建后、Graph 启动前、查询前、查询后、TX #1 后、TX #2 后、SSE 前、可重试故障与双实例竞争的十阶段按 §5.3 执行，重入首先查绑定并复用原 Run。

孤立 RUNNING/NONE 与 RUNNING/COMMITTED、以及审批恢复入口，均先按 §5.3 对原 Task 退款副作用分类；只有确定无操作或无副作用才进入 Interrupt 四分类。成功进入专用 reconcile，未知保持原状，冲突持久阻断。

审批阻断只允许 `ACTIVE → RECONCILING → RESOLVED/TERMINATED`，处理中证据未知仍为 RECONCILING；ACTIVE 也可在同一次人工事务直接经验证结案。活动两态均拒绝普通新 Run、continue 和审批 resume；已解除不更改旧 Run 终态或已提交 Anchor。TERMINATED 永久禁止该 Task、原审批及其 Interrupt 的任何恢复，准入逐次核验墓碑；只有权威确认该 Task 已安全终结、审批及退款无待执行或未知副作用且后续新 Task 不引用原 Task/审批/operation 时才允许新 Task，否则保留活动阻断。所有转换持 Lease、锁序与版本 CAS，成功行数为 1；重复请求读回同一权威结果。

1. **Commit Intent（3 态）**：`PREPARED → FINALIZED`（单 PG 事务 TX #2 原子推进 Anchor 并终结）或 `PREPARED → ABORTED`（**仅当**完整 Checkpoint 仍为 `base` **且** `pending_writes` 不含任何改变 Frontier 的节点写入时才允许废弃）。
2. **Task-scoped Override（4 态）**：`PREPARED → CHECKPOINT_BOUND → PUBLISHED / DISCARDED`（`PUBLISHED`/`DISCARDED` 不可逆；`generation` 永不复用；`uq_active_task_override` 保证同 Task 同时至多一个活跃 Override）。
3. **Session Lease（2 态）**：`RELEASED ⇄ ACTIVE`；锁定 `thread_lifecycle_generations` 并核验当前 ACTIVE 世代后获取租约，同世代每次获取递增 token，跨世代使用完整 `(thread_id, thread_generation, fencing_token)` 身份。
4. **Durable Run Outcome（`agent_run_outcomes` 完整生命周期与多 Commit 故障状态矩阵，关闭 R8-02 / R8-03）**：

| 当前 `(execution, commit)` | 触发事件 / 异常场景 | 目标 `(execution, commit)` | 目标 `task_status` | 事务边界与对账规则 |
| --- | --- | --- | --- | --- |
| （新建） | Run 受理获取 Lease 后、`ainvoke` 启动前 | `(RUNNING, NONE)` | `running` | 单事务插入 `agent_run_outcomes`（验 Lease）；**创建失败立即中止提交，不进入 Graph/Checkpoint** |
| `(RUNNING, NONE)` | `supervisor` TX #1 写 `EPOCH_ADOPTION` Intent | `(RUNNING, PENDING)` | `running` | 同 PG 事务锁定 outcome，验身份，**仅**置 `active_commit_id=$cid`；已提交槽位双 NULL，断言 `rowcount == 1` |
| `(RUNNING, PENDING)` | `confirm_adoption` TX #2 提交 `EPOCH_ADOPTION` | `(RUNNING, COMMITTED)` | `running` | 同事务置 `adoption_commit_id=$cid, adoption_anchor_revision=$rev, active_commit_id=NULL` 并断言 `rowcount == 1` |
| `(RUNNING, NONE / COMMITTED)` | `run_finish` TX #1 写 `TASK_COMPLETION` Intent | `(COMMIT_PENDING, PENDING)` | `running` | 同事务仅置 `active_commit_id=$cid`，保留已提交 Adoption，Completion 槽位双 NULL，断言 `rowcount == 1` |
| `(COMMIT_PENDING, PENDING)` | `TASK_COMPLETION` TX #2 单事务成功（正常或对账） | `(COMPLETED / REJECTED, COMMITTED)` | `completed` / `rejected` | **终态**；TX #2 锁定 outcome 验身份/task/`active_commit_id`/状态并断言 `rowcount == 1`（否则整事务回滚），置 `completion_anchor_revision=$rev, active_commit_id=NULL` 并落盘 13 字段 `RunView` |
| `(COMMIT_PENDING, PENDING)` | TX #2 重复执行（幂等重试） | 保持 `(COMPLETED / REJECTED, COMMITTED)` | 不变 | 若 `Intent == FINALIZED` 且对应槽位已提交且 `active_commit_id IS NULL`，幂等返回成功 |
| `(COMMIT_PENDING, PENDING)` 或 `(RUNNING, PENDING)` | 恢复确认 `aput_writes` 未落盘，Intent 置 `ABORTED` | `(FAILED, FAILED)` | `failed` | **终态**；同事务更新 outcome 置 `active_commit_id=NULL` 并断言 `rowcount == 1`（若此前 `adoption_commit_id` 已提交仍保留），`error.code="context_commit_aborted"` |
| `(COMMIT_PENDING, PENDING)` 或 `(RUNNING, PENDING)` | 恢复预检无法证明写入完整 | `(FAILED, PENDING)` | `failed` | Intent 仍 `PREPARED`，`recovery_blocked=true`，指针保留；`error.code="context_commit_rejected"`，仅人工对账退出 |
| 任意活跃态 | TX #2 发现 outcome 缺失或身份/task/commit 冲突 | （整事务回滚） | （不变） | `rowcount != 1` 强制回滚整个 TX #2，抛 `GraphProtocolError("Run outcome mismatch")`，绝不单独推进 Anchor |
| `(RUNNING, NONE / COMMITTED)` | 任务挂起（`NEEDS_INPUT` / `WAITING_APPROVAL` / `PAUSED`） | `(WAITING_INPUT / WAITING_APPROVAL / PAUSED, 保持原值)` | 对应挂起态 | 单事务更新 outcome（含当前用量与 `ended_at`），**保持原 `context_commit_status`（`NONE` 或 `COMMITTED`）与 `adoption_*` 字段不变** |
| `(RUNNING, NONE)` | Adoption 前节点/模型/预算失败（不建 Intent） | `(FAILED, NONE)` | `failed` | **终态**；落盘 `error` 与 `usage_complete` |
| **`(RUNNING, COMMITTED)`** | **Adoption 已提交后，下游 Specialist/模型/预算失败** | **`(FAILED, COMMITTED)`** | **`failed`** | **终态（关闭 R8-03）**：**保留 `context_commit_status='COMMITTED'`、`adoption_commit_id`、`adoption_anchor_revision`**，落盘实际 `error`、`usage`、`ended_at`，绝不覆写为 `NONE` |
| `(RUNNING, COMMITTED)` | Adoption 已提交且无活跃 Intent 后崩溃 | 依 §5.3 四分类 | 对应状态 | 仅 ABSENT_CONFIRMED 允许普通重试；PRESENT_VALID 等待审批；PRESENT_CONFLICT 人工对账；UNKNOWN 保持原状态并拒绝推进。 |
| `(RUNNING, NONE)` | Runtime 崩溃遗留孤立 `RUNNING`（无活跃 Intent） | 依 §5.3 四分类 | 对应状态 | 无 Adoption 不代表无 HITL；保留 NONE 和两个空 adoption 字段，UNKNOWN 保持 RUNNING 并阻断新 Run。 |
| 任意 | 对账过程中再次崩溃 | （保持 PG 已提交态） | （保持） | Lease 过期后新实例从 PG 权威表幂等重入对账，不产生悬挂提交 |

---

## 4. Commit Intent 正确提交时序、Supervisor Adoption 屏障与 SSE 交付顺序（关闭 P1-02、P2-01、P3-01）

### 4.1 真实图拓扑与各节点职责（`[已证实源码]` vs `[V7-03 计划实现]`）
- **`[已证实源码]` 现有图拓扑**（[app/graph/builder.py:38-43](../../app/graph/builder.py#L38-L43)、[app/graph/router.py:25-43](../../app/graph/router.py#L25-L43)）：
  - `create_turn_state`（[app/graph/state.py:95](../../app/graph/state.py#L95)）初始化 `HumanMessage(id=f"user:{context.run_id}")` 并写入 `public_message_metadata`（`task_status="running"`）。
  - `supervisor`（[app/graph/nodes/supervisor.py:204-243](../../app/graph/nodes/supervisor.py#L204-L243)）在 `context_adoption plan` 非空时产出 `{context_ref, RemoveMessage, public_message_metadata}` 并调用 `route_node`。
  - `response_node`（[app/graph/nodes/response.py:8-26](../../app/graph/nodes/response.py#L8-L26)）**不调用模型，也不创建 `HumanMessage`**；它仅读取已生成的 `state["final_answer"]`（由 `supervisor`、`clarification` 或 `result_aggregator` 写入），追加 `AIMessage(content=answer, id=f"assistant:{state['run_id']}")` 并记录 `task_status="running"`。
  - **错误分支**（[app/graph/router.py:27-28](../../app/graph/router.py#L27-L28)）：`supervisor` 出现 `state["error"]` 时经 `route_after_supervisor` **直接路由至 `run_finish`**（绕过 `response_node`，最终 `task_status=FAILED`，不进入已确认公开历史）。
  - `run_finish_node`（[app/graph/nodes/run_finish.py:30-38](../../app/graph/nodes/run_finish.py#L30-L38)）将该 `task_id` 下所有 `public_message_metadata` 的 `task_status` 更新为最终状态（`completed` / `rejected` / `needs_input` / `failed`）。

### 4.2 `[V7-03 计划实现]` Supervisor Adoption 图内屏障（关闭 P1-02）
将主图边改造为：
`START → supervisor → confirm_adoption → (route_after_supervisor) → order / refund / knowledge / clarification / response / run_finish`
- **为什么需要 `confirm_adoption` 屏障节点**：`route_after_supervisor` 是同步条件路由函数，不能等待异步 PG 事务；`_confirm_context` 位于整个 `ainvoke` 结束之后。若无图内屏障，`supervisor` 创建 `EPOCH_ADOPTION` Intent 后，同一次 `ainvoke` 末尾的 `run_finish` 又需要创建 `TASK_COMPLETION` Intent，必然与 `uq_active_commit_intent` 冲突。
- **精确执行顺序（`durability="sync"`，`agent_runtime.py:1323`）**：
  1. **Superstep 1（`supervisor`）**：若 `context_adoption plan` 非空，校验 `hot == plan["messages"]` 并算得完整返回字典 `node_output` 后，构造完整有序写入列表 `expected_writes = sorted([*node_output.items(), ("branch:to:confirm_adoption", None)], key=lambda x: x[0])`，执行 **TX #1**（单 PG 事务内：锁定 Lease 验 Token + 写入 `context_commit_intent(commit_kind='EPOCH_ADOPTION', source_node='supervisor', output_digest_version='pending-output-v1', expected_output_channels=[c for c, _ in expected_writes], expected_output_digest=pending_output_digest_v1(expected_writes), status='PREPARED')` + `SELECT ... FOR UPDATE` 锁定 `agent_run_outcomes(run_id)` 置 `active_commit_id=$cid, context_commit_status='PENDING'` 并断言 `rowcount == 1`）；随后返回 `node_output`。LangGraph 在 Superstep 1 结束前同步执行 `FencedPostgresSaver.aput_writes` + `aput` 落盘 Supervisor Checkpoint。
  2. **Superstep 2（`confirm_adoption`，纯确定性异步屏障节点，无 LLM / 无工具）**：
     - 若 `runtime.context.context_adoption is None`：直接返回 `{}`（零开销透传）。
     - 若 `runtime.context.context_adoption is not None`：读取 Saver 已提交的 Superstep 1 快照，重算 `recomputed_frontier`，核验匹配 `EPOCH_ADOPTION` Intent 后执行 **TX #2**（单 PG 事务原子推进 Anchor `N → N+1`、`ContextRevision → APPLIED`、`Override → PUBLISHED`、`agent_run_outcomes` 置 `context_commit_status='COMMITTED', adoption_commit_id=$cid, adoption_anchor_revision=$target_rev, active_commit_id=NULL` 断言 `rowcount == 1`、`Intent → FINALIZED`）。
     - **失败阻断**：若 TX #2 失败（DB 异常、`rowcount != 1` 或 `StaleFencingTokenError`），`confirm_adoption` 直接抛异常中止 `ainvoke`，**物理阻断 `route_after_supervisor`、所有 Specialist 与 `run_finish` 执行**。
     - **恢复幂等**：若在 Superstep 1 落盘后、Superstep 2 完成前崩溃，重启对账先执行 TX #2 幂等完成 Finalize；若图恢复重入 `confirm_adoption`，见 `Anchor == N+1` 且无活跃 `EPOCH_ADOPTION` Intent 则幂等返回 `{}`。
  3. **Superstep 3+（`route_after_supervisor` → Specialist / `response` → `run_finish`）**：此时 `EPOCH_ADOPTION` Intent 已终结，无任何活跃 Intent；若下游失败，`agent_run_outcomes` 置 `execution_status='FAILED'` 并**保留 `context_commit_status='COMMITTED'` 与 `adoption_commit_id`/`adoption_anchor_revision`**。
  4. **最终 Superstep（`run_finish`）**：仅当 `status in (COMPLETED, REJECTED)`（`FAILED` 与 `NEEDS_INPUT` 不改变已确认公开历史，不建 Intent）时，在算得固定 8 通道 `node_output` 及 `target_frontier_hash` 后，构造 `expected_writes = sorted(node_output.items(), key=lambda x: x[0])`（`run_finish → END` 零边通道），执行 **TX #1**（单 PG 事务内：锁定 Lease 验 Token + 写入 `context_commit_intent(commit_kind='TASK_COMPLETION', source_node='run_finish', output_digest_version='pending-output-v1', expected_output_channels=[c for c, _ in expected_writes], expected_output_digest=pending_output_digest_v1(expected_writes), status='PREPARED')` + `SELECT ... FOR UPDATE` 锁定 `agent_run_outcomes(run_id)` 推进为 `execution_status='COMMIT_PENDING', context_commit_status='PENDING', active_commit_id=$cid` 并断言 `rowcount == 1`），随后返回 `node_output` 由 `FencedPostgresSaver` 同步落盘。

### 4.3 单 PG 事务原子 Anchor 更新（TX #2）

**第十九轮锁序权威修订**：`thread_lifecycle_generations → sessions → session_leases → approval_conflict_blocks → context_commit_intent → context_history_anchor → agent_run_outcomes → reconcile_run_bindings → context_revision / override / archive → demo_orders → refund_requests → approvals → checkpoint 表`。同表多行按主键排序，未涉及表可跳过；同一组 context 表的具体顺序为 revision → override → archive。以下旧有局部锁序均须补齐此前置锁，并以此顺序为准。显式锁及外键、唯一约束、触发器的隐式锁须在真实 PG 全路径并发死锁测试中验证；目前不是已证明无死锁。

删除及重建先锁世代和 Session，再锁 Lease 并检查业务状态；Lease 获取、续租、接管、释放均先锁三行并在锁后读 `clock_timestamp()`。Saver 使用独立短事务先锁同三行后写 checkpoint；退款和审批事务先取得同样前置锁，再依订单、申请、审批顺序取实际涉及行。持有这些锁时不得嵌套调用另开事务的 Saver 或 get_operation；读到的快照在写事务内重新验证。

| 受保护写入路径 | Lease 与事务内强制校验 |
| --- | --- |
| 1 Session 删除与重建 | 生命周期控制事务锁世代、Session、Lease；按 §2.1 安全前置和隔离执行，无普通写者 Lease 时禁止伪造凭证 |
| 2 Lease 获取、续租、接管、释放 | 同事务锁世代、Session、Lease，按操作核验当前世代、持有者、token 和锁后时间 |
| 3 Checkpoint、blob、pending writes | Saver 同连接同事务校验完整三元组及有效期后写入 |
| 4 Intent 创建、冻结、ABORT、FINALIZE | 持有效 Lease，校验三元组、身份和状态 CAS |
| 5 Anchor、Revision 推进 | 持有效 Lease，同事务校验三元组及 base、目标和版本 |
| 6 Override、Summary、Archive 发布 | 持有效 Lease，同事务校验三元组和版本；未引用文件不构成发布 |
| 7 Outcome、Run 准入及终态 | 持有效 Lease，同事务校验三元组、身份和状态 |
| 8 审批冲突阻断及 reconcile 绑定 | 持有效 Lease，同事务校验三元组、两侧身份及状态 |
| 9 订单、退款申请及 operation | 持有效 Lease，同业务事务校验三元组、审批、归属与幂等 |
| 10 审批绑定、决策与恢复 | 受控控制面在同事务取得相应 Lease 并校验三元组、身份和审批关联 |

不得用 Runtime 前置检查替代写事务内检查；所有入口和直接数据库权限必须收口，任何旁路或证据不足 fail-closed。Session 创建首行争用和可延迟唯一约束须单独验证。

Reconcile 相关写入采用本节完整统一锁序。持核心锁不得调用另开事务的 `get_operation`。

退款成功只证明业务结果；成功对账仍须经 `run_finish` 的 TASK_COMPLETION TX #1、Checkpoint 和 TX #2 才推进完成 Anchor 与 Outcome，按 §5.3 原子校验和 CAS。
在读取已提交 Saver 快照并算得 `recomputed_frontier` 后，在 **ONE PostgreSQL Transaction** 内原子执行（**任一步校验失败或 `rowcount != 1` 整体 `ROLLBACK`**）：
1. **锁定并校验生命周期与 Lease**：按上述顺序锁 generation、Session、Lease，验证 Session 身份、ACTIVE 世代和完整三元组一致，锁后以 `lease_expires_at > clock_timestamp()` 验证有效期。
2. **锁定并校验 Commit Intent（含幂等短路）**：`SELECT * FROM context_commit_intent WHERE commit_id = $cid FOR UPDATE` →
   - 若 `status == 'FINALIZED'` 且 `bound_checkpoint_id == $cp_id` 且 `target_frontier_hash == $recomputed_frontier`，同时核验 `agent_run_outcomes(run_id = intent.run_id)` 对应槽位（`adoption_anchor_revision` 或 `completion_anchor_revision`）已提交且 `active_commit_id IS NULL` → **幂等返回成功**；
   - 否则强制要求 `status == 'PREPARED'`、`recovery_blocked == false` 且 `target_frontier_hash == $recomputed_frontier`。
3. **锁定并校验 Canonical Anchor**：`SELECT * FROM context_history_anchor WHERE user_id = $u AND conversation_id = $c AND thread_generation = $gen AND status = 'COMMITTED' FOR UPDATE` → 校验唯一当前头匹配 `intent.base_anchor_revision` 与 `intent.base_frontier_hash`；随后 `UPDATE ... SET status = 'SUPERSEDED'`（断言 `rowcount == 1`）并 `INSERT` 新头 `anchor_revision = $target_rev, status = 'COMMITTED'`（受 `uq_history_anchor_linear_chain` + `uq_history_anchor_single_head` 约束）。
4. **锁定、核验并原子推进 `agent_run_outcomes`（强制 `rowcount == 1`）**：
   - `SELECT user_id, conversation_id, thread_id, thread_generation, task_id, active_commit_id, execution_status FROM agent_run_outcomes WHERE run_id = intent.run_id FOR UPDATE` → 强制存在且 `user_id == intent.user_id`、`conversation_id == intent.conversation_id`、`thread_id == $tid、thread_generation == $gen、task_id == intent.task_id`、`active_commit_id == intent.commit_id`；
   - 若 `intent.commit_kind == 'EPOCH_ADOPTION'`：校验 `execution_status == 'RUNNING'`，`UPDATE agent_run_outcomes SET context_commit_status = 'COMMITTED', adoption_commit_id = $cid, adoption_anchor_revision = $target_rev, active_commit_id = NULL, updated_at = now() WHERE run_id = intent.run_id AND user_id = $u AND conversation_id = $c AND task_id = $task_id AND active_commit_id = $cid AND execution_status = 'RUNNING'`，**断言 `rowcount == 1`**；
   - 若 `intent.commit_kind == 'TASK_COMPLETION'`：校验 `execution_status == 'COMMIT_PENDING'`，`UPDATE agent_run_outcomes SET execution_status = $terminal_exec_status, task_status = $terminal_task_status, context_commit_status = 'COMMITTED', completion_commit_id = $cid, completion_anchor_revision = $target_rev, active_commit_id = NULL, final_answer = $ans, sources = $src, error = NULL, model_call_usage = $m_usage, run_usage = $r_usage, usage_complete = $usage_ok, ended_at = COALESCE(ended_at, now()), reconciled_at = CASE WHEN $is_reconcile THEN now() ELSE reconciled_at END, updated_at = now() WHERE run_id = intent.run_id AND user_id = $u AND conversation_id = $c AND task_id = $task_id AND active_commit_id = $cid AND execution_status = 'COMMIT_PENDING'`，**断言 `rowcount == 1`**；
   - 若缺失、身份/task/commit 冲突或 `rowcount != 1`，立即抛异常回滚整个 TX #2。
5. **推进 Revision 和 Override**：按全局锁序在 Outcome 之后分别更新 Revision 为 APPLIED 和 Override 为 PUBLISHED，适用时各断言 `rowcount == 1`。
6. **终结已锁定的 Commit Intent**：`UPDATE context_commit_intent SET status = 'FINALIZED', bound_checkpoint_id = $cp_id, updated_at = now() WHERE commit_id = $cid AND status = 'PREPARED'`（断言 `rowcount == 1`）→ `COMMIT`。

TX #1、TX #2、冻结及人工对账均遵守 §4.3.1 全局锁序；TX #1 在 Lease 锁内先检查该会话无活跃阻断及任何 `PREPARED` Intent，再插入未冻结 Intent，条件绑定正确身份和预期 outcome，绑定行数必须为 1，否则整事务回滚。TX #2 只接受未冻结 Intent 及其对应的 `RUNNING/PENDING`（adoption）或 `COMMIT_PENDING/PENDING`（completion）；指针、身份、状态或行数不匹配则整事务回滚。

解除冻结仍由原 Intent、原 Run 和原 Task 执行 TX #2；completion 的终态可为 `COMPLETED` 或 `REJECTED`，均原子推进 Anchor 和 completion 槽位。已提交 adoption 槽位及 Anchor 保留。离线对账不触发新的 SSE 发布，查询以 §2.5 为准。

### 4.3.1 新 Run 准入与冲突事务 `[V7-03 计划实现]`

Reconcile 创建或接管时在持 Lease 事务内核验 fencing、身份、审批和成功操作，以 CAS 行数恰为 1 为提交条件；任一失败整体回滚。唯一冲突后回滚，在有效 Lease 保护下重读原绑定，接管或返回终态，禁止盲目创建第二个 Run。只读权限须由 Runtime、退款 Guard、ToolPolicy/ToolExecutor 与 Domain 的受控入口共同强制，详见 §5.3。

所有普通、审批恢复和对账准入在同一会话 Lease 下先检查阻断、墓碑、Intent 与旧 Run；孤立 Run 或审批恢复先做 §5.3 退款层，仅无副作用进入 Interrupt 层。成功仅允许原 Task 的受控只读 reconcile，未知拒绝新 Run，明确冲突同事务写 ACTIVE 和 CAS 旧 Run。重读并校验原 operation 的唯一性、身份与审批绑定，按 §5.3 全局锁序和 fencing、CAS、整事务回滚执行；不得通过换 Run 或 Task 绕过。

全局锁序以 §4.3 完整顺序为准；同表多行按主键排序。Saver 独立事务先锁世代、Session、Lease，不能在持业务锁时反向嵌套调用 Saver；权威快照读取后在写入事务内重新验证身份、版本和完整三元组。

源码核对：`submit` 覆盖普通输入及 continue；`resume_approval` 是另一个独立 Run 入口，`repair_approval_binding` 还会绑定 Interrupt；`reconcile_context_receipt` 及启动/崩溃接管可推进状态。现有 `_claims` 是进程内占位而非跨实例 PG Lease；计划中这些入口在读取/推进前获取会话 Lease，创建 Run 前另在事务 `FOR UPDATE` 验当前 owner、token、ACTIVE、数据库时间下未过期。`sessions` 将 `(user_id, conversation_id)` 稳定绑定 `thread_id`；一个 Task 跨多个 Run，continue/resume 新 run_id 沿用原 task_id。Interrupt 权威为 Root/Child PG Checkpoint；审批及绑定权威为 PG `approvals` 和 `refund_requests`，`bind_interrupt` 不是独立权威。

所有 submit、continue、resume、对账恢复在有效 Lease 下先完成旧 Run 的恢复分类；旧 Run 仍 RUNNING、分类未完成或 UNKNOWN 时拒绝创建。随后**单一 PG 事务**按锁序锁 Lease 并验证 token，先查/锁活跃阻断及终止墓碑，再查/锁 PREPARED Intent，校验身份、旧 Run 和对应审批/Task，最后创建唯一新 `agent_run_outcomes(RUNNING)` 并提交。阻断或 Intent 存在则回滚并拒绝；去重命中只返回权威已有结果，不能绕过检查执行。事务提交后方可调图或发副作用；任何数据库错误均 fail-closed。全路径无其他创建 Run 或恢复图的旁路。

检测冲突持 Lease，权威读取并确认明确矛盾；写事务内重验证据版本、Lease/token、无活跃 Intent、旧 RUNNING outcome 和对应 Anchor；有 Adoption 时另核验 FINALIZED Adoption，无 Adoption 时核验两字段均空。按锁序插入 ACTIVE 阻断并 CAS 旧 Run 为 FAILED，保持原 NONE 或 COMMITTED（`rowcount == 1`），任一步失败全部回滚。检测后写入前崩溃时旧 Run 仍 RUNNING，接管必须重新分类，不能先创建新 Run；Lease 行锁串行化受理与阻断创建，消除 TOCTOU。无法重验证据即 UNKNOWN，禁止推进。

人工对账由受信任的本地审批控制面操作者发起，记录操作身份与证据摘要；服务端重新读取 Checkpoint、审批、退款、Adoption、Anchor 和原 Task，核对身份、namespace、interrupt、subject digest、审批状态、operation_id 及副作用结果，不能仅凭点击确认。验证与修复受同一有效 Lease 保护，提交前复核快照版本；校验不可原子覆盖的 Saver 读取时，必须保持 Lease 并用 checkpoint ID 和绑定版本复核，任何不确定拒绝结案。按锁序在一个事务 CAS 阻断及必要审批绑定、任务处置；不得改写已提交 Adoption/Anchor。成功解除后只允许显式审批 resume，创建新 run_id 沿用原 task_id 并重新核验绑定、决策及 tombstone；旧 Run 保持 FAILED。退款先按原 operation_id 核对权威结果，未知不重发，已执行复用结果，未执行才经既有策略和幂等执行；审批绝不绑定新 Task。

### 4.4 最终 SSE 发布契约与六类可观测场景（关闭 R8-04）

**公共字段与兼容契约（R19-P2-02，规划）**：`app/streaming/events.py` 的 `error` 与 `done` 白名单各增加可选 `context_commit_status`（字符串）和 `reconcilable`（布尔）；`RuntimeEvent.public_event()` 仅透传对应白名单字段，并保留原 run_id、task_id、workflow_id、sequence。普通失败两事件均不带这两个标识；可对账失败的 error 和 done(FAILED) 均带 `context_commit_status="PENDING"`、`reconcilable=true`，两事件的 Run/Task 身份一致；成功完成不得携带 `PENDING` 或 `reconcilable=true`。服务端在构造时验证字段组合，不以白名单替代状态校验。

七个逻辑环节为 Runtime → RuntimeEvent → public_event → formatter → subscription → SSE response → Client；实际执行顺序中订阅队列先缓存 RuntimeEvent，消费时 formatter 调用 public_event，之后由 SSE response 输出，不能误认为先格式化再入队。测试须覆盖真实 Runtime 发布、队列消费、白名单、JSON、SSE 帧和客户端解析。新客户端识别标识后查询 `get_run`；缺字段、异常断流或不理解事件均查询权威状态，不把历史 FAILED 快照当作不可逆终态。旧客户端可忽略新增字段，但不能保证它理解可对账状态；兼容协议要求其升级或在失败、字段缺失时查询 `get_run`。保留下述 UNKNOWN 发布前屏障；入队不等于发送，发送也不等于客户端收到。

**已证实当前源码**：`app/streaming/subscription.py` 的 publish 无返回值，队列满会关闭，close 清空队列；`events.py` 负责公开字段白名单；`app/api/routes/agent.py` 的 events 路由仍可为活跃 Run 附着订阅，拒绝 Last-Event-ID。入队不证明客户端收到。下列冻结后禁止重新附着、发布状态持久化及失败结果标记均为 V7-03 规划，须修改 Runtime、订阅与调用链，尚未实现。
- **`[已证实源码]` 现状**：[agent_runtime.py:1365](../../app/runtime/agent_runtime.py#L1365) 先调用 `_finalize(record)`，后在 `finally`（[agent_runtime.py:1385](../../app/runtime/agent_runtime.py#L1385)）调 `_confirm_context`；[subscription.py:18-26](../../app/streaming/subscription.py#L18-L26) 中 `EventSubscription.publish` 仅调用 `self._queue.put_nowait(event)` 并返回 `None`，**无客户端接收确认（ACK）**。
- **`[V7-03 计划实现]` 严格服务端可观测的 SSE 发布契约（覆盖 6 类场景，绝不宣称客户端已收到或 Exactly-Once）**：
  1. `NOT_ATTEMPTED`：尚未进入终态 SSE 发布窗口。普通终态及可对账失败均须先持有效 Lease 将 `UNKNOWN` 持久化并确认提交，才能发布；写入失败或提交未确认时禁止发布，未确认须权威回读，无法确认则不发布。
  2. `UNKNOWN`：发布前屏障已落盘，整个终态序列完成且结果回写落盘前崩溃、回写失败或出现歧义异常，无法确认整个序列。成功/常规终态序列为 `done`；失败终态（含可对账失败）依次为 `error`、`done(FAILED)`。两事件之间绝不离开 `UNKNOWN`；`error` 入队后、`done` 前崩溃仍为 `UNKNOWN`。
  3. `ENQUEUED`：本次要求的全部终态事件均成功进入当前活跃订阅队列，且序列结束时订阅未被满队关闭清空。计划扩展 `EventSubscription.publish` 返回入队或关闭/丢弃结果，`_publish` 转交结果；须结合序列结束时订阅状态判断。现有 `publish` 仅 `put_nowait`，无返回值：`QueueFull` 调 `close()`，后者清空队列并放入结束标记。
  4. `INCOMPLETE`：明确至少一事件未成功入队，包括无订阅、订阅已关闭或任一事件触发 `QueueFull` 关闭并清空队列，允许部分成功。即使 `error` 先成功入队，随后 `done` 满队触发清空，整体仍为 `INCOMPLETE`，不能记为 `ENQUEUED`。
  5. 全部事件均尝试完毕后，才在有效 Lease 下以条件更新一次性将 `UNKNOWN` 定格为 `ENQUEUED` 或 `INCOMPLETE`；若存在歧义异常则保持 `UNKNOWN`。最终更新失败、提交未确认或此前崩溃时持久状态保持 `UNKNOWN`，如结果提交不确定则以权威回读结果为准，不得猜测。后续权威对账保留历史可对账失败的原诊断，不重发、不回退。
  6. 七项不变量：① 入队不等于客户端收到；② 队列清空不代表业务事务回滚；③ 旧 Run 终态事件不自动重放，不为已终结或冻结旧 Run 新建订阅或恢复旧流；④ 发布失败不改变 Anchor、Adoption 或 Context Commit；⑤ 业务 `UNKNOWN`（含 `recovery_blocked` / `context_commit_pending`）只能通过 PostgreSQL 权威 Reconcile 解除，SSE `UNKNOWN` 仅是服务端诊断投影，不驱动业务回滚或阻塞，也不能自行解除业务状态；⑥ 客户端统一通过 `get_run` 获取最终权威状态，13 字段 `RunView` 不变；⑦ 重复 `finalize` 幂等受控，终态已落盘时不重复提交 Anchor、Outcome 或业务副作用，也不重复改写已定格的发布诊断或制造双重业务提交。

冻结期间及离线人工对账过程不发布新事件；旧连接结束后不支持为该旧 Run 新建订阅、恢复旧流或重发历史事件，返回明确订阅不可用并引导 `get_run`。已连接流只能结束自身生命周期，不因对账重启；已排队事件可能被 `close()` 清空，入队不等于收到。历史 `done(FAILED)` 即使客户端已收到也只反映当时的可对账快照；客户端依据事件标识及后续 `get_run` 判断；若缺少标识或流异常中断，查询 `get_run` 后再判终态。SSE 失败绝不回滚已提交 Anchor。上述行为需修改现有 `_attach` / `subscribe` 和 `_fail_uncertain`，并非当前源码已实现。

---

## 5. 受控恢复 Config、Pending Writes 完整性证明、`NULL_TASK_ID` 白名单与恢复矩阵（关闭 R7-01 & R7-05）

### 5.1 `[已证实源码]` LangGraph 时间旅行重放条件与受控恢复 Config 契约
经直接核查已安装 `.venv/Lib/site-packages/langgraph/pregel/_loop.py`（`L417-420`, `L674-676`, `L770-776`, `L829-833`, `L960-985`）：
- `_loop.py:417-420`：`self._addressed = bool(self.checkpoint_config[CONF].get(CONFIG_KEY_CHECKPOINT_ID) or self.config[CONF].get(CONFIG_KEY_REPLAY_STATE))`；
- `_loop.py:960-982`：当 `self._addressed` 为真且非 `Command(resume=...)` 时，`is_time_traveling = True` → `self.is_replaying = True`；
- `_loop.py:829-833`：`_reapplies_pending_writes = not self.is_replaying` —— **一旦传入含显式 `checkpoint_id` 的 `saved.config`，`_reapplies_pending_writes` 变为 `False`，LangGraph 会进入时间旅行并重跑已完成节点！**

**`[V7-03 计划实现]` 唯一冻结的受控恢复 Config 构造契约**：
```python
# 严禁复用 saved.config！必须构造仅含 thread_id 的全新最小 Config：
recovery_config = {
    "configurable": {
        "thread_id": str(thread_id),
    }
}
```
1. **严格白名单**：`recovery_config["configurable"]` **仅允许包含 `thread_id`**；**严禁携带** `checkpoint_id`、`checkpoint_ns`、`checkpoint_map`、`__pregel_replay_state` 或任何历史重放参数（`fencing_token` 由 `ContextVar` 传递，不入 `configurable`）。
2. **源码级防重跑前提**：在持有有效 Session Lease 且从 Root 图进入的前提下，因 `checkpoint_id` 与 `CONFIG_KEY_REPLAY_STATE` 均不存在，`self._addressed == False`（`_loop.py:417`）→ `is_time_traveling == False`（`_loop.py:960`）→ `self.is_replaying == False`（`_loop.py:982`）→ `_reapplies_pending_writes == True`（`_loop.py:833`）。注意：**配置本身仅保证 LangGraph 不进入时间旅行模式，不单独证明写入完整**；零重跑与零下游副作用必须同时通过 §5.2 的完整写入与 `NULL_TASK_ID` 证明。
3. **调用前强前置条件（持有有效 Session Lease 下校验）**：
   - 使用全新 `{"configurable": {"thread_id": str(thread_id)}}` 读取线程最新 Root Checkpoint，确认 `saved.checkpoint["id"] == intent.base_checkpoint_id`；
   - 确认 `latest_anchor.anchor_revision == intent.base_anchor_revision` 且 `latest_anchor.frontier_hash == intent.base_frontier_hash`；
   - 明确区分四类调用：**正常恢复**（完整 Checkpoint 已落盘）| **Pending Writes 受控恢复**（全新无 `checkpoint_id` 的 `recovery_config` + `input=None` + `interrupt_after=[intent.source_node]`，且仅在 §5.2 全部完整性证明通过后允许）| **时间旅行恢复**（含显式 `checkpoint_id`，**V7-03 恢复严禁使用**）| **TX #2 后续接**（全新无 `checkpoint_id` Config + `input=None`，不带 `interrupt_after`）。

**外部调用与 Lease 生命周期（R20-P3-01，计划）**：一次 `graph.ainvoke(...)` 是一次独立外部 LangGraph 调用。窗口 A 第 1 次 `ainvoke(None, recovery_config, interrupt_after=[intent.source_node], durability="sync")` 仅重放已证明 Pending Writes，经 `FencedPostgresSaver.aput` 同步落盘完整 Checkpoint，停顿并返回 Runtime，不自动推进下游。Runtime 在返回后持同一有效 Lease 校验目标 Frontier 并单事务执行 TX #2；仅 `commit_kind == EPOCH_ADOPTION` 且需继续原 Graph 时，TX #2 提交后发起第 2 次独立外部调用 `ainvoke(None, continuation_config, durability="sync")`，不设置该 `interrupt_after`，配置仅含 `thread_id`、不含 `checkpoint_id`，沿用有效 Lease/ContextVar，从最新已提交 Checkpoint 续跑。`TASK_COMPLETION` 在第 1 次停顿落盘及 TX #2 后图已达 `END`，无需第 2 次调用。两次调用同属一个恢复执行流，沿用被恢复的 `run_id` 和原 `task_id`，不新建 ID；第 1 次将 Checkpoint 由 `base_checkpoint_id` 推进至 `target_checkpoint_id`。

同一 Runtime 的 Lease 若三元组 `(thread_id, thread_generation, fencing_token)` 未变且未过期，可衔接两次调用及 TX #2；崩溃、Lease 过期或换实例接管时必须先重新获取 Lease、递增 `fencing_token`、校验 `thread_generation` 并重新读取持久状态分类，不得使用旧 token。第 1 次 `aput` 提交前崩溃为 base / PREPARED，按状态 6 幂等重入状态 3；停顿后 TX #2 前崩溃为 target / PREPARED，按状态 4 直接补 TX #2，不重复第 1 次调用；`EPOCH_ADOPTION` TX #2 后、续跑发起前或途中崩溃时，接管者重新读取当前活跃 `CommitIntent`、最新 `Checkpoint`（及适用 `pending_writes`）、Canonical `Anchor` 和 `RunOutcome`，依 §5.3 完整矩阵重新分类：Adoption 已 `FINALIZED`、当前无活跃 Intent 且旧 outcome 满足状态 5a 全部前提（如 `(RUNNING, COMMITTED)`）时，进入状态 5a，先按权威事实对账退款副作用，无副作用再进入 HITL 四分类；若已有 `TASK_COMPLETION` `PREPARED` Intent，则依据 Checkpoint 和 Pending Writes 实际状态进入状态 2 / 3 / 4 / 7，不得跳过该 Intent；Completion TX #2 已提交、Completion 已 `FINALIZED` 且 outcome 为权威终态时进入状态 5b，不重复提交或重发事件；事实未知、漂移或不一致时按状态 8 / 9 / 10 或 UNKNOWN 契约拒绝推进。不得重复执行已提交 Adoption 或覆盖其 `adoption_commit_id`、`adoption_anchor_revision` 和 Anchor，不得重复执行退款副作用，不得绕过 Lease / Fencing 三元组或改变原 Run / Task 身份。框架实际停顿、落盘和续跑仍须实施期验证。

### 5.2 `[已证实源码]` + `[V7-03 计划实现]` Pending Writes 完整性证明与 `NULL_TASK_ID` 白名单（关闭 R7-01 & R7-05）

#### 5.2.1 `[已证实源码]` LangGraph `aput_writes`、`not t.writes` 与 `NULL_TASK_ID` 真实语义
直接核查 `.venv` 源码（`AsyncPostgresSaver.aput_writes`（`aio.py:312-344`）、`AsyncPostgresSaver._cursor`（`aio.py:417-457`）、`base.py:149-162`、`base/__init__.py:824`、`_loop.py:476-490, 835-846, 1094-1107`、`_io.py:56-79`、`main.py:1421-1439, 3529`、`_algo.py:298-307`、`_task_status.py:99-129`）：
1. **`aput_writes` 写入机制与 `WRITES_IDX_MAP`**：`WRITES_IDX_MAP = {ERROR: -1, SCHEDULED: -2, INTERRUPT: -3, RESUME: -4}`。当 `all(w[0] in WRITES_IDX_MAP)` 时走 `UPSERT_CHECKPOINT_WRITES_SQL`；常规节点输出走 `INSERT_CHECKPOINT_WRITES_SQL`（`ON CONFLICT DO NOTHING`，按 `idx = 0, 1, ..., N-1` 顺序落盘）。原生 `AsyncPostgresSaver` 不在 `checkpoint_writes` 中保存“总条数/输出摘要”清单。
2. **`not t.writes` 的真实局限（为何单独条件不能证明安全）**：
   - `_loop.py:835-846` 与 `main.py:3529` 仅凭 `bool(status.output)`（即至少存在 1 条非控制写入）就跳过目标任务执行，**绝不校验节点所有业务/路由通道是否完整**；
   - **`frontier_hash` 相等** 仅证明公开历史子集一致，**不能证明** `route_decision`、`agent_type`、`task_status`、`model_call_usage` 或图边触发通道 `branch:to:confirm_adoption` 完整；
   - **`len(next_tasks) == 1`** 仅证明无其他并发/push 任务，**不能证明**该唯一任务的输出完整；
   - **`pending_writes` 含目标 `task_id` / `task.writes` 非空** 均不能排除部分写入截断。
3. **`NULL_TASK_ID` 的真实产生与消费路径（修正 R7-05）**：
   - **产生**：`map_command`（`_io.py:56-79`）将 `Command(goto=Send)` 写为 `(NULL_TASK_ID, TASKS, send)`、`Command(goto="node")` 写为 `(NULL_TASK_ID, "branch:to:<node>", START)`、`Command(resume=v)` 写为 `(NULL_TASK_ID, RESUME, v)`、`Command(update={k:v})` 写为 `(NULL_TASK_ID, k, v)`，由 `_loop.py:476-490` 持久化到 `checkpoint_writes`。
   - **消费与覆盖顺序**：`_loop.py:1094-1107` 与 `main.py:1422-1431` 均在 `tick()` / 常规任务写入**之前**，将 `NULL_TASK_ID` 写入作为 `PregelTaskWrites((), INPUT, null_writes, [])` 交给 `apply_writes` 实际更新通道（其中 `RESUME` 在 `_algo.py:298-307` 被 `apply_writes` 跳过、仅由 `_algo.py:1292` 供中断恢复消费；其余通道直接修改状态或触发额外任务）。**因此绝不可将 `NULL_TASK_ID` 无条件排除在完整性校验之外。**

#### 5.2.2 `[V7-03 计划实现]` `pending-output-v1` 规范编码协议、单通道完整性与 6 项 fail-closed 预检证明（关闭 R8-01）
1. **写侧单事务不变量（`FencedPostgresSaver.aput_writes`）**：`FencedPostgresSaver` 使用 `autocommit=False`、`supports_pipeline=False`，将 `SELECT ... FROM session_leases FOR UPDATE` 验 Token 与 `cur.executemany(...)` 置于**同一个显式 PostgreSQL `conn.transaction()`** 内（规划实现不变量，编码阶段须以真实 PG 异常/部分记录故障注入验证）。
2. **`pending-output-v1` 版本化确定性规范编码契约（经 `.venv` `JsonPlusSerializer` `msgpack` 实测往返验证）**：
   - 输出格式：UTF-8 JSON（`sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False`），外层结构 `{"v": "pending-output-v1", "writes": [[nfc(ch), encode(val)], ...]}`（按 `ch` 升序排列），对其 UTF-8 字节取 `SHA-256` 十六进制小写摘要；**严禁依赖 `str()`、`repr()` 或默认 JSON 序列化**。
   - Ordered type dispatch is normative: 1 None, 2 Enum (including StrEnum and IntEnum; allowed classes below), 3 bool, 4 int, 5 float, 6 str, 7 datetime, 8 list/tuple, 9 dict, 10 RemoveMessage, 11 HumanMessage, 12 AIMessage, 13 allowed Pydantic models, 14 reject. Use exact message/model classes; reject unsupported subclasses and types. The following entries define encodings; this order overrides their presentation order.
     - `None` → `{"$t": "null"}`
     - `bool`（先于 `int` 判定）→ `{"$t": "bool", "v": true|false}`
     - `int` → `{"$t": "int", "v": <int>}`
     - `float` → 拒绝 `NaN`/`Inf`；规范化 `-0.0 → 0.0` → `{"$t": "float", "v": <float>}`
     - `str` → `{"$t": "str", "v": unicodedata.normalize("NFC", s)}`
     - `Enum` / `StrEnum`（`AgentType`、`TaskType`、`TaskStatus`、`ResultStatus`）→ `{"$t": "enum", "cls": "<module>.<qualname>", "v": encode(e.value)}`
     - `datetime` → 强制要求时区感知（`tzinfo is not None`，拒绝 naive datetime），统一转 UTC 微秒精度 ISO-8601（`timespec="microseconds"`，`+00:00`）→ `{"$t": "datetime", "v": "..."}`
     - `list` / `tuple` → `{"$t": "list", "v": [encode(x) for x in seq]}`（保序；统一 `list`/`tuple` 消除 `msgpack` 往返差异）
     - `dict`: require plain string keys; NFC-normalize all keys, reject any normalization collision with `CanonicalEncodingError` before sorting, then encode `{"$t":"dict","v":[[nfc(k),encode(v)],...]}`.
     - For exact `RemoveMessage`, `HumanMessage`, and `AIMessage`, encode `{"$t":"lc_msg","cls":"<module>.<qualname>","v":encode(all_fields)}`; recursively encode every declared field including defaults. HumanMessage and RemoveMessage fields: `content, additional_kwargs, response_metadata, type, name, id`; AIMessage adds `tool_calls, invalid_tool_calls, usage_metadata`. Require exact equality with frozen `model_fields`; reject nonempty `model_extra`, unknown subclasses, or unsupported field values. Access fields directly to retain nested types.
     - Channel names must be plain strings; NFC-normalize before duplicate detection and sorting. Any normalized collision raises `CanonicalEncodingError` and prohibits automatic recovery.
     - 白名单 Pydantic `BaseModel`（`RouteDecision`、`NewRouteDecision`、`PendingTask`、`PublicCitation`、`FailureDetails`、`SpecialistResult`、`ExecutionContext`）→ `{"$t": "pydantic", "cls": "<module>.<qualname>", "v": encode({k: getattr(obj, k) for k in sorted(cls.model_fields)})}`
   - **必须纳入编码阶段单测的 12 组标准向量**：普通字符串（含 NFC 组合字符）、`None`、`Enum`、带时区/无时区 `datetime`、`RemoveMessage`、`RouteDecision`、`PendingTask`、嵌套 Pydantic Model、重复 Channel 拒绝、Channel 顺序变化不变性、未知对象类型拒绝、以及真实 `JsonPlusSerializer` `msgpack` 往返一致性。
   - Additional required implementation vectors: `TaskStatus.COMPLETED` encodes as `{"$t":"enum","cls":"app.runtime.models.TaskStatus","v":{"$t":"str","v":"completed"}}`, distinct from `{"$t":"str","v":"completed"}`. Real `JsonPlusSerializer` round trips preserve types and digest. Both insertion orders of keys `caf\u00e9` and `cafe\u0301` reject; collision-free reordered keys and channels give equal digests; normalized duplicate channels reject. For each message field test valid nondefault changes, serializer round-trip equality, extra and subclass rejection; unsupported values fail closed.
3. **两个提交节点的确定性完整写入序列与图边值校验（经 `.venv` `langgraph/graph/state.py:1551-1559` 核实）**：
   - **`supervisor`（`EPOCH_ADOPTION`）**：`attach_edge("supervisor", "confirm_adoption")` 产生精确元组 **`("branch:to:confirm_adoption", None)`**（`state.py:1557`）。完整预期写入序列 `expected_writes = sorted([*node_output.items(), ("branch:to:confirm_adoption", None)], key=lambda x: x[0])`；**每通道恰好出现一次，不允许重复 Channel**。
   - **`run_finish`（`TASK_COMPLETION`）**：`attach_edge("run_finish", END)` 因 `end == END` 不添加任何边写入（`state.py:1554`）。完整预期写入序列 `expected_writes = sorted(node_output.items(), key=lambda x: x[0])`（固定 8 通道，零 `branch:to:*` 通道，**每通道恰好出现一次**）。
4. **`NULL_TASK_ID` 严格白名单与拒绝规则（已关闭 R7-05）**：
   - 零条 `NULL_TASK_ID` 写入：放行；
   - 仅含 `RESUME` 通道（`all(ch == RESUME)`）：仅允许在 `resume`/`reconcile` 路径且 `intent.source_node == "run_finish"` 时放行，且仍纳入 `prepare_next_tasks` 模拟；
   - 任何其他 `NULL_TASK_ID` 写入（`TASKS`、`branch:to:*`、状态/未知通道或顺序不确定）：**一律 fail-closed 拒绝自动恢复**。
5. **仅窗口 A 的恢复预检 6 项必过证明（活跃且未冻结 PREPARED、Checkpoint 为 base 且存在目标常规 Pending Writes；缺一不可；任一项失败依 §5.3 原子冻结为 `outcome = (FAILED, PENDING)` + `error.code="context_commit_rejected"`）**：
   - **证明 1（命名空间与头匹配）**：Root `checkpoint_ns == ""` 且最新 `saved.checkpoint["id"] == intent.base_checkpoint_id`。
   - **证明 2（`NULL_TASK_ID` 白名单与真实顺序模拟）**：先按白名单校验 `NULL_TASK_ID` 写入，按 `_loop.py:1094` / `main.py:1422` 顺序先应用白名单 `NULL_TASK_ID` 写入，再调用 `prepare_next_tasks(...)` 重建完整 `next_tasks`。
   - **证明 3（完整 Superstep 单任务）**：`len(next_tasks) == 1`，唯一任务 `t`（`tid = t.id`）为 Root pull `("pull", intent.source_node)`；`checkpoint_writes` 中除 `tid` 与合规 `NULL_TASK_ID` 外无其他 `task_id`。
   - **证明 4（DB 行连续性、单通道防重与图边值精确校验）**：按 `idx ASC` 读 `tid` 原始行：零 `ERROR`/`INTERRUPT`/`ERROR_SOURCE_NODE`、非负 `idx` 严格连续 `0..N-1`、**零重复通道（`len(raw_channels) == len(set(raw_channels))`）**、`sorted(raw_channels) == intent.expected_output_channels`；且对 `supervisor` 强制断言 `("branch:to:confirm_adoption", None)` 值严格为 `None`，对 `run_finish` 强制断言零 `branch:to:*` 通道。
   - **证明 5（`pending-output-v1` 全序列摘要匹配）**：将 `tid` 全部反序列化 `(channel, value)` 按 `channel` 升序以 `pending-output-v1` 计算 `actual_output_digest`，强制断言 `actual_output_digest == intent.expected_output_digest`（任一类型不在白名单立即拒绝）。
   - **证明 6（公开历史 Frontier 匹配）**：在通道副本上模拟 `apply_writes(target_task)` 算得 `effective_pending_frontier == intent.target_frontier_hash`。

### 5.3 十一态完整恢复矩阵（按 `commit_kind` 拆分状态 5a/5b，关闭 R8-02）

| # | 崩溃断点 | `checkpoint_frontier` | `next_tasks`、`NULL_TASK_ID` 与 `pending_writes`（按 §5.2 校验） | 最新 `COMMITTED` Anchor | 活跃 `PREPARED` Intent | 恢复判定与精确动作（幂等） |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 正常稳态 / TX #1 前 | `== Anchor N` | 无目标写入 | `Anchor N` | 无 | **正常稳态**：继续执行 |
| 2 | TX #1 后、**`aput_writes` 前**崩溃 | `== Anchor N`（`== base`） | **无任何**目标任务常规写入（且 `NULL_TASK_ID` 合规） | `Anchor N` | `PREPARED` | **安全未写窗口**：单事务置 `Intent = ABORTED` + `outcome = (FAILED, FAILED)`（`error.code="context_commit_aborted"`，`rowcount == 1`），可安全重试 |
| 3 | **`aput_writes` 已完整提交、`aput` 未提交前**崩溃 | `== Anchor N`（`== base`） | **全部 6 项完整性证明通过**（含 `pending-output-v1` 全序列摘要、零重复通道、图边值精确校验与 `NULL_TASK_ID` 白名单） | `Anchor N` | `PREPARED` | **Pending-Writes 完整已证明窗口（受控停顿恢复）**：① 严禁置 `ABORTED`；② 用全新无 `checkpoint_id` 的 `recovery_config` 调 `ainvoke(None, recovery_config, interrupt_after=[intent.source_node], durability="sync")` 落盘 `aput` 并停顿；③ 执行单事务 **TX #2**（含 `outcome` `rowcount==1`）；④ 若为 `EPOCH_ADOPTION` 且需继续原 Graph，TX #2 提交后按 §5.1 发起第 2 次独立外部调用（再次崩溃须按 §5.1 重新读取权威事实并依完整矩阵分类：符合全部前提才进入 5a；活跃 Completion Intent 进入 2 / 3 / 4 / 7；Completion 已终结进入 5b；未知、漂移或不一致则拒绝推进）；若为 `TASK_COMPLETION`，图达 `END` 进入终态 |
| 4 | **`aput` 已提交、TX #2 未提交前**崩溃（含状态 3 停顿后未完 TX #2） | `== intent.target`（新） | 无（已合入新 Checkpoint） | `Anchor N`（旧） | `PREPARED` | **合法提交窗口**：校验 `intent.base == Anchor N` 及关联 `Revision`/`Summary`/`Archive`，以新 `fencing_token` 执行单事务 **TX #2**（含 `outcome` `rowcount==1`）；若为 `EPOCH_ADOPTION` 且原进程已崩溃，随后按状态 5a 四分类处理旧 `old_run_id` |
| **5a** | 孤立 `(RUNNING, NONE)` 或 Adoption TX #2 后 `(RUNNING, COMMITTED)` | 当前权威快照 | 权威查询并按下方四分类 | 当前头 Anchor | 无活跃 Intent | 核验旧 outcome、Anchor 和适用的 Adoption；绝不重复或伪造 Adoption。 |
| **5a-1/5a-2** | 待处理 HITL child Interrupt，绑定缺失 / 已存在 | 当前权威快照 | 检查 child 和审批关联 | 当前头 Anchor | 无活跃 Intent | 两路径按下方 PRESENT_VALID、PRESENT_CONFLICT 或 UNKNOWN 处理。 |
| **5b** | **`TASK_COMPLETION` TX #2 已提交、发布 SSE / 释 Lease 前崩溃** | `== Anchor N+1`（`run_finish` 已提交） | 无 | `Anchor N+1` | 无（Completion 已 `FINALIZED`） | **正常终态稳态**：`agent_run_outcomes` 已为 `(COMPLETED/REJECTED, COMMITTED)` 权威终态，`sse_publish_status` 仅在窗口前为 `NOT_ATTEMPTED`，窗口后为 `UNKNOWN`、`ENQUEUED` 或 `INCOMPLETE`，后续 `get_run` 直读 PG 返回完整 13 字段 `RunView` |
| 6 | 恢复状态 3 在 `aput` 前再次崩溃 | `== Anchor N` | 仍通过全部 6 项完整性证明 | `Anchor N` | 仍为 `PREPARED` | **幂等重入状态 3**：安全再次受控停顿恢复 |
| 7 | 部分写入 / `idx` 断裂 / 重复通道 / `pending-output-v1` 摘要或图边值不匹配 / 未知类型 / 非白名单 `NULL_TASK_ID` / `len(next_tasks) != 1` | `== Anchor N` | **任一项 §5.2 完整性证明失败** | `Anchor N` | `PREPARED` | 按下表原子设 `recovery_blocked=true`、outcome `(FAILED, PENDING)`，保留指针，拒绝自动恢复并等待人工对账 |
| 8 | Anchor 已为 `N+1`，Checkpoint 回退至旧 `N` | `== Anchor N` | 任意 | `Anchor N+1` | 无 | **未经授权回退（真实漂移）**：**拒绝自动恢复** |
| 9 | 无活跃 Intent，完整 Checkpoint 与 Anchor 不匹配；或有 Intent 但既非 `base` 也非 `target` | 不匹配 | 无 | `Anchor N` | 无或不匹配 | **真实数据漂移**：**拒绝自动恢复**，严禁覆写旧 Anchor |
| 10 | Anchor 父链断裂 / 缺 `COMMITTED` 头 / Summary 或 Archive 哈希不匹配 / TX #2 `outcome` 缺失或身份冲突 | 任意 | 任意 | 损坏或冲突 | 任意 | **真实数据损坏或归属冲突**：**拒绝自动恢复**（`state_unavailable` / `GraphProtocolError`） |

---


#### Pending Writes 证明失败与人工对账完整状态转换

下表的指针均属于该 Intent 的原 Run；`cid` 是其 `commit_id`；三元组顺序为 execution、context commit、task。冻结前 adoption 为 `(RUNNING, PENDING, running)`、completion 为 `(COMMIT_PENDING, PENDING, running)`；`(FAILED, PENDING, failed)` 必须对应冻结 Intent。以下值均为持久状态，操作前均先检查身份、Task、指针及当前状态。

| 情况 | Intent 与指针 | outcome 精确状态 | 动作及退出条件 |
| --- | --- | --- | --- |
| 正常等待提交 | `PREPARED`, `recovery_blocked=false`, `active_commit_id=cid` | adoption `(RUNNING, PENDING, running)`；completion `(COMMIT_PENDING, PENDING, running)` | 仅相应正常落盘或恢复路径可推进。 |
| 证明成功 | `PREPARED`, `recovery_blocked=false`, `active_commit_id=cid` | adoption `(RUNNING, PENDING, running)`；completion `(COMMIT_PENDING, PENDING, running)` | 六项和 base 链均通过后按状态 3 受控重放；落盘后 TX #2，Intent `FINALIZED`、指针 `NULL`；adoption 为 `(RUNNING, COMMITTED, running)`，completion 为 `(COMPLETED, COMMITTED, completed)` 或 `(REJECTED, COMMITTED, rejected)`。 |
| 证明失败，尚无已提交 adoption | `PREPARED`, `recovery_blocked=true`, `active_commit_id=cid` | `(FAILED, PENDING, failed)`，错误 `context_commit_rejected` | 原子冻结；不得重放或终结 Intent。未提交的 adoption 槽位不宣称已提交。 |
| 证明失败，已有已提交 adoption | `PREPARED`, `recovery_blocked=true`, `active_commit_id=cid` | `(FAILED, PENDING, failed)`，错误 `context_commit_rejected` | 原子冻结；保留既有 `adoption_commit_id`、`adoption_anchor_revision` 和 Anchor。 |
| 人工对账中 | `PREPARED`, `recovery_blocked=true`, `active_commit_id=cid` | `(FAILED, PENDING, failed)` | 无额外持久进入态；人工持 Lease 核验，不允许普通流程推进。中断后同样重入。 |
| 人工对账成功 | `PREPARED`, `recovery_blocked=true`, `active_commit_id=cid` | `(FAILED, PENDING, failed)` | 核验权威完整父链、base、身份、目标及六项证明；仅全部通过，在 fenced 事务清除冻结并恢复 adoption 为 `(RUNNING, PENDING, running)` 或 completion 为 `(COMMIT_PENDING, PENDING, running)`、清除错误及失败时间，再按状态 3 和 TX #2 执行。 |
| 人工对账终止 | `PREPARED`, `recovery_blocked=true`, `active_commit_id=cid` | `(FAILED, PENDING, failed)` | 放弃对账时保持冻结；只有权威证据确认 base 未变、无目标常规写入且 `NULL_TASK_ID` 合规时，才同事务设 `ABORTED`、冻结 false、指针 `NULL`、outcome `(FAILED, FAILED, failed)`、错误 `context_commit_aborted`。不得删除写入制造这一条件。 |
| 重复恢复或新请求 | `PREPARED`, `recovery_blocked=true`, `active_commit_id=cid` | `(FAILED, PENDING, failed)` | 只读返回相同 `context_commit_rejected`，拒绝自动恢复、新 Run 和新 Commit；重启及多实例结果相同。 |

冻结事务先锁 Lease 并验有效 token，再锁 Intent、Anchor、outcome，重新核验 base、身份、活跃指针、预期未冻结及对应的运行状态；CAS 更新 Intent 与 outcome 各须 `rowcount == 1`，任何失败整体回滚。人工对账进入、解除冻结及安全终止均采用相同锁序、fencing、条件更新和原子回滚；无法获取有效 Lease 或权威证据时保持原状。清除冻结与恢复对应运行状态必须同事务，之后才可进入普通恢复；不因操作人员判断跳过六项、目标 Frontier 或父链校验。所有路径禁止修改或删除历史 Checkpoint、Pending Writes、Anchor 来掩盖不一致；已提交 Anchor 和 adoption 两字段不可回滚或抹除。

**解除后故障及重复请求矩阵**：各行均保留原 Task、Run、全部历史 Commit 与已提交 adoption 字段；不重建旧 SSE 订阅，查询均按 §2.5，所有恢复均先获取新 Lease、验 fencing 与对应窗口证据。

| 场景 | 数据库权威状态与 `get_run` | 自动恢复及幂等性 |
| --- | --- | --- |
| 清除冻结已提交、受控恢复前崩溃 | PREPARED、未冻结、指针保留；adoption 返回 RUNNING，completion 返回带标识的 FAILED/PENDING | 允许按窗口 A 重验六项并受控重放；重复检查幂等，失败重新冻结 |
| `aput` 已落盘、TX #2 前崩溃 | PREPARED、未冻结、目标 Checkpoint；查询同上 | 允许按窗口 B 验证目标后幂等 TX #2，不重放节点 |
| TX #2 提交、SSE 尚未发布或无需发布时崩溃 | Intent FINALIZED、指针空、Anchor 已推进；completion 返回 COMPLETED 或 COMPLETED/REJECTED，adoption 返回 RUNNING | completion 不重复提交或发布；adoption 按状态 5a 四分类收敛，不重复 adoption |
| SSE 已入队、内存未清理时崩溃 | DB 仍为已提交态，发布证据可能为 UNKNOWN 或已记录结果；`get_run` 查 DB 返回对应权威状态 | 同上一行；不得重发，队列入队不证明送达 |
| 人工请求并发或先后重复 | 锁后重读原 Intent、身份及槽位；仍冻结则返回同一拒绝，已解除且 PREPARED 返回处理中及当前投影，FINALIZED 返回已完成及当前投影，ABORTED 返回已终止 | 同 Lease/锁序和 CAS 串行；仅首次解除可写，后续同一 commit 幂等读取；身份或证据冲突拒绝，不重新解除或重复 TX #2 |

解除后历史 SSE 已结束的 Run 即使后台恢复也禁止新事件；若 adoption TX #2 后再次崩溃，严格执行状态 5a，不把 RUNNING 永久当作成功。

**状态 5a 与审批恢复：两层有序分类**：持有效 Lease，确认无活跃 PREPARED Intent，核验旧 outcome 和权威 Anchor；有 Adoption 校验 FINALIZED Intent、ID/revision 和已提交 Anchor，无 Adoption 校验 NONE 且两个 adoption 字段均 NULL。先执行以下退款层；只有最后一行进入第二层。各层依次以证据完整性、明确矛盾、确定状态判别，未能证明任何确定结论即 UNKNOWN，互斥且穷尽。

| 第一层 | 判定与动作 |
| --- | --- |
| `OPERATION_SUCCEEDED` | 原操作权威成功且申请、订单、金额、币种、Task、Approval、调用及会话关联全部匹配；短路进入下述成功对账，禁止审批和再次执行。 |
| `OPERATION_PENDING_OR_UNKNOWN` | PENDING、读取超时/不可用、身份或结果证据不完整；保持原状态，阻断新 Run 和重发，重读权威结果。 |
| `OPERATION_CONFLICT` | 已有充分证据证明身份或业务事实矛盾；同一 fenced 事务写 ACTIVE 阻断并 CAS 孤立旧 Run 为 FAILED / 原 NONE 或 COMMITTED，人工对账。 |
| `OPERATION_NONE_OR_DEFINITIVE_NO_EFFECT` | 权威完整证明原 Task 无操作，或确定性无副作用；进入第二层。查询失败、缺失证据或单凭未找到记录不得证明无副作用。 |

**源码事实与实施约束**：`builder.py` 用原 task_id、call_id、工具名和版本生成 UUID5 operation_id，持久化在 `refund_requests` 唯一列；申请和 approvals 的 subject、digest、thread/task、call 与原 Checkpoint 提供恢复关联。`get_operation` 按 user/operation 查询，锁订单再锁申请，等待在途事务；`reconcile_operation` 仅验证 SUCCEEDED 结果的申请、operation、订单、金额、币种与 simulated 后复用，其他情况抛不确定，现有代码没有通用 FAILED/UNKNOWN/NO_EFFECT 数据库状态。PENDING 不等于失败；REJECTED 仅在权威证明无副作用时属于 no-effect。订单退款标记与申请 SUCCEEDED/result 在同一个本地 PG 事务中原子提交，不存在本项目内成功退款但该业务事务未提交的中间持久态；提交结果未知须重查，不能推定失败或重发。外部支付若未来引入，外部成功、本地未更新属于未知，须查询外部权威结果并对账，不能套用本地原子性或重发。

**成功对账计划契约**：旧 RUNNING 在持 Lease 的事务中复核退款成功、完整身份、无活动阻断和 Intent 后 CAS 为 FAILED / 原 NONE 或 COMMITTED，task_status=failed、error.code=`run_interrupted_reconcile_required`，保留 adoption 和历史；已终结 FAILED 不改写。不得把失败旧 Run 改为成功。随后受控创建唯一活跃 `new_run_id`，沿用原 `task_id`、thread、operation 和已验证 Approval/call，执行只读 `execution_mode="reconcile"`，经原结果恢复位置及 `reconcile_operation` / guard 复用事实，再到 `run_finish`；不可重入审批或工具执行。若恢复位置或关联无法证明，保持阻断等待对账，不猜测重建。原 task 只有完成提交才为 completed；旧失败为历史 Run 结果而非退款失败。

**`[V7-03 计划实现]` 重入顺序及权限边界**：首先查持久化绑定、阻断及 Intent，再识别是否已有该 operation 或 source 的对账 Run。只有确认没有绑定、旧 Run 已终结且成功事实与所有身份完整一致，才允许持 Lease 创建。绑定存在时只能接管同一 Run 或幂等返回终态；绑定缺失但有不可解释的对账痕迹、摘要不匹配或无法重建 Guard 时阻断人工对账。有效 fencing token 和 CAS 更新行数恰为 1 是事务提交条件。

创建事务按 `session_leases → approval_conflict_blocks → context_commit_intent → context_history_anchor → agent_run_outcomes → reconcile_run_bindings → demo_orders → refund_requests → approvals` 锁定涉及的行，同一事务核验 session、旧 Run、退款成功和审批绑定、写新 Outcome 与绑定；任一步失败全部回滚。持核心锁不得调用另开事务的 `get_operation`；用同一连接按上述顺序读取。所有同时持核心锁和业务锁的路径都须遵守该顺序；现有仅持业务锁的事务不得再反向取得核心锁，实施时须逐路径验证。

运行时从绑定与权威业务记录重建只读上下文；Guard 核对线程、任务、申请、审批、operation、call 和 digest，并验证成功事实。计划中的 ToolPolicy 与 ToolExecutor 必须在所有入口按可信 execution mode 拒绝退款写工具、审批注册或恢复和其他副作用，即使收到伪造 ToolCall；Domain 对该路径只开放按原 operation 的只读结果查询，不授予执行退款能力。允许读事实、验证绑定、执行必要的上下文完成提交及发布事件；禁止再次执行退款、创建审批、以用户输入切换模式。上述多层限制是待实现要求，现有 Guard 和审批校验不能单独证明已实现。

崩溃阶段：①未创建：校验后可创建；②创建已提交：读取绑定复用；③Graph 前：同 Run 接管；④Graph 启动后查询前：重新构造只读 Guard；⑤查询成功后 Outcome 前：重读权威事实；⑥TX #1 后：按原 Intent 恢复 TX #2；⑦TX #2 后：读取完成结果，不重跑；⑧SSE 前崩溃：恢复服务端发布状态，不声称客户端收到；⑨临时错误：保留绑定并在可证明安全时接管同 Run，否则阻断；⑩双实例：Lease 和 fencing 仅允许当前持有者推进，另一方重读结果。旧 Run 始终不被覆写。已有与没有 Adoption 的路径均遵守原有 Intent 和 Anchor 屏障。

**`[V7-03 计划实现]` 故障矩阵**：表中“退款工具”指有副作用的退款执行，所有行均禁止；“新 Run”指再创建另一 Reconcile Run。正常恢复以证据完整、Lease 有效且无阻断为前提。

| 场景 | 初始持久化状态 | 崩溃位置 | 接管者查询依据 | 复用原 Reconcile Run | 允许调 Graph | 允许执行退款工具 | Outcome 最终状态 | 新 Run / 人工对账 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 创建前 | 原 Run 与成功退款 | 创建事务提交前 | 原 Run、成功事实、绑定 | 无，首次创建 | 校验通过后是 | 否 | 新 Run 完成或阻断 | 首次允许 / 证据异常时需要 |
| 2 创建后 | 绑定与 RUNNING | Graph 前 | 绑定、Lease | 是 | 是 | 否 | 完成或阻断 | 否 / 异常时需要 |
| 3 查询前 | 绑定与 RUNNING | Graph 启动后 | 绑定、Checkpoint | 是 | 是 | 否 | 完成或阻断 | 否 / 异常时需要 |
| 4 查询后 | 绑定与 RUNNING | Outcome 更新前 | 绑定、退款事实 | 是 | 是，重查 | 否 | 完成或阻断 | 否 / 异常时需要 |
| 5 TX #1 后 | PENDING Intent | TX #1 后 | Intent、Anchor、绑定 | 是 | 按 Intent 恢复 | 否 | TX #2 后完成 | 否 / 证明失败时需要 |
| 6 TX #2 后 | COMPLETED/COMMITTED | SSE 前 | Outcome、发布状态 | 是，终态返回 | 否 | 否 | 已完成 | 否 / 否 |
| 7 双实例 | 已有绑定 | 并发接管 | Lease、token、绑定 | 是 | 仅有效持有者 | 否 | 单次收敛 | 否 / 异常时需要 |
| 8 模式不可读 | Outcome 不可用 | 恢复读取 | 数据库权威记录 | 不可证明 | 否 | 否 | 未知，保持原值 | 否 / 无法恢复时需要 |
| 9 绑定异常 | 缺字段或摘要不匹配 | 重建 Guard | 绑定、审批、Checkpoint | 不可证明 | 否 | 否 | 阻断 | 否 / 是 |
| 10 伪装模式 | NORMAL Outcome | 请求准入 | 服务端模式、绑定 | 否 | 否 | 否 | 原状态不变 | 否 / 冲突需对账 |
| 11 再调退款 | RECONCILE 绑定 | 工具执行前 | 可信执行模式、Policy | 是 | 可继续只读路径 | 否 | 拒绝写入，按结果收敛 | 否 / 结果不明时需要 |
| 12 跨 Task 审批 | 已绑定审批 | 绑定核验 | 审批主体、复合身份 | 否 | 否 | 否 | 阻断 | 否 / 是 |
| 13 已完成重试 | 完成 Outcome | 恢复请求 | 绑定、完成记录 | 是，终态返回 | 否 | 否 | 已完成 | 否 / 否 |
| 14 旧 Run FAILED | 绑定未完成或尚无绑定 | 恢复 | 原 Run、绑定、成功事实 | 已绑定则是 | 校验通过后是 | 否 | 旧失败不变，新 Run 完成或阻断 | 已有绑定时否 / 异常时需要 |
| 15 有或无 Adoption | 原 Intent 与 Anchor | 两路径恢复中 | Adoption 槽位、绑定、Intent | 已绑定则是 | 按屏障恢复 | 否 | 完成或阻断 | 已有绑定时否 / 证明失败时需要 |

**跨生命周期 fencing 与 Adoption ABORT 故障推演**：A、B 为不同 Runtime；G 为持久世代，T 为 token；锁序缩写 L 表示世代→Session→Lease，I 表示其后 Intent→Anchor→Outcome；所有写入均须验证有效期、身份及其他必要业务条件。下表是设计预期，非实测结果。

| 场景 | 初始数据库状态 | 旧 Runtime | 新 Runtime | Generation | Token | 锁获取顺序 | 崩溃位置 | 是否允许写入 | 最终持久化状态 | 人工对账 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 删除前获 token | ACTIVE Lease | A 持 G1/T1 | 无 | 1 | 1 | L | A 停顿 | 有效且条件满足才允许 | 当前状态保留 | 否 |
| 2 Lease 已删除 | DELETED，无 Lease | A 持 G1/T1 | 无 | 1 | 1 | L | 删除提交后 A 恢复 | 否 | DELETED 不变 | 否 |
| 3 同 ID 重建 | ACTIVE 新 Lease | A 持 G1/T1 | B 持 G2/T1 | 2 | 1 | L | 重建后 A 恢复 | A 否，B 是 | G2 ACTIVE | 否 |
| 4 竞争 Outcome | 新世代运行中 | A G1/T1 | B G2/T1 | 2 | 1 | L→Outcome | A 恢复并发 | A 否，B 条件满足可写 | 仅 B 的结果 | 否 |
| 5 竞争 Checkpoint | 新世代运行中 | A G1/T1 | B G2/T1 | 2 | 1 | L→checkpoint | A 恢复并发 | A 否，B 条件满足可写 | 仅新世代 checkpoint | 否 |
| 6 删除与续租 | ACTIVE，无阻断 | A G1/T1 | 删除控制面 | 1 | 1 | 双方 L | 并发或一方提交后 | 按锁后状态与删除安全条件 | 续租有效或安全 DELETED | 条件未知时是 |
| 7 并发重建 | DELETED | 无 | B、C 并发创建 | 1→2 | 新 token | 双方 L | 分配中 | 仅一个创建，另者重读 | 单一 ACTIVE G2 | 否 |
| 8 Saver 独立连接 | ACTIVE G2 | A G1/T1 | B G2/T1 | 2 | 1 | Saver L→checkpoint | 写前 | A 否；禁止未校验父类写入 | 无旧写 | 旁路无法排除时是 |
| 9 TX #1 后 | PREPARED、active=cid | A 当前持有者 | B 接管 | 同世代 | 接管递增 | L→I | TX #1 提交后 | 满足无写证明才 ABORT | ABORTED，双槽 NULL | 证据不足时是 |
| 10 ABORT 后 | ABORTED、active NULL | A 崩溃 | B 接管 | 同世代 | 接管递增 | L→I | ABORT 提交后 | 重复仅读结果 | ABORTED 永久保留 | 否 |
| 11 ABORT 竞争 TX #2 | PREPARED | A 当前持有者 | B 接管或并发请求 | 同世代 | 按有效 Lease | L→I | 两事务竞争 | 仅符合证据的先提交者 | ABORTED 或 FINALIZED | 证据不足时是 |
| 12 ABORT 后重发 | 原 Run FAILED、ABORTED | A 已终结 | B 新 Run | 当前世代 | 当前有效 | L→阻断→Intent→Outcome | 新 TX #1 前后 | 完整准入后新 cid 可写 | 旧 ABORT 保留，新 Intent 独立 | 不满足安全证明时是 |

窗口 C 的 Adoption 安全 ABORT 保留 ABORTED，active 与两项 Adoption 槽位均 NULL；窗口 D 仅对无活跃 Intent 的孤立 RUNNING 状态分类，不把 ABORT 后 FAILED Run 误判为 RUNNING/NONE。存在已提交 Adoption 的 Completion ABORT 保留已提交配对槽位。

创建新 Run 前后均在 Lease 下重查旧 Run、成功操作和已有对账 Run；数据库唯一 operation_id、Task 绑定及 `session_leases FOR UPDATE` 共同阻止换 ID 绕过。崩溃重入先读取已有 Run、Intent、Anchor 和完成结果，活跃 Intent 按原窗口恢复，不重复创建或发送；多个 Runtime 只读同一成功事实，持有效 token 的写者才能推进。对账 Run 初始 RUNNING，`active_commit_id=NULL`；无 Adoption 为 NONE，已有 Adoption 为 COMMITTED 并保留原 adoption ID/revision（新 Run 的关联须来自已验证原 Intent，不重新提交 Adoption）。成功退款不等于 Context Commit：`run_finish` TX #1 才设置 completion 指针和 PENDING；仅 TX #2 成功才写 completion revision、清空 active，置 COMPLETED/COMMITTED、task_status=completed。TX #2 前不得宣称完成；崩溃按 Intent 窗口恢复。旧 Run 的 adoption 槽位永不改写。

**第二层 HITL 四分类**：权威读取完整 Root/Child Checkpoint、原 Task、approvals 和 refund_requests。`checkpoint.next` 只是待执行节点，非审批证明；须读取 `tasks` 中实际 Interrupt 及 child namespace、绑定与当前消费状态。普通暂停不是待审批；已消费 Interrupt 不得当待审批；快照不完整或消费状态无法证明为 UNKNOWN。`Command(resume=...)` 恢复原中断的节点，不能凭旧 Interrupt 重新发起退款。四类互斥且穷尽：

- `ABSENT_CONFIRMED`：第一层已排除成功、处理中、未知及冲突，且权威查询确认无有效待审批 Interrupt。fenced 单 PG 事务 CAS 旧 Run 为 FAILED，NONE 对应 `error.code="run_interrupted"`，COMMITTED 对应 `error.code="run_interrupted_after_adoption"`；保留原状态与 adoption 字段，`usage_complete=false`、`ended_at=now()`。新请求仍须通过 §4.3.1。
- `PRESENT_VALID`：完整待审批 child Interrupt 与原 Task、适用 Adoption、`get_application` / `_inspect_refund_checkpoint` 的 user_id、conversation_id、thread_id、task_id、subject_digest、interrupt_id、namespace、pending 状态及 approvals、refund_requests 全部匹配，且无已执行或冲突副作用；完成必要 `reservation.confirm_pause`，幂等 `bind_interrupt` 或精确核验已有绑定。fenced 单 PG 事务 CAS 原 Run 为 `WAITING_APPROVAL / NONE` 或 `WAITING_APPROVAL / COMMITTED`，保留 run_id、task_id、Approval、operation_id 和原 adoption 字段，`ended_at=now()`、`usage_complete=false`。不重建审批或重复工具和副作用；仅显式审批 resume 创建新 run_id 沿用原 task_id。
- `PRESENT_CONFLICT`：身份、Task、适用 Adoption、Approval 或 Interrupt 绑定存在明确可验证矛盾时，按 §4.3.1 同一 fenced 事务插入 ACTIVE 阻断并 CAS 旧 Run 为 FAILED/NONE 或 FAILED/COMMITTED，`error.code="approval_interrupt_conflict"`，rowcount 为 1；保留原 adoption 字段，禁止普通重试。
- `UNKNOWN`：PG 不可用、Checkpoint 读取失败或不完整、审批/退款无法查询或证据不足；不得伪造缺失或冲突，不新建阻断、不收敛 FAILED 或 WAITING_APPROVAL，保持旧 RUNNING/NONE 或 RUNNING/COMMITTED。准入强制先收敛，返回 `state_unavailable` 或可重试临时错误，存储恢复后重分类。

所有写事务遵守 §4.3 完整锁序，核验写者三元组、预期身份、状态与版本，所有条件写 CAS 的 `rowcount == 1`，任一失败整事务回滚。不得在持核心锁时调用另开事务的 `get_operation`，须使用同连接事务接口完成复核；真实 PG 全路径死锁测试仍是必备门禁。

**恢复窗口与校验映射**：共同获取 Lease，读取 Root / Child Checkpoint、Anchor、活跃 Intent、Override 和旧 outcome 并分类；写入时同事务复核 Lease 与 fencing。

| 人工对账与故障 | 权威动作及结果 |
| --- | --- |
| 明确冲突 | ACTIVE 与旧 outcome 同事务提交；提交前崩溃重做分类。 |
| UNKNOWN / PG 不可用 | 活跃阻断保持；尚未建阻断时旧 RUNNING 保持，拒绝所有新 Run，恢复读取后重新分类。 |
| 对账处理中 | CAS 为 RECONCILING，继续阻断；重启从 PG 恢复并重新核验。 |
| 核验成功 | 校验完整关联和副作用，CAS RESOLVED；只允许原 Task 显式审批 resume，旧 SSE 不重发。 |
| 不可恢复 | 权威确认安全终结后 CAS TERMINATED；保留墓碑、Adoption 和 Anchor，禁止原审批/Task 恢复；不能证明安全时继续阻断。 |
| 重复或并发人工请求 | 同 Lease、锁序及版本 CAS；重读并返回同一已完成或处理中结果，身份不一致拒绝。 |
| 解除后立即崩溃 | RESOLVED 是持久结果，重新核验后由明确 resume 创建新 Run；已创建则查权威 Run，不重复执行。 |
| 双实例恢复或换 run_id/task_id | Lease/token 和单事务准入只允许一个写者；会话活跃阻断先拦截，终止墓碑禁止旧 Task 恢复；副作用按 operation_id 核对。 |

**十类故障注入矩阵（两种 Adoption 路径均适用）**：

| 场景 | 收敛与并发契约 |
| --- | --- |
| 1 Interrupt 已落盘、Outcome 未更新即崩溃 | 重读完整 child 和审批、退款；有效时分别 CAS WAITING_APPROVAL/NONE 或 COMMITTED，保留原身份。 |
| 2 无 Adoption 冲突检测后、创建阻断前崩溃 | 旧 RUNNING/NONE 原样保留，接管者重新分类，准入不得抢先创建。 |
| 3 创建阻断与更新 Outcome 间崩溃 | 同一 PG 事务全部提交或全部回滚；检查 CAS 行数为 1。 |
| 4 两 Runtime 同时接管无 Adoption Task | Lease 行锁、数据库时间和 fencing 只允许当前持有者提交；旧 token 回滚。 |
| 5 创建新 Run 与冲突检测并发 | 所有入口先分类，再以同一 Lease 和锁序复核阻断及旧 Run；不得越过未收敛 RUNNING。 |
| 6 人工解除后立即崩溃 | 重启读取持久 RESOLVED；重核证据，只有显式 resume 可继续原 Task，不重发旧 SSE。 |
| 7 人工解除与重复审批并发 | Lease、版本 CAS 串行；重读决定和已有 Run，幂等返回，不重复副作用。 |
| 8 PG 暂不可用 | UNKNOWN；保持旧 RUNNING 或现有活动阻断，拒绝新 Run，恢复后重查。 |
| 9 退款成功而审批恢复或 Outcome 未落盘 | 第一层成功短路，按上文旧 Run 收敛与新 reconcile Run 完成原 Task；证据不足 UNKNOWN。 |
| 10 更换 run_id 或 task_id 绕过 | 会话 thread 级活动阻断优先于全部入口及普通失败重试；终止墓碑禁止原 Task、审批及 operation 恢复。 |

**退款优先对账的十二类故障注入矩阵**（均验证两种 Adoption、身份、锁序与 fencing）：

| 场景 | 权威动作 |
| --- | --- |
| 1 成功后 Outcome 前崩溃 | 第一层成功，旧 RUNNING CAS 失败并创建受控对账 Run，完成 TX #2 才完成 Task。 |
| 2 成功后 Checkpoint 前崩溃 | 重查成功事实及可信恢复位置；无法证明位置时阻断，不重放退款。 |
| 3 成功而本地业务更新前崩溃 | 本地模拟订单和申请同事务，不能有此已提交中间态；提交未知重查，外部支付情形保持未知，均不重发。 |
| 4 旧 Run 已误标 FAILED | 保留不可逆历史，验证原 Task 和成功事实后受控新对账 Run，禁止普通重试。 |
| 5 两 Runtime 查询 | 可重复读取同一结果，Lease 串行创建，失效 token 写入回滚。 |
| 6 查询 UNKNOWN | 原持久状态不变，拒绝新 Run，恢复后重查。 |
| 7 PENDING 时并发重执行 | 阻断全部新执行和重发，等待权威结果。 |
| 8 成功对账事务后崩溃 | 重读已有 Run 和 Intent；TX #2 已提交则读取终态，否则按提交窗口恢复。 |
| 9 新 Run 试图重复退款 | reconcile 仅允许原 operation 读结果；身份和执行入口阻断副作用。 |
| 10 人工对账与查询并发 | Lease、版本 CAS 串行，锁后重查；未知不解除，冲突不覆盖。 |
| 11 已 Adoption 恢复 | 保留原 adoption ID/revision 和 Anchor；只有 completion TX #2 后 Task 完成。 |
| 12 无 Adoption 恢复 | completion TX #2 前保持 NONE 或提交中 PENDING，不凭退款成功伪造 COMMITTED。 |

**第二十轮新增十二类故障推演**（与既有 27 类并列，实施期共 39 类；此处为预期，非实测）：

| 场景 | 初始状态 | Thread Generation | 业务身份 | 并发或崩溃位置 | 锁顺序 | 允许的操作 | 拒绝的操作 | 最终持久化状态 / 人工对账 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 退款后重建 | 退款已终结、Session 保留 | G→G+1 | 同用户会话订单 | 重建 | 世代→Session→Lease→业务 | 审计读取、建新世代 | 新世代继承旧退款 | 原退款留 G；成功订单仍全局唯一 |
| 2 审批并发 | 旧审批终结、新审批创建 | G 与 G+1 | 两个申请 | 新旧请求竞争 | 世代→Session→Lease→业务 | 新世代有效审批 | 旧审批被新 Task 引用 | 各归原世代；证据不明阻断 |
| 3 Summary 归属不明 | 旧行缺可信绑定 | 未知 | user/conversation | 预检 | 停写迁移锁 | 导出清单 | 猜测 G 或 thread | 回滚，人工核对 |
| 4 回填崩溃 | 停写、事务未提交 | 迁移目标 1 | 旧会话 | 回填中 | 停写迁移锁 | 重启后检查并重新迁移 | 部分切换服务 | 整事务回滚；文件不变 |
| 5 复合 FK 孤儿 | 父子闭包断裂 | 未知 | 原父子 ID | 预检或约束验证 | 停写迁移锁 | 导出对账清单 | 跳过或猜测父记录 | 回滚，人工修复后重试 |
| 6 关闭与递增竞争 | ACTIVE 或 DELETED | G→G+1 | 同 thread | 两事务争锁 | 世代→Session→Lease→业务 | 锁后重读并符合状态的转换 | 并行覆盖、跳代写入 | 串行提交或回滚 |
| 7 引用旧 Summary | 旧 Summary 保留 | G 与 G+1 | 同用户会话 | 新建引用 | 世代→Session→Lease→业务 | 同世代 Summary | 跨世代 FK | 插入失败，事务回滚 |
| 8 error 公开事件 | 待对账失败 | 当前 G | 原 Run/Task | error 入队后、done 前崩溃 | 已提交 UNKNOWN 屏障 | 两事件透传 PENDING 与 true；查询权威 Run | 提前定格发布结果 | 保持 UNKNOWN，不重发 |
| 9 done 格式化 | 待对账失败 | 当前 G | 同一 Run/Task | 全序列尝试后、结果回写前崩溃或回写失败 | 已提交 UNKNOWN 屏障 | JSON 保留两标识，查询 get_run | 输出成功终态或猜测结果 | 保持 UNKNOWN，提交不确定须权威回读 |
| 10 队列满 | error 已入队 | 当前 G | 原 Run | done 触发 QueueFull，close 清空队列 | 已提交 UNKNOWN 屏障 | 全序列尝试后条件记 INCOMPLETE 并查询 Run | 记 ENQUEUED、断言送达或重发旧流 | INCOMPLETE；回写未确认按 UNKNOWN 及权威回读处理 |
| 11 客户端混淆 | 普通或待对账失败 | 当前 G | 原 Run | 字段缺失或旧客户端 | 无额外数据库锁 | get_run 权威查询 | 把缺标识视作不可逆 | 状态以数据库为准 |
| 12 Saver 旁路 | 运行角色 | 当前 G | 原 thread | 调 prune/aprune/setup | 不获取写锁即拒绝 | 管理角色迁移 setup | 运行角色调用危险接口 | 原持久状态不变 |

| 窗口 | 专属校验及动作 |
| --- | --- |
| A（状态 3 / 6 / 7） | 未冻结 PREPARED、Checkpoint 为 base 且存在目标常规 Pending Writes；校验 base Anchor、Intent 和 §5.2 六项证明。全部通过才受控恢复并 TX #2；失败原子冻结。已冻结先拦截，禁止进入本窗口。 |
| B（状态 4） | Checkpoint 为 Intent target；校验 Intent、base Anchor、目标 Frontier、Revision / Summary / Archive，执行 TX #2；不要求六项证明。 |
| C（状态 2） | PREPARED、Checkpoint 为 base 且无目标常规写入；校验 base Anchor、Intent 和适用 NULL_TASK_ID 规则，再 fenced 事务 ABORT；不要求六项证明。 |
| D（状态 5a） | 校验适用的 FINALIZED Adoption、Anchor、旧 outcome 和无活跃 Intent，先退款层，只有无副作用才进入 HITL 四分类；不要求六项证明。 |
| 5b | 核验 FINALIZED Completion、Anchor 与权威终态 outcome；不要求六项证明。 |
| 8 / 9 / 10 | 核验 Anchor 父链、Checkpoint 和 Intent 的对应关系及身份 / 内容完整性；漂移、回退或损坏 fail-closed，保留已提交 adoption 字段；不要求六项证明。 |

---

## 6. 多实例 Fencing 与 `FencedPostgresSaver` 完整兼容性（关闭 P2-02）

### 6.1 `[已证实源码]` 已安装 `AsyncPostgresSaver` 真实行为
核查 `.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py`：
1. `AsyncPostgresSaver._cursor`（`aio.py:417-457`，方法定义行 418）从 `self.conn` 取连接；`pipeline=True` 时按已有 pipeline、支持情况选 pipeline 或 transaction。`AsyncPostgresSaver.adelete_thread` 在 `aio.py:345`，`AsyncPostgresSaver.aprune` 在 `aio.py:368`。
2. `AsyncPostgresSaver.aput`（`aio.py:237-310`）分离原始值与 `_DeltaSnapshot`/blob（`_dump_blobs`），先 `executemany(UPSERT_CHECKPOINT_BLOBS_SQL)`，再 `execute(UPSERT_CHECKPOINTS_SQL)`（含 `Jsonb(copy)` 与 `Jsonb(get_serializable_checkpoint_metadata(config, metadata))`），返回仅含 `thread_id`/`checkpoint_ns`/`checkpoint_id` 的 `next_config`（**剥离额外键**）。
3. `AsyncPostgresSaver.aput_writes`（`aio.py:312-344`）根据 `all(w[0] in WRITES_IDX_MAP for w in writes)` 动态选择 **`UPSERT_CHECKPOINT_WRITES_SQL` 或 `INSERT_CHECKPOINT_WRITES_SQL`**，并用 `_dump_writes` 序列化后 `executemany`。

### 6.2 `[V7-03 计划实现]` `FencedPostgresSaver(AsyncPostgresSaver)` 扩展边界

已安装 AsyncPostgresSaver 与 PostgresSaver 的公开 callable 枚举相同：`acopy_thread, adelete_for_runs, adelete_thread, aget, aget_delta_channel_history, aget_tuple, alist, aprune, aput, aput_writes, copy_thread, delete_for_runs, delete_thread, from_conn_string, get, get_delta_channel_history, get_next_version, get_tuple, list, prune, put, put_writes, setup, with_allowlist`。实施时重新枚举并对新公开入口 fail-closed。

| 分类 | 接口及约束 |
| --- | --- |
| 允许 | `aput`、`aput_writes` 仅经同连接同事务完整 fencing；`aget`、`aget_tuple`、`alist`、`aget_delta_channel_history` 为隔离后的读操作；`get_next_version` 为纯辅助。同步读 `get`、`get_tuple`、`list`、`get_delta_channel_history` 仅在不绕过同一隔离边界时使用。 |
| 明确拒绝 | `put`、`put_writes`、`delete_thread`、`adelete_thread`、`prune`、`aprune`、`copy_thread`、`acopy_thread`、`delete_for_runs`、`adelete_for_runs`；不得通过独立同步 Saver 或 `from_conn_string` 获取未受控写入口；`with_allowlist` 不得产生绕过封堵的实例。 |
| 受限管理 | `setup` 仅迁移角色执行；普通运行数据库角色无 DDL 权限，运行期 Saver 禁止调用 setup。 |

- 现有独立 `autocommit=True` 池绝不可用于该 Saver；覆盖同步 `put`、`put_writes` 直接拒绝，不允许通过父类 `run_coroutine_threadsafe` 或独立同步 `PostgresSaver` 旁路。普通 `delete_thread`、`adelete_thread` 及其他破坏性写方法显式拒绝，唯有 §2.1 的受控删除事务可清理。实施期枚举全部父类公开写方法并验证无继承旁路。
- **连接池配置**：使用独立 `autocommit=False` 的 `AsyncConnectionPool`（`supports_pipeline=False`），确保每次写操作处于显式 `async with conn.transaction():` 中。
- **写者传播机制**：`AgentRuntime._execute` 在当前 asyncio Task 设置 `ContextVar[(thread_id, thread_generation, fencing_token)]`；Root、Child、continue、resume 和 interrupt 的实际传播均须测试，缺失或 thread 不匹配 fail-closed。
- **100% 保留父类全部语义**：`FencedPostgresSaver` 仅在写路径引入私有 `_fenced_cursor(thread_id)`，并在重写 `aput` 与 `aput_writes` 时**逐行保留**父类全部逻辑：
  - `_fenced_cursor(thread_id)` 从独立非 autocommit 池取得连接并开启显式事务，按 §4.3 锁 generation、Session、Lease，验证 ACTIVE、完整三元组及锁后 `lease_expires_at > clock_timestamp()`，在同一个 cursor 执行 SQL；任何失败回滚。
  - `aput` 在该 `cur` 上完整执行父类 `_DeltaSnapshot`/blob 拆分、`UPSERT_CHECKPOINT_BLOBS_SQL`、`UPSERT_CHECKPOINTS_SQL` 与 `get_serializable_checkpoint_metadata`，并返回原样 `next_config`；
  - `aput_writes` 在该 `cur` 上完整保留父类 `UPSERT_CHECKPOINT_WRITES_SQL if all(w[0] in WRITES_IDX_MAP for w in writes) else INSERT_CHECKPOINT_WRITES_SQL` 分支与 `_dump_writes` 逻辑；
  - 读方法（`aget_tuple`、`alist`）保持父类行为不变。
- **同库业务副作用与非 PG 外部边界**：
  - 所有同库上下文和业务副作用在同一写事务按 §4.3 校验完整三元组、Session 和锁后时钟；不得借用独立连接的预检查。
  - **本地 Archive 文件**（`app/context/archive_store.py`）：临时文件以 `os.link` 原子不覆盖发布，已存在时校验字节一致；新世代路径纳入 `thread_generation` 命名空间，旧文件原路径只读。受 Lease 保护的 PG 事务将 `context_archive.status = 'READY'` 后才作为权威可读记录；僵尸残留未引用文件不影响权威状态，由受控 GC 清理；
  - **外部 LLM Provider HTTP 调用**：非 PG 事务资源，明确为**至少一次**，僵尸实例发出的冗余调用无法通过 `FencedPostgresSaver` 或业务表落盘。

---

## 7. 模型调用至少一次语义、Root/Child Override 与旧 Checkpoint 兼容（关闭 P2-03）

### 7.1 四种计数严格分离与模型至少一次语义
- **1. 模型 HTTP 调用（至少一次）**；**2. Graph 节点执行（至少一次）**；**3. Checkpoint 提交（受 `(thread_id, thread_generation, fencing_token)` 严格保护）**；**4. 最终 SSE 交付（断连时未知，客户端可回查）**。
- `[已证实源码]`：[app/runtime/run_scope.py:127](../../app/runtime/run_scope.py#L127) 的 `before_attempt` 仅在存在 `selection_reservation` 时做持久预留，不覆盖全部节点。复用 `PREPARED` Override 避免重复压缩，不消除节点写 Checkpoint 前崩溃时的业务模型重放。可复用节点：`retrieve_knowledge`（V6 `call_records`）、`on_compact`（Override）；必须重调节点：`supervisor.route`、`select_retrieval_tool`、`assess_evidence`、`generate_answer`。

### 7.2 旧 Checkpoint 互斥兼容与单事务引导迁移（关闭 P2-03）
当 `context_history_anchor` 无记录时，严格按 **优先级 1 → 优先级 2 → 优先级 3** 互斥判定；**`Anchor 1` 仅代表建立时刻的可信起点，不声称检测建锚前漂移**：

| 互斥优先级 | 识别条件 | 校验与单事务动作（Lease + `(thread_id, thread_generation, fencing_token)` 保护） | 是否允许 `continue`/`resume` 写入 |
| --- | --- | --- | --- |
| **优先级 1：旧在线压缩遗留** | Root 或 Child `context_history` 含 `summary:{sid}` 且（`context_ref is None` 或 `sid != context_ref["summary_id"]`） | 用 `_verify_bound_history` 校验 `summary:{sid}` 与全部 `Archive`：<br>• 失败 → **拒绝恢复（`state_unavailable`），保护原始 Archive 不动**。<br>• 成功且任务活跃（`NEEDS_INPUT`/`WAITING_APPROVAL`）→ 在 **同一个 PG 事务** 内原子写入 `Anchor 1`（基于 Canonical `context_ref` 或 `epoch_id=0`）**并**写入 `context_run_override(generation=1, status='CHECKPOINT_BOUND', bound_checkpoint_id=legacy_cp_id, legacy_migrated=true)`（任一失败整体回滚，杜绝“已建 Anchor 但未迁 Override”的崩溃空洞！）。<br>• 成功且任务已终结（`COMPLETED`/`REJECTED`）→ 仅单事务写入 Canonical `Anchor 1`。 | **迁移成功后允许**在完整 Lease + Fencing 下执行 `continue`/`resume`、审批与写新 Checkpoint；下一次写 Checkpoint 时将 `active_override_id` 写入新快照并更新 `bound_checkpoint_id` |
| **优先级 2：已采纳 Summary** | 非优先级 1，且 `context_ref = {revision, summary_id}` 非空 | 执行 `_confirm_context` + `_verify_bound_history` 全通过后，单事务写入 `Anchor 1 (epoch_id=revision)` | **校验通过后允许**正常写入 |
| **优先级 3：无 Summary** | 非优先级 1，且 `context_ref is None` | 校验归属、`public_message_metadata` 与文本范围通过后，单事务写入 `Anchor 1 (epoch_id=0)` | **校验通过后允许**正常写入 |

### 7.3 Root / Child / DB 七态权威恢复矩阵（完全闭合 P2-03）
DB `context_run_override`（归属 `(thread_id, task_id, generation)` + `uq_active_task_override`）为内容唯一权威；Checkpoint 仅存 `active_override_id`，严禁“谁晚信谁”：

| # | Root `active_override_id` | Child `active_override_id` | DB 活跃 Override (`PREPARED`/`CHECKPOINT_BOUND`) | 判定与恢复动作 |
| --- | --- | --- | --- | --- |
| 1 | `O1` | `O1`（或无子图） | `O1`（同 `task_id`） | **一致**：若 `PREPARED` 则推进 `CHECKPOINT_BOUND`，以 `O1` 恢复 |
| 2 | `None` | `O1`（子图内生成后 `interrupt`） | `O1`（同 `task_id`） | **合法子图挂起**：校验归属后推进 `CHECKPOINT_BOUND(bound_checkpoint_id=child_cp_id)`，以 `O1` 恢复 |
| 3 | `O1` | `None`（Supervisor 生成后进子图前中断） | `O1`（同 `task_id`） | **合法父图挂起**：以 `O1` 恢复并经 `SpecialistInput.active_override_id` 传子图 |
| 4 | `None` | `None` | `O1 (PREPARED)` 且 `base_frontier == 当前 Canonical` | **节点提交前崩溃**：复用 `O1`（不重跑压缩），下一次写 Checkpoint 时绑定 |
| 5 | `None` | `None` | `O1 (CHECKPOINT_BOUND, legacy_migrated=true)` 且 `bound_checkpoint_id == 当前旧快照 ID` | **合法旧在线压缩迁移状态**：以 `O1` 恢复，下一次 `continue`/`resume` 写新 Checkpoint 时填入 `active_override_id = O1` 并更新 `bound_checkpoint_id` |
| 6 | `None` | `None` | `O1 (CHECKPOINT_BOUND, legacy_migrated=false)` | **引用丢失异常**：**拒绝自动恢复**（`state_unavailable`） |
| 7 | `O1` | `O2`（`O1 != O2`）；或任一引用在 DB 缺失/异 Task/`DISCARDED` | 冲突/缺失 | **权威冲突**：**拒绝自动恢复**（`GraphProtocolError` / `state_unavailable`） |

---

## 8. Frontier 确定性序列化协议与完整测试向量（`history-frontier-v2`，关闭 P2-04）

### 8.1 范围、分组与编码规范
1. **允许类型**：普通 `HumanMessage`（`role="human"`，`content: str`）与普通 `AIMessage`（`role="ai"`，`content: str`，`tool_calls` 与 `invalid_tool_calls` 必为空）。
2. **二维 `interactions` 分组规则（对齐 `agent_runtime.py:1003-1031`）**：
   - 从 `AgentState.messages` 与 `public_message_metadata` 过滤出 `task_status in ("completed","rejected")` 的合法文本消息（排除待采纳 `plan["message_ids"]`）；
   - 按 `task_id` 连续分组；**严禁空组**；**每组必须以 `human` 开头且以 `ai` 结尾**（多轮澄清任务组内中间消息可为 `human` 或 `ai`）；全局 NFC `id` 严禁重复；空历史表示为 `interactions: []`。
3. **编码规则**：`json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)`；UTF-8 编码；所有字符串经 Unicode NFC 规范化；任意字典发生 NFC 键碰撞抛 `ValueError`；`epoch_id` 为非负 `int`（拒绝 `bool`）；`summary_id`/`summary_content_hash` 在 `epoch_id == 0` 时显式序列化为 `null`；严禁 `str(message.content)`。

### 8.2 表 A：9 组合法正向测试向量（Python 3.13.7 实测可复算，全部满足分组规则）

| 向量 | UTF-8 字节数 | 完整规范化 UTF-8 JSON（精确输入与序列化字节） | SHA-256 |
| --- | --- | --- | --- |
| `V0_empty` | 110 | `{"epoch_id":0,"interactions":[],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `b2f65600bfe8bc8ab151212cac1ecc60c3fe7f5473edbb8ee2b3ea3318db10db` |
| `V1_base` | 235 | `{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗？","id":"u:1","role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `137a438fe1d9cb4e93ac28b9cb9f033f0fa39702d259d2bbf310a8232222f75c` |
| `V2_diff_id` | 235 | `{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗？","id":"u:2","role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `082a34aa0225c8c270b1ff91a756b0e401e6e0ab121378857f449d400f09745d` |
| `V3a_role_human` | 254 | `{"epoch_id":0,"interactions":[[{"content":"查订单","id":"u:1","role":"human"},{"content":"ORD-1","id":"m:2","role":"human"},{"content":"已找到","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `6adcc5b461c628c71bfc1dd4de44e6a2da45180d5360580fe663bce99b111c2a` |
| `V3b_role_ai` | 251 | `{"epoch_id":0,"interactions":[[{"content":"查订单","id":"u:1","role":"human"},{"content":"ORD-1","id":"m:2","role":"ai"},{"content":"已找到","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `99d2a3e618602a6962e2c43250c0c763ce8e9e5953870cb314447bad2e6d9eed` |
| `V4_diff_content` | 233 | `{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗?","id":"u:1","role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `5e8fda027e6138157b82a5c5448588e13ea7c6c9dd1e7c4c015fed554ddbce7e` |
| `V5_nfc`（输入 `"caf\u00e9"` 与 `"cafe\u0301"` 均同右列） | 197 | `{"epoch_id":0,"interactions":[[{"content":"café","id":"u:1","role":"human"},{"content":"ok","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `809fe0e23730bad2a02ba532816dfe69ecdbf2b2a7fdf23387b6ac993df8d2fa` |
| `V6_key_order`（输入键乱序 `content,role,id`） | 235 | `{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗？","id":"u:1","role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summary_id":null,"version":"history-frontier-v2"}` | `137a438fe1d9cb4e93ac28b9cb9f033f0fa39702d259d2bbf310a8232222f75c` |
| `V7_with_summary`（`summary_text="用户咨询了模拟退款审批流程。"`） | 177 | `{"epoch_id":1,"interactions":[],"summary_content_hash":"6a3b189b33e7f646cce5f80dd05567ff37ec0401ef8c9262f67cdb899c13c9ae","summary_id":"sum-001","version":"history-frontier-v2"}` | `05b4457f63ce0d39d6224b2c70166ed84d5c779e7f61333477ef52bb80fdfca2` |

- `V0_empty` 精确 UTF-8 Hex（110 B）：`7b2265706f63685f6964223a302c22696e746572616374696f6e73223a5b5d2c2273756d6d6172795f636f6e74656e745f68617368223a6e756c6c2c2273756d6d6172795f6964223a6e756c6c2c2276657273696f6e223a22686973746f72792d66726f6e746965722d7632227d`；其余所有向量均由表内“完整规范化 UTF-8 JSON”列按 `str.encode("utf-8")` 唯一确定。

### 8.3 表 B：8 组显式拒绝测试向量

| 编号 | 非法输入场景 | 预期异常 |
| --- | --- | --- |
| `R1_starts_with_ai` | 交互组首条消息 `role="ai"` | `ValueError` |
| `R2_ends_with_human` | 交互组末条消息 `role="human"` | `ValueError` |
| `R3_empty_group` | `interactions=[[]]` | `ValueError` |
| `R4_duplicate_id` | 全局出现两条相同 NFC `id` | `ValueError` |
| `R5_nfc_key_collision` | 字典同时含 `"caf\u00e9"` 与 `"cafe\u0301"` 键 | `ValueError` |
| `R6_tool_message` | 含 `ToolMessage` | `ValueError` |
| `R7_ai_with_tool_calls` | 含带 `tool_calls` 或 `invalid_tool_calls` 的 `AIMessage` | `ValueError` |
| `R8_system_or_non_str` | 含 `SystemMessage`、未知 `BaseMessage` 子类或非 `str` `content` | `ValueError` / `TypeError` |

### 8.4 Summary 兼容与 V7-02 契约保护
- 持久化与校验层 100% 保持 `summary:{summary_id}` 与 `summary.text`；仅在最终模型渲染边界将 `summary.text` 封装为低信任 `HumanMessage`（`{"content":...,"epoch_id":...,"summary_id":...,"type":"untrusted_epoch_summary"}`），严禁进入 `SystemMessage` 或 `TrustedContext`。
- 保持 **V7-02 四重指纹**（`static_prefix_hash`、`static_binding_hash`、`user_context_hash`、`input_hash`，`input_hash` 在渲染后计算）+ **V7-03 独立历史观测字段**（`history_frontier_hash`）；`history_frontier_hash` 严禁混入未来 V7-04 `prompt_cache_key`，也不等同于供应商 KV Cache 命中。

---

## 9. 正常执行时序图（含 `confirm_adoption` 屏障与先 TX #2 后 SSE）

```mermaid
sequenceDiagram
    participant Client
    participant RT as AgentRuntime
    participant Lease as session_leases (PG)
    participant SUP as supervisor (Superstep 1)
    participant BAR as confirm_adoption (Superstep 2)
    participant FIN as run_finish (最终 Superstep)
    participant Saver as FencedPostgresSaver
    participant PG as Context Tables (PG)

    Client->>RT: 新请求 (user_id, conversation_id)
    RT->>Lease: 1. Acquire Lease → (thread_id, G, T) (写 ContextVar)
    RT->>Saver: 2. aget_tuple 读取 Checkpoint + pending_writes
    RT->>PG: 3. 先分类旧 Run 退款结果，必要时再分类 Interrupt；按锁序验 (thread_id, thread_generation, fencing_token)、检查阻断及 Intent 后准入
    opt 存在待采纳 context_adoption plan
        SUP->>PG: 4a. TX #1 (PREPARE): 按锁序验 (thread_id,G,T) → 写 Intent(EPOCH_ADOPTION, pending-output-v1) + 绑定 outcome(active_commit_id, rowcount==1)
        SUP->>Saver: 4b. Superstep 1 结束同步落盘 aput_writes + aput (单事务验 (thread_id,G,T))
        BAR->>Saver: 4c. Superstep 2 屏障读取已提交快照并重算 frontier
        BAR->>PG: 4d. TX #2 (单事务原子): 按锁序验 (thread_id,G,T) + 切 Anchor + Revision=APPLIED + Override=PUBLISHED + outcome(adoption ID 和 revision, active=NULL, RUNNING/COMMITTED) + Intent=FINALIZED
    end
    Note over BAR,FIN: route_after_supervisor → Specialist / clarification → response(写 AI) → run_finish (若下游失败保留 FAILED/COMMITTED)
    opt 已审批退款并权威确认成功，需对账恢复
        RT->>PG: 校验原 Task 与成功 operation；查询已有 reconcile_run_bindings
        RT->>PG: 无绑定且准入通过时持 Lease 原子创建 RECONCILE Outcome 和绑定；已有绑定复用
    end
    opt task_status IN (COMPLETED, REJECTED)
        FIN->>PG: 5a. TX #1 (PREPARE): 按锁序验 (thread_id,G,T) → 写 Intent(TASK_COMPLETION, pending-output-v1) + outcome(COMMIT_PENDING/PENDING, rowcount==1)
        FIN->>Saver: 5b. 最终 Superstep 同步落盘 aput_writes + aput (单事务验 (thread_id,G,T))
        RT->>Saver: 5c. 重读已提交快照并重算 frontier
        RT->>PG: 5d. TX #2 (单事务原子): 按锁序验 (thread_id,G,T) + 切 Anchor + outcome(completion ID 和 revision, active=NULL, COMMITTED) + Intent=FINALIZED
    end
    RT->>PG: 6. Persist UNKNOWN before terminal SSE; if unconfirmed do not publish
    RT-->>Client: 7. Publish and best-effort persist actual enqueue result
    RT->>Lease: 7. finally 释放 Lease (RELEASED)
```

---

## 10. 崩溃恢复、Pending Writes 受控重放与续接时序图

```mermaid
sequenceDiagram
    participant RT as AgentRuntime
    participant Lease as session_leases (PG)
    participant LG as LangGraph Pregel (_loop.py)
    participant Saver as FencedPostgresSaver
    participant PG as Context Tables (PG)

    RT->>Lease: 1. 重启/恢复 Acquire Lease → (thread_id, thread_generation, fencing_token) = (thread_id, G, T+1) (写 ContextVar)
    RT->>Saver: 2. aget_tuple 读取完整 Checkpoint + pending_writes (Root & Child)
    RT->>PG: 3. 先读取持久审批阻断，再读 Anchor、活跃 Intent、Override 与旧 outcome
    RT->>RT: 4. 校验可读性与身份；已冻结先拒绝自动恢复，新 Run 与新 Commit
    alt 已冻结 PREPARED
        RT-->>RT: 返回 context_commit_rejected，等待人工对账
    else 未冻结，按 §5.3 分类恢复窗口
    alt 窗口 A: PREPARED 且 Checkpoint 为 base 且存在目标常规 Pending Writes
        RT->>RT: 校验 base Anchor 与 Intent，执行 §5.2 六项证明
        alt 六项证明全部通过
            RT->>LG: 第 1 次外部 ainvoke None，recovery_config 无 checkpoint_id，interrupt_after source_node，durability sync
            LG->>Saver: 重放已证明写入并持 fencing 落盘 target Checkpoint
            LG-->>RT: 停顿并返回，不推进下游
            RT->>PG: 同一有效 Lease 校验目标 Frontier，单事务 TX #2 并断言 outcome rowcount 为 1
            opt EPOCH_ADOPTION 且需要继续 Graph
                RT->>LG: TX #2 后第 2 次独立 ainvoke None，从最新 checkpoint 续跑；无 checkpoint_id 和 interrupt_after，沿用 Run、Task 与有效 Lease
                RT-->>RT: 续跑前或途中崩溃后，接管者重新获取 Lease、递增 token、校验 generation；读取活跃 Intent、最新 Checkpoint 和适用 pending writes、Canonical Anchor、RunOutcome，按 §5.3 完整矩阵分类：满足全部前提才 5a；Completion PREPARED 为 2 / 3 / 4 / 7；Completion 终态为 5b；未知或漂移拒绝推进；保留 Adoption、退款幂等和原 Run / Task 身份
            end
        else 任一证明失败
            RT->>PG: 锁 Lease 验 fencing 后原子冻结 PREPARED，outcome FAILED / PENDING，保留 active_commit_id
            RT-->>RT: 拒绝自动恢复与新 Run，等待人工对账
        end
    else 窗口 B: PREPARED 且 Checkpoint 为 Intent target
        RT->>PG: 校验 Intent、base Anchor、目标 Frontier、Revision、Summary、Archive；按锁序验 (thread_id, thread_generation, fencing_token) 执行 TX #2
    else 窗口 C: PREPARED 且 Checkpoint 为 base，无目标常规写入；ABORT 保留 ABORTED，active 与未提交 adoption 槽位均 NULL
        RT->>PG: 校验 Intent、base Anchor 和适用 NULL_TASK_ID；按锁序验 (thread_id, thread_generation, fencing_token)，单事务 ABORT Intent 并收敛 outcome
    else 窗口 D: 无活跃 Intent，孤立 RUNNING / NONE 或 RUNNING / COMMITTED
        RT->>PG: 核验 Anchor、适用 Adoption 与旧 outcome，先查询退款副作用
        alt OPERATION_SUCCEEDED
            RT->>PG: 先读取 reconcile_run_bindings、旧 Run 与成功退款事实
            alt 绑定有效且已存在
                RT->>RT: 复用原 reconcile_run_id；终态幂等返回
            else 绑定异常或摘要不匹配
                RT-->>RT: 阻断并人工对账
            else 无绑定且完整校验通过
                RT->>PG: 持 Lease 原子写 RECONCILE Outcome 与绑定，CAS 旧 Run
            end
            RT->>PG: 可恢复时按原 Intent 执行 run_finish TX 1 和 TX 2
        else OPERATION_PENDING_OR_UNKNOWN
            RT-->>RT: 保持原态并阻断新 Run，等待权威结果
        else OPERATION_CONFLICT
            RT->>PG: fenced 事务写 ACTIVE 阻断并 CAS 旧 Run，人工对账
        else OPERATION_NONE_OR_DEFINITIVE_NO_EFFECT
        RT->>PG: 权威查询 child Interrupt，进入第二层
        alt ABSENT_CONFIRMED
            RT->>PG: fenced 事务收敛 FAILED / 原 NONE 或 COMMITTED，写对应中断错误，保留 adoption 字段
            RT->>RT: 通过准入后可请求新 Run
        else PRESENT_VALID
            RT->>PG: 校验 Task、Adoption、get_application 和 _inspect_refund_checkpoint；完成必要 confirm_pause，幂等补齐或精确核验绑定
            RT->>PG: fenced 事务 CAS 为 WAITING_APPROVAL / 原 NONE 或 COMMITTED，保留身份和 adoption 字段
            RT->>RT: 旧 Run 收敛后，持有效 Lease 且收到明确审批 resume 才创建新 Run 沿用原 task_id
        else PRESENT_CONFLICT
            RT->>PG: 锁 Lease 验 fencing；同事务写 ACTIVE 阻断并 CAS 旧 outcome 为 FAILED / 原 NONE 或 COMMITTED
            RT-->>RT: 禁止普通重试；人工核验后 CAS RESOLVED 或安全终止，未知保持阻断
        else UNKNOWN
            RT-->>RT: 保持 RUNNING / 原 NONE 或 COMMITTED，返回 state_unavailable；存储可读后重新分类，禁止新 Run
        end
        end
    else 状态 5b: Completion 已提交终态
        RT->>PG: 核验 Completion、Anchor 与 outcome，读取权威终态
    else 状态 8 / 9 / 10: 回退、漂移或损坏
        RT-->>RT: fail-closed，按矩阵处理并保留已提交 adoption 字段
    end
    end
```

---

## 11. 多实例竞争时序图（`FencedPostgresSaver` + `ContextVar`）

```mermaid
sequenceDiagram
    participant A as 旧实例 A
    participant DB as 世代 / Session / Lease / Checkpoint
    participant B as 新实例 B
    A->>DB: 获取 thread X, G, token 1
    Note over A: A 停顿
    B->>DB: 安全删除事务清理 Lease 与 Checkpoint，置 DELETED
    B->>DB: 重建 X，世代 G+1，获取 token 1
    A->>DB: 苏醒携带 X,G,1 写 Checkpoint
    DB-->>A: generation 不匹配，事务回滚
    A->>DB: 携带 X,G,1 写 Outcome
    DB-->>A: generation 不匹配，事务回滚
    B->>DB: 携带 X,G+1,1，同事务核验后写入
```

---

## 12. 分阶段实施任务与测试验收标准

**状态分离**：`STATIC_DESIGN_VERIFIED` 尚待独立复审；`SOURCE_CONTRACT_VERIFIED` 仅适用于已核读源码，不能代表实施；`IMPLEMENTATION_NOT_VERIFIED`。实施期必测真实 PostgreSQL 双实例删除 Lease、同 ID 重建及旧写者苏醒；Saver 全部危险接口拦截；Adoption 安全 ABORT 与 TX #2 并发；全路径死锁检测；39 类故障注入；012 对 004、008–010 的回填及复合外键、archive_refs 触发器、SSE 七跳与 events.py 白名单。

R17-P2-01 实施验收须覆盖持久化模式与绑定、复合外键和延迟触发器、身份不可变、跨 Task/Thread 拒绝、重复操作唯一性、十五类故障注入、两个 Runtime 竞争同一 Run、全部相关路径的锁序及真实 PG 死锁检测。任务执行顺序与完成记录须验证并发分配与终态不可逆；只读模式须对伪造调用测试所有副作用入口。上述属于计划验收，不代表已经执行。

1. **Task 3.1（`history-frontier-v2` 与渲染封装）**：实现规范化序列化、二维 `interactions` 分组、9 组正向向量 + 8 组拒绝向量单测及渲染边界低信任摘要 JSON 封装。
2. **Task 3.2（迁移 `012` 与单事务 Repository）**：新增 8 表（`thread_lifecycle_generations`、`session_leases`、`context_commit_intent`、`context_history_anchor`、`context_run_override`、`agent_run_outcomes`、`approval_conflict_blocks`、`reconcile_run_bindings`）与全部唯一/局部唯一索引，落实复合外键、不可变和双向延迟约束触发器；实现单事务 TX #1 / TX #2、准入和冲突阻断 CAS 及旧数据引导迁移。实施期在真实 PG 验证约束与并发。
3. **Task 3.3（`FencedPostgresSaver` + `ContextVar`）**：受控子类化 `AsyncPostgresSaver`，完整保留 `aput` blob/`UPSERT` 与 `aput_writes` `UPSERT`/`INSERT` 分支语义；真实 PG 双实例停顿故障注入验证旧 Token 写入被阻断。
4. **Task 3.4（`confirm_adoption` 屏障、Pending Writes 恢复、先 TX #2 后 SSE、Root/Child Override 与旧数据迁移）**：真实 PG 故障注入覆盖 `aput_writes` 前后、`aput` 前后、adoption 后崩溃、TX #2 失败不发成功 SSE、7 态 Override 恢复与 3 类旧 Checkpoint 迁移。
5. **Task 3.5（`ModelGateway` 观测接入与全量回归）**：输出 V7-02 四重指纹 + V7-03 独立 `history_frontier_hash` 观测；V6 / V7-02 全量回归 0 失败。

编码验收还须在真实 PG 双实例对有、无 Adoption 注入 §5.3 十类场景，验证四分类、原状态和 adoption 字段不变量、冲突事务回滚与 CAS 行数、所有入口竞争、换 ID 绕过、未知证据、人工重复与终止墓碑、已成功退款按原 operation_id 复用、重启恢复和锁序死锁；验证无旧审批跨 Task 绑定。

另须逐项注入 §5.3 退款十二类场景，核对第一层短路、只读 reconcile、原 Task 与新旧 Run、Commit 槽位、真实本地事务原子性、未知不重发以及锁序、fencing、CAS 和崩溃重入；外部支付边界以可控替身验证，不声称已接入外部支付。

---

## 13. V7-03 与 V7-05 职责边界

V7-03 依赖并保持 V5 Hybrid RAG、局部 BGE 评分与 Embedding Cache；保持 V6 的 `retrieval_observation` 唯一权威、轻量 ToolMessage 和 KnowledgeContextBuilder；保持 V7-02 的 NodePromptProfile、TrustedContext、四重指纹及 history_scope。上述兼容仍须结合基线源码独立复审和实施回归，不能将规划称为实测通过。SSE 的现状及规划改动见 §4.4。

V7-05 原始规划仍包括 65%/30% 滞回压缩、真实 PG Epoch 恢复验证及 V6/V7 端到端量化；V7-03 提前定义恢复正确性协议不取消这些验证。依据 V7-01 §11 与 docs/STATE.md。

| 能力 | V7-03（本规范：正确性与恢复闭环） | V7-05（调度与量化验收） |
| --- | --- | --- |
| Append-only 规则、`history-frontier-v2` 与 `summary:{id}` 渲染封装 | **实现** | 使用 |
| `session_leases` + `FencedPostgresSaver` 多实例单写者 | **实现** | 使用 |
| `confirm_adoption` 屏障 + Pending Writes 恢复 + 单事务原子 Anchor | **实现** | 使用 |
| Task-scoped Override 7 态恢复与旧 Checkpoint 单事务迁移 | **实现** | 使用 |
| 双阈值滞回主动压缩（65% 触发 / 30% 目标）与后台调度 | 不实现 | **实现与验证** |
| 压缩性能与供应商 KV Cache 命中率端到端量化验收（配合 V7-04） | 不做最终验收 | **量化验收** |

---

## 14. 第二十轮收敛记录

第二十轮补充 R19-P2-01 七表八步迁移 SQL 与 `archive_refs` 触发器、R19-P2-02 `events.py` 白名单与七跳 SSE 契约、R19-P3-01 三元组、Saver 公开方法封堵及 39 类故障推演；静态设计待独立复审，真实 PG 迁移与并发验证属 `IMPLEMENTATION_NOT_VERIFIED`。

### 第十九轮收敛记录（历史）

R18-P2-01 根因是 Lease 删除后 token 可复用；选择永久 generation 权威和三元组，受控原子清理 Saver 历史并按世代隔离审计记录。Saver 写路径同事务 fencing，封堵同步及删除旁路；Adoption TX #1 仅写 active，TX #2 写成对槽位，安全 ABORT 永久留存。SSE 入队不等于送达，V7-05 保留真实 PG 恢复及端到端量化验证。以上设计待独立复审，实施验证尚未执行。

### 第十八轮收敛记录（历史）

第十八轮针对 R17-P2-01 补充设计。源码核查 A：`resume_approval` 沿用 Task、新建 Run，模式和恢复信息目前在进程内；B：退款 Guard 比对 Task、thread、审批、operation、调用及摘要，重启须从持久化绑定和业务记录重建；C：现有审批及工具校验不等于已实现可证明的重启后只读边界，Runtime、Guard、Policy/Executor 和 Domain 需按 §5.3 实现限制。扩展 Outcome 会使普通 Run 承担成组可空字段和唯一性约束；独立绑定表集中表达对账身份，代价是复合外键、跨表触发器和锁序。设计待独立复审、人工确认及实施阶段真实 PG 迁移验证。

### 第十七轮收敛记录（历史）

R16-P2-01：同 Run 恢复会改写已终结历史且与现有 resume/reconcile 创建新 Run 契约冲突；选保留旧 Run、受控新 reconcile Run 沿用原 Task 与 operation。成功事实优先于 Interrupt，Completion TX #2 才提交历史和完成 Task。上述为计划，独立复审及人工确认仍待完成。

### 第十六轮收敛记录（历史）

R15-P2-01：方案 A 使用可空的 adoption ID/revision 和配对 CHECK，直接复用阻断表及会话唯一索引；方案 B 拆出可选关联实体，需要额外表、连接和一致性约束。选择 A：不增加表即可表达两条路径，事务仍须验证 outcome、身份及适用的 Anchor。统一分类和十类故障见 §5.3；本修订待独立复审，不声称门禁已通过。

### 第十五轮收敛记录（历史）

P2-01 方案比较：扩展 sessions 列可按会话拦截，但把审批对账审计和历史塞入会话身份表；Task 级记录无法单独防止换 Task 绕过；选择独立会话级阻断表，局部唯一约束活动阻断、永久保留终止墓碑，Outcome 与 Intent 各守原职责。八类场景的事务和恢复结论见 §5.3：明确冲突原子落库、未知不放行、处理中持续阻断、核验成功才解除、安全终止有退出条件、重复幂等、重启重读 PG、双实例 fencing。修订待独立复审，不宣称冻结门禁已通过。

### 第十四轮收敛记录（历史）

R13-01 比较：A 保持失败不可逆，但新 Run 必须重新绑定原 Task、Intent、活跃指针与 Anchor，扩大恢复协议；B 使用 PAUSED 可避免新投影回退，但现有 `_fail_uncertain` 及已入队 `done(FAILED)` 仍需兼容，而且 PAUSED 已用于其他挂起契约；C 保留原身份与既有失败流，在 error 中显式标记可对账并以 PG 轮询为权威，改动最小，故选 C。其代价是客户端必须理解带标识的 FAILED 可逆，已在 §2.5、§4.4、§5.3 明确。R13-02 将 §9 的完成事务补齐 REJECTED；§3、§4.3、§5.3 和 §10 保持两类终态一致。以上为设计修订，待独立复审和人工确认，不宣称门禁已通过。

### 第十三轮收敛记录（历史）

R12-01 选方案 B：保留三态和活跃唯一索引，增加冻结标记及 `FAILED / PENDING`；方案 A 需扩大状态枚举、活跃索引及终结转换，约束面更大。此修订拟关闭 R12-01，待第十三轮独立复审，不宣称冻结通过。

### 第十二轮收敛记录（历史）

| 问题 | 修订 | 状态 |
| --- | --- | --- |
| R11-01 | §3、§5.3、§10 统一四分类及 UNKNOWN 处理。 | 已修订，待独立复审 |
| R11-02 | 六项证明仅在窗口 A，补齐窗口校验映射及图中分支。 | 已修订，待独立复审 |
| R11-03 | 更新头部与历史废弃条款。 | 已修订，待独立复审 |

设计冻结仍待第十四轮独立复审及人工确认。

### Round 10 closure review

| Issue | Design resolution | Verification basis |
|---|---|---|
| R9-01 | Ordered Enum-first dispatch and distinct bytes | Local TaskStatus and serializer type round trip; digest implementation remains untested |
| R9-02 | NFC collision rejection for keys and channels | Section 5.2.2; vectors required during implementation |
| R9-03 | Full declared message fields and exact type validation | Local model_fields inspection and jsonplus model_dump; digest round trip remains untested |
| R9-04 | Bind and converge old outcome in 5a-1/5a-2 | Runtime approval pause source; crash tests remain required |
| R9-05 | Persist UNKNOWN before publication and return enqueue result | Current publish returns None; planned API change and fault tests required |

These are proposed design resolutions, pending independent review; coding gate is not asserted passed.

### 历史修订记录（仅供追溯，以本轮规范为准）

#### 既往问题修订记录

| 既往编号 | 严重级 | 当时的方案（现以 §5.3 四分类为准） | 对应章节 |
| --- | --- | --- | --- |
| **R8-01** | P2 | 冻结 `pending-output-v1` 版本化确定性规范编码（显式类型白名单、NFC、`Enum`、UTC 微秒 `datetime`、`RemoveMessage`、白名单 Pydantic Model、`JsonPlusSerializer` `msgpack` 实测往返一致、12 组标准测试向量），证明 4 增加零重复通道校验与确定性图边精确值校验（`("branch:to:confirm_adoption", None)`，核对 `langgraph/graph/state.py:1557`） | 第 2.2、4.2、5.2 节 |
| **R8-02** | P2 | 严格区分 `EPOCH_ADOPTION` 与 `TASK_COMPLETION` 以及 `run_id`/`task_id`/`thread_id` 边界，将恢复矩阵第 5 态拆分为 **5a（Adoption TX #2 后崩溃按现行四分类处理，不重复 Adoption）** 与 **5b（Completion TX #2 后终态稳态）** | 第 3、5.3 节 |
| **R8-03** | P2 | 在 `agent_run_outcomes` 拆分独立槽位 `adoption_commit_id`/`adoption_anchor_revision` 与 `completion_commit_id`/`completion_anchor_revision`，严格分离 `execution_status` 与 `context_commit_status`（`NONE/PENDING/COMMITTED/FAILED`），补齐 `FAILED / COMMITTED` 转换与 `RunView` 映射，绝不因后续 Specialist 失败覆盖已提交的 Adoption 事实 | 第 2.5、3、4.2、4.3 节 |
| **R8-04** | P2 | 依据 `app/streaming/subscription.py:18-26`（`EventSubscription.publish` 仅 `put_nowait` 无客户端 ACK）将 SSE 字段更名为 `sse_publish_status`（`NOT_ATTEMPTED / PUBLISH_ATTEMPTED / PUBLISH_ENQUEUED / PUBLISH_ENQUEUED_FAILED_BEFORE_RECONCILE / UNKNOWN`），明确覆盖 6 类发布/断连/崩溃场景，绝不宣称客户端已接收或 Exactly-Once | 第 2.5、4.4 节 |

---

Round 9 superseded: partial message projection, unspecified Enum order and NFC collisions, incomplete HITL old-run convergence, and allowing NOT_ATTEMPTED after publication. Round 10 rules above replace them.

第二十一轮定向修订：R20-P2-01 统一终态 SSE 序列四态聚合与屏障；R20-P3-01 明确两次外部调用、Lease 和崩溃分类；R20-P3-02 按当前安装源码修正 Saver 符号与行号。均为设计修订，实施期验证及独立复审待完成。

第二十二轮定向修订：针对 R21-P2-01，Adoption 后续跑崩溃重新读取权威事实，复用 §5.3 完整恢复矩阵分类；保持已提交 Adoption、退款幂等、Lease / Fencing 及原 Run / Task 身份约束。独立复审和实施验证待完成。

## 15. 附录：历史修订记录（第一至二十一轮已废弃条款归档）

第二十一轮“续跑途中崩溃无条件归状态 5a”措辞废弃，以 §5.1、§5.3 和 §10 的权威事实分类为准。

第二十轮以前旧 SSE 五态 `NOT_ATTEMPTED / PUBLISH_ATTEMPTED / PUBLISH_ENQUEUED / PUBLISH_ENQUEUED_FAILED_BEFORE_RECONCILE / UNKNOWN`、`同一恢复调用内` 续跑措辞及 `_cursor` 错误定位 `aio.py:345-380` 均废弃，以 §3、§4.4、§5 和 §6.1 为准。

第十九轮遗漏 004、008–010 跨世代复合键和 events.py 白名单，总图及 §10 的二元组表述以及将 Archive 发布误写为 os.replace 的条款废弃。

第十八轮仅以 `(thread_id, fencing_token)` 校验、删除会话未定义持久世代和历史清理，以及 Adoption TX #1 预写未提交 `adoption_commit_id`，均已废弃。

第十七轮被替代之处：仅以进程内上下文表达 Reconcile Run 身份，未定义权威持久化绑定与 Task 单调执行序；其余历史关闭的约束继续保留。

第十六轮允许成功退款进入 ABSENT_CONFIRMED 普通失败分支及未定义成功对账 Run 边界的解释废弃；以 §5.3 两层顺序及专用对账为准。

第十五轮将状态 5a 限于已提交 Adoption、无 Adoption 孤立 RUNNING 直接失败以及阻断表 adoption 字段强制非空的条款均废弃；保留历史报告与其余仍有效的不变量。

第十四轮及第三方复审所述旧规则中，`PRESENT_CONFLICT` 只收敛 Outcome 而无持久阻断、以及 FAILED/COMMITTED 无条件允许新 Run 重试的解释均废弃；第三方报告是当时审查事实，不作为本轮实施规范。以 §2.6、§4.3.1、§5.3 为准，历史证据保留。

> 本附录仅作演进追溯，**严禁用于 V7-03 实施**。

- **第一轮（Codex `FAIL`）已废弃**：`epoch_summary:` 持久化 ID、`history-frontier-v1`、无独立表自算 Frontier、跨存储原子提交声明、跨 Epoch 恢复推迟至 V7-05。
- **第二轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round2.md](v7-03-codex-design-review-result-round2.md)）已废弃**：无 Commit Intent 一律拒绝、仅进程锁 + 事后 CAS、`UNIQUE(user_id, conversation_id, run_id)` 绑定 Override、公共历史承诺工具消息压缩。
- **第三轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round3.md](v7-03-codex-design-review-result-round3.md)）已废弃**：模型调用前 `PREPARE` 目标哈希、Anchor 与 Intent 分步多事务、依赖 `next_config` 传 Token、仅入口验副作用 Token、第三类旧数据“只读回放”、“五重指纹”措辞。
- **第四轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round4.md](v7-03-codex-design-review-result-round4.md)）已废弃**：仅按完整 Checkpoint 判 `ABORTED`（遗漏 `pending_writes`）、抽象的“进入 `route_node` 前”adoption 屏障、`_finalize` 早于 `_confirm_context`、`aput_writes` 仅写 `INSERT_CHECKPOINT_WRITES_SQL`、旧迁移建 Anchor 与建 Override 分步及 6 态表缺口、`V3_diff_role` 首条为 AI、`response_node` 误述写 HumanMessage。
- **第五轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round5.md](v7-03-codex-design-review-result-round5.md)）已废弃**：状态 3 恢复调用无停顿条件的普通 `ainvoke(None)`、仅靠 `source_node` 字符串而不经 `prepare_next_tasks` `task_id` 映射校验 `pending_writes` 归属、第 4.4 节笼统写“严禁调用 `_finalize(record)`”。
- **第六轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round6.md](v7-03-codex-design-review-result-round6.md)）已废弃**：受控恢复未明确排除 `saved.config` 中的显式 `checkpoint_id`、仅校验目标 `tid` 而允许忽略同 Superstep 其他任务、承诺重启后回查 Run 终态却未提供持久化 `agent_run_outcomes` 查询契约。
- **第七轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round7.md](v7-03-codex-design-review-result-round7.md)）已废弃**：仅凭 `target_frontier_hash` 相等推定 Pending Writes 完整、无条件将 `NULL_TASK_ID` 排除为“非 Frontier 内部写入”、`agent_run_outcomes` 缺 `RunView` 必选字段与 `PAUSED` 映射、TX #2 更新 outcome 未强制 `rowcount == 1`、`get_run` 先查内存 `_records` 导致旧 `FAILED` 遮蔽数据库权威结果。
- **第八轮（Codex `FAIL`，见 [v7-03-codex-design-review-result-round8.md](v7-03-codex-design-review-result-round8.md)）已废弃**：未定义版本化规范编码协议的 `sha256(canonical_json(node_output))`、仅比较通道集合未拒重复通道及未校验图边值、恢复矩阵第 5 态将 `EPOCH_ADOPTION` 与 `TASK_COMPLETION` 混为一谈、`agent_run_outcomes` 单 `commit_id` 且失败路径一律写 `FAILED / NONE` 覆盖已提交 adoption 事实、`sse_delivery_status` 的 `DELIVERED_*` 命名超出现有 SSE 可观测能力。

- **第九轮已废弃**：部分消息投影、未明确 Enum 顺序及 NFC 冲突、HITL 旧 Run 收敛不完整、发布后仍允许 NOT_ATTEMPTED。
- **第十轮（复审 FAIL）已废弃**：Adoption 已提交后时序图未完整表达旧 Run 分支收敛与恢复前置条件。
- **第十一轮（复审 FAIL）已废弃**：缺失与待校验 Interrupt 条件重叠；恢复分支前无条件执行六项证明；头部沿用旧轮次。
- **第十二轮（复审 FAIL）已废弃**：证明失败时 PREPARED 活跃 Intent 与 `FAILED / FAILED` 并存，且引用未定义的 Intent `REJECTED` 状态。
- **第十三轮（复审 FAIL）已废弃**：冻结失败投影及解除后恢复缺少客户端可对账标识和 SSE / 轮询契约；§9 完成事务只列 COMPLETED。三态 Intent 和冻结不变量继续有效。
