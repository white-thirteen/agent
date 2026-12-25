# V7-03 Task 3.5 实施与验收报告：可观测性接入与端到端工程验收

- **任务编号**：V7-03 Task 3.5（可观测性接入、Schema 012 `ContextRepository` 兼容修复与端到端工程验收）
- **唯一权威冻结设计**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`
  - 冻结 SHA-256：`8377bb166b20833d4e465ee938bb1fc92fc3176bab2e836d6ebdc658fb4cfd62`（复核逐字节一致）
- **工作分支 / Git 基线**：`v2`（`HEAD = c088f51ceb1132f3d2c7110da966a6d384e0f893`，未执行 `git commit` / `git push`）
- **协作模式**：Antigravity 调度、真实 PostgreSQL 17.12 实测与真实模型实验 + Codex CLI（`gpt-6.1-terra / high / workspace-write`）编码 + 全新独立只读 Codex Session（`gpt-6.1-terra / high / read-only`）复审
- **最终状态**：**`PASS / FROZEN`（P1 = 0，P2 = 0，P3 = 0）**

---

## 1. 实际修改与新增文件清单（12 份）

### 1.1 修改文件（10 份）

| 文件路径 | 行数 | SHA-256（前 16 位） | 修改职责 |
| --- | ---: | --- | --- |
| `app/runtime/model_gateway.py` | 763 | `79ddd9d1ebe4618a` | `ModelCallContext` 新增可选观测字段（`context_epoch`、`context_ref`、`adoption_status`、`active_override_id`、`current_override_id`）；保留全部 V7-02 四重指纹；按 §8.4 在 `context_epoch != None` 且存在 `summary:{id}` 时以低信任 `untrusted_epoch_summary` 渲染并后置计算 `input_hash`（兼容 Epoch 0 触发的在线压缩）；输出独立 `history_frontier_hash`、`history_frontier_version` 与纯结构计数 `context_boundary`；在 `on_context_view` 处经 `_SAFE_METADATA_KEYS` 严格白名单挂载 LangSmith `RunTree.metadata`（零 `prompt_cache_key` / `cache_control` / 正文泄露）。 |
| `app/runtime/run_scope.py` | 195 | `4ad217bbb43cd5db` | 新增 `context_views` 序列采集与 `adoption_committed` 标记；`record_context_usage` 同步更新最新 `context_views[-1]` 的 `provider_usage`；保持 `scope.context_view` 100% 向后兼容。 |
| `app/runtime/context.py` | 127 | `9221548e1183537f` | `RunExecutionContext` 增加可选 `context_ref`、`context_epoch`；提供 `sanitize_context_ref` 与 `resolve_context_observation`（`context_adoption` 优先于预采纳 `state["context_ref"]`，无 V7 时 `context_epoch=None` 零改变 V11 输入）。 |
| `app/graph/nodes/confirm_adoption.py` | 14 | `f2b2b59f7d47be94` | `confirm_adoption` 屏障 TX #2 成功后置 `runtime.context.scope.adoption_committed = True`，使后续 Specialist 观测到 `adoption_status == "adopted"`。 |
| `app/runtime/agent_runtime.py` | 2760 | `38995ac490063138` | `submit` 与 `resume_approval` 构造 `RunExecutionContext` 时传递 `context_ref` 与 V7 专属 `context_epoch`（V11 保持 `None`）。 |
| `app/graph/nodes/supervisor.py` | 273 | `a7ac8ae98caeee03` | `ModelCallContext` 解包 `**resolve_context_observation(runtime.context, state_context_ref=state.get("context_ref"))`。 |
| `app/graph/specialists/knowledge/builder.py` | 658 | `9f43e580e9f84864` | 3 节点共用 `model_call` 解包 `**resolve_context_observation(...)`。 |
| `app/graph/specialists/order/builder.py` | 526 | `abcb6de9182212a7` | 订单规划节点 `ModelCallContext` 解包 `**resolve_context_observation(...)`。 |
| `app/graph/specialists/refund/builder.py` | 940 | `b3fc8c4d9e67d149` | 退款工具节点与收尾总结节点两处 `ModelCallContext` 解包 `**resolve_context_observation(...)`。 |
| `app/context/repository.py` | 983 | `40135d5c6aaf476f` | **端到端实测捕获并修复的 Schema 012 真实集成缺口**：适配 `context_archive`、`context_summary`、`context_revision`、`context_maintenance`、`context_maintenance_attempt` 的非空 `thread_generation` 与复合世代键；保留 100% Schema v11 兼容；在活跃 `fencing_context` 下查无 `ACTIVE` 生命周期记录或世代/线程失配时，读写统一抛 `GenerationMismatchError` 并在同一事务内持 `FOR SHARE OF s,g`。 |

### 1.2 新增测试文件（2 份）

| 文件路径 | 行数 | SHA-256（前 16 位） | 测试覆盖 |
| --- | ---: | --- | --- |
| `tests/test_v7_03_task35_observability_unit.py` | 255 | `d526d47bb9264cf9` | 6 项观测单测：§8.2 向量精确匹配与追加演进、`history_scope="none"` 与非 frontier 旧历史降级、Epoch 0 在线压缩 `override_active`、采纳屏障状态切换、LangSmith 白名单与 `RunScope.context_views`、真实本地 `langsmith.trace` 验证。 |
| `tests/test_v7_03_task35_e2e_postgres.py` | 859 | `32bbf044c01d912b` | 5 项真实 PostgreSQL 17.12（`v703-disposable-pg17`）端到端测试：Schema 012 门禁拒放行、`ContextRepository` 跨世代与 `DELETED`/`G=1` 失效 fencing 读写拒绝、三 Specialist + HTTP 路由全链路（含 Epoch 0→1 采纳屏障与 HITL 审批/退款）、多轮 Append-only + 双 Runtime 跨 Task Epoch 继承、在线压缩 Override 观测与失败 `DISCARDED` 隔离。 |

> **受保护基线零变更**：5 份冻结文件 SHA-256 逐字节未变；`app/infrastructure/postgres.py` 保持 `EXPECTED_SCHEMA_VERSION = 11`；`app/main.py`、`app/context/profiles.py`、`.env`、`agent_demo`、`agent_demo_test` 均未修改。

---

## 2. 新增观测指标与真实 Trace 示例

### 2.1 观测字段契约

| 字段 | 归属 | 含义与边界 |
| --- | --- | --- |
| `history_frontier_hash` | V7-03 独立观测 | `history-frontier-v2` 规范化历史前沿 SHA-256；`history_scope="none"`、`prevalidated_summary=True` 或非 frontier 旧历史时为 `None`。**绝不等同于供应商 KV Cache 命中证明，也不混入未来 V7-04 `prompt_cache_key`。** |
| `history_frontier_version` | V7-03 独立观测 | `"history-frontier-v2"` 或 `None`。 |
| `context_epoch` | V7-03 独立观测 | 当前模型调用观测到的 Epoch（`0` / `>=1`；V11 路径为 `None`）。 |
| `context_ref` | V7-03 独立观测 | 脱敏仅保留 `{"revision": int, "summary_id": str}` 或 `None`。 |
| `adoption_status` | V7-03 独立观测 | `"none"` / `"planned"` / `"adopted"` / `"override_active"`。 |
| `active_override_id` | V7-03 独立观测 | 活跃 Task 级在线压缩 Override ID 或 `None`。 |
| `has_epoch_summary` / `epoch_summary_id` | V7-03 独立观测 | 实际送入模型的历史是否含低信任 Epoch 摘要及其 ID。 |
| `history_interaction_count` / `history_message_count` | V7-03 独立观测 | 实际送入模型的常规完整交互组数与消息数。 |
| `context_boundary` | V7-03 独立观测 | 纯结构计数：`static_system_messages`、`has_trusted_context`、`has_epoch_summary`、`history_interaction_count`、`history_messages`、`dynamic_tail_messages`、`total_messages`（零正文）。 |
| `static_prefix_hash` / `static_binding_hash` / `user_context_hash` / `input_hash` | V7-02 四重指纹 | 原样保留；`input_hash` 在 §8.4 低信任摘要渲染后计算。 |

### 2.2 真实模型 + LangSmith `RunTree.metadata` 样本（`deepseek-flash`）

来自实验 `v703-t35-exp-ce2df5ce`（`epoch1_turn4_supervisor`，LangSmith `trace_id = 01a2a6e2-544d-760a-a120-2e80a485b7e4`）：

```json
{
  "node_id": "supervisor.route",
  "history_scope": "session_public_append_only",
  "context_epoch": 1,
  "context_ref": {"revision": 1, "summary_id": "sum-exp-001"},
  "adoption_status": "adopted",
  "has_epoch_summary": true,
  "history_interaction_count": 0,
  "static_prefix_hash": "ad42370e0c60075d430a18fe1ea25480c1e5285674c820b26967a20094c694d6",
  "static_binding_hash": "a5acb295bb0ef4a4c7337be220e359742382229652a4c493e926a251ce2bd2ce",
  "user_context_hash": "ca5e0be7f2758475796cbc68a45dfd086348734fe7246b41ce008c6bf5e2b3ab",
  "input_hash": "df333636c80958e456f48a1cfd6bf63cd62a390b51c91be8ab6fc267c71d9c21",
  "history_frontier_hash": "0415899fac6c7debb30545f3c2ccdaa0a36583a3e84eef1aea3e565c456e5ca7",
  "context_boundary": {
    "static_system_messages": 1,
    "has_trusted_context": true,
    "has_epoch_summary": true,
    "history_interaction_count": 0,
    "history_messages": 0,
    "dynamic_tail_messages": 1,
    "total_messages": 4
  }
}
```

- **敏感信息零泄露核验**：`prompt_cache_key`、`cache_control`、系统提示词正文、用户提问、未选/已选 Evidence、摘要正文及哨兵字符串均未进入 `context_view` 或 `RunTree.metadata`。
- **LangSmith 远端上报状态说明**：使用 `.env` 中真实 `LANGSMITH_API_KEY`（tracing-only key）执行 `trace` + `client.flush()`（探针 `01a2a6f1-ae5a-7592-aac8-4ee783e42c44` 及全部 7 次实验调用）均**零 HTTP 错误**；因该 key 为 tracing-only 权限，调用 `client.read_run(...)` 按预期返回 `403 Forbidden (Permission runs:read is not allowed for tracing keys)`，远端回查需具备 `runs:read` 权限的 API Key。

---

## 3. 受控真实模型最小实验结果（`deepseek-flash`，7 次调用）

| 调用标签 | `node_id` | Epoch / 状态 | `hist` / `sum` | `static_prefix_hash` (前 10) | `history_frontier_hash` (前 10) | 实测 `in_tok` / 估算 `est_tok` | 输出结果 | LangSmith `trace_id` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `epoch0_turn1_supervisor` | `supervisor.route` | `0 / none` | `0 / False` | `ad42370e0c` | `b2f65600bf` (`V0_empty`) | `899 / 541` | `NewSupervisorOutput` | `01a2a6e2-45cb-779b-a96b-3583ea52473a` |
| `epoch0_turn2_supervisor` | `supervisor.route` | `0 / none` | `1 / False` | `ad42370e0c` | `f35631af61` | `918 / 554` | `NewSupervisorOutput` | `01a2a6e2-4d55-7072-9c7b-ab11d86d99bf` |
| `epoch0_turn3_supervisor` | `supervisor.route` | `0 / none` | `2 / False` | `ad42370e0c` | `075c454077` | `943 / 573` | `NewSupervisorOutput` | `01a2a6e2-5024-731d-a359-4ff28b1ea940` |
| `epoch1_turn4_supervisor` | `supervisor.route` | `1 / adopted` | `0 / True` | `ad42370e0c` | `0415899fac` | `943 / 574` | `NewSupervisorOutput` | `01a2a6e2-544d-760a-a120-2e80a485b7e4` |
| `epoch1_knowledge_select_tool` | `knowledge.select_tool` | `1 / adopted` | `0 / False` | `b18194a640` | `None` (`history_scope="none"`) | `479 / 235` | `tool_calls=1` | `01a2a6e2-575b-7719-a1a4-7568b32bc372` |
| `epoch1_knowledge_assess_evidence` | `knowledge.assess_evidence` | `1 / adopted` | `0 / True` | `50c86aa857` | `0415899fac` | `640 / 392` | `EvidenceAssessment` | `01a2a6e2-5a1b-74e2-8e8f-14bb4d1e3d5f` |
| `epoch1_knowledge_draft_answer` | `knowledge.draft_answer` | `1 / adopted` | `0 / True` | `00ed9e564e` | `0415899fac` | `691 / 509` | `AnswerDraft` | `01a2a6e2-5d4e-773e-992b-e81426ba7d8c` |

**实验核验结论**：
1. 同一 Epoch 0 内与 Epoch 0→1 切换后，`supervisor.route` 的 `static_prefix_hash`（`ad42370e0c...`）与 `static_binding_hash`（`a5acb295bb...`）保持 100% 不变；
2. 4 轮 `history_frontier_hash` 两两不同，Epoch 1 裁剪后 `history_interaction_count` 归 `0` 且 `has_epoch_summary=True`；
3. 4 个节点的 `static_prefix_hash` 两两隔离；`knowledge.select_tool`（`history_scope="none"`）输出 `history_frontier_hash=None`，`assess_evidence` 与 `draft_answer` 共享同一 Epoch 1 `history_frontier_hash`；
4. V6 RAG Evidence 裁剪生效：`draft_answer` 仅收到 `ev-selected-1`，未选中的 `SENSITIVE_EVIDENCE_UNSELECTED_9981` 未进入模型输入；
5. V7-02 四重指纹全部正确输出。本轮不宣称供应商 KV Cache 命中率，缓存适配与量化留待 V7-04。

---

## 4. 全量验证与回归结果

| 类别 | 测试套件 | 结果 | 耗时 / 清理 |
| --- | --- | --- | --- |
| **Task 3.5 真实 PG 17.12 E2E**（最终 P2 修复后） | `tests/test_v7_03_task35_e2e_postgres.py`（5 项） | **`5 passed, 0 failed, 0 skipped`** | `241.04s`，残留 `['postgres']`，VM 剩余 `2.2G` |
| **Task 3.4 真实 PG 17.12 回归** | `tests/test_v7_03_task34_runtime_postgres.py`（14 项） | **`14 passed, 0 failed, 0 skipped`** | `726.28s`，残留 `['postgres']`，VM 剩余 `2.2G` |
| **Task 3.2 + 3.3 真实 PG 17.12 回归** | `test_v7_03_task32_postgres.py` + `test_v7_03_task33_fenced_saver_postgres.py`（53 项） | **`53 passed, 0 failed, 0 skipped`** | `251.46s`，残留 `['postgres']`，VM 剩余 `2.2G` |
| **真实 PG 17.12 合计** | 全部 4 个 V7-03 PG 套件 | **`72 passed, 0 failed, 0 skipped`** | 零临时库残留 |
| **全仓 44 文件本地非 PG 回归** | 含 Task 3.1/3.3/3.4/3.5 单测 + V5/V6/V7-02/Runtime/HTTP/审批/退款/工具/上下文/知识/记忆/配置 | **`459 passed, 1 failed, 5 skipped`** | `101.40s` |
| **Task 3.5 P2 修复后上下文/观测单测** | `test_context_*`（5 份）+ `test_v7_03_task35_observability_unit.py` | **`25 passed, 0 failed, 0 skipped`** | 全部通过 |
| **Ruff 静态检查** | 全部 **39 份** V7-03 文件（及复检沙盒 `--no-cache` 核验） | **`All checks passed!`** | 0 错误，0 告警 |

**失败与跳过项透明说明**：
1. **`tests/test_memory_reader.py:324`（1 项失败，非 V7-03 回归）**：该旧用例仍断言 `'"answer_language":"en"' in model.messages[0][0].content`（期望偏好写入 `SystemMessage[0]`）；而 V7-02 提交 `c088f51` 已按信任边界设计将偏好迁移至 `TrustedContext` 动态 `HumanMessage[1]`（`SystemMessage[0]` 保持纯静态）。属既有历史测试断言漂移，本轮未越界修改。
2. **5 项本地跳过**：均为需直连 `agent_demo_test`（`test_approval_constraints.py`、`test_refund_preparation.py`、`test_refund_transactions.py`）或显式开启 `AGENT_RUN_LANGSMITH_SMOKE=1`（`test_langsmith_smoke.py`）的隔离用例，严守保护边界未触碰 `agent_demo_test`（相关事务与约束已由 `v703-disposable-pg17` 的 72 项真实 PG 17.12 用例覆盖）。

---

## 5. 独立只读 Codex 复审裁决

| 轮次 | Session ID | 模型 / 沙盒 | 裁决 | P1 / P2 / P3 | 说明 |
| --- | --- | --- | --- | --- | --- |
| **Implementer** | `01a2a6b4-6c27-75a2-bed9-faa271388782` | `gpt-6.1-terra / high / workspace-write` | 完成 | — | 观测接入、5 项 E2E、`ContextRepository` Schema 012 适配与 P2 修复 |
| **首审** | `01a2a6f1-1cdf-7923-8c5e-8c2435848f3a` | `gpt-6.1-terra / high / read-only` | `FAIL` | `0 / 1 / 0` | 观测与基线通过；检出 `app/context/repository.py:36` 在活跃 `fencing_context` 下查无 `ACTIVE` 生命周期记录时未抛 `GenerationMismatchError` 且读路径未加 `FOR SHARE OF s,g` |
| **最终复检** | `01a2a6fd-0142-7ca3-840b-64fda5135090` | `gpt-6.1-terra / high / read-only` | **`PASS`** | **`0 / 0 / 0`** | 确认 P2 彻底关闭，V11 与无 fencing 路径保持原样，全部读路径同事务持 `FOR SHARE OF s,g`，Ruff `--no-cache` 通过 |

> **证据边界声明**：两次只读复审沙盒均无法直连 PostgreSQL VM，亦无法在沙盒内自证 CLI 传入的模型元数据；模型参数由宿主机 CLI `--strict-config -m gpt-6.1-terra -c 'model_reasoning_effort="high"'` 强制指定，动态 PG 与真实模型证据均为宿主机实测结果。

---

## 6. Task 3.5 遗留说明与技术债务

- **Task 3.5 新增阻塞缺陷**：`P1 = 0, P2 = 0, P3 = 0`。
- **已知非阻断记录**：
  1. `tests/test_v7_03_task35_e2e_postgres.py` 的新失效 fencing 断言验证了 `DELETED` 与 `G=1->G=2` 下读写及维护读抛 `GenerationMismatchError`，未单独执行基于 `maintenance_id` 的失效 fencing 写入动态用例（写路径已由复审代码审查确认）。
  2. `tests/test_memory_reader.py:324` 为 V7-02 `c088f51` 既有断言漂移（非 V7-03 回归），建议后续单独清理。
  3. 工作区残留空/受限临时目录 `.pytest-t35-1798095051557`（Codex 沙盒 ACL 导致宿主普通权限暂不可删除），不含凭据或业务代码，可由管理员权限清理。

---

## 7. 结论

**V7-03 Task 3.5 最终裁决：`PASS / FROZEN`（`P1 = 0, P2 = 0, P3 = 0`）。**

V7-03 总体交付状态与部署就绪清单见 [v7-03-overall-acceptance-report.md](v7-03-overall-acceptance-report.md)。
