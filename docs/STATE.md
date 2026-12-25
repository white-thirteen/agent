# 当前交接状态

V7-01～V7-03 已完成并冻结，V7-04、V7-05 和 V7 整体工程验收均已获用户正式确认。V7 已完成正式部署、验证与归档，等待最终确认。[正式部署报告](v7/v7-deployment-result.md)

| 阶段 | 状态与有效基线 |
| --- | --- |
| V7-01 | **FROZEN**。V7 总体设计已定稿。供应商缓存适配参考第 6～7、11～13 节。[总体设计](v7/v7-01-prompt-profile-and-kv-cache-design.md) |
| V7-02 | **PASS / FROZEN**。已落地 `NodePromptProfile`、`TrustedContext`、`history_scope` 及 `static_prefix_hash`、`static_binding_hash`、`user_context_hash`、`input_hash`，已纳入 `c088f51`。[最终实施与验收](history/state-through-v7-02.md#v7-02-最终验收归档与开发冻结2026-12-12pass--frozen) |
| V7-03 | **PASS / FROZEN**。Task 3.1～3.5 在隔离环境交付追加历史、Epoch 采纳、Frontier、Fencing、恢复及观测，工程验收 P1/P2 均为 0。真实 PG 17.12 回归 72 通过、0 失败、0 跳过，受控真实模型 7/7 调用成功。非 PG 回归 459 通过、1 个既有失败、5 跳过。[冻结设计](v7/v7-03-append-only-history-and-epoch-design.md) · [总体验收](v7/v7-03-overall-acceptance-report.md) |
| V7-04 | **ACCEPTED**。24 次真实 DeepSeek 调用覆盖五类场景，12 组前后请求逐字节一致。ModelGateway 新增供应商实报缓存与耗时日志。延用原生缓存与请求组装。受影响回归 147 通过、1 跳过。[实施与实测报告](v7/v7-04-kv-cache-optimization-result.md) |
| V7-05 | **ACCEPTED**。正常 Task 安全边界检查 65%/30% 水位，复用持久候选、Epoch 采纳、归档和紧急压缩。真实对照三轮输入减少 24.90%，计入摘要后短程费用未下降。[实施与验证报告](v7/v7-05-context-compaction-result.md) |
| V7 整体 | **ACCEPTED / DEPLOYED**。功能、上下文完整性、缓存观测均通过。12 轮回答输入减少 9.35%，含摘要减少 0.32%，未观察到费用回收点。正式 Schema 012 已完成部署与冒烟。[整体验收](v7/v7-final-acceptance-report.md) · [部署报告](v7/v7-deployment-result.md) |

## 部署与 Git

- 正式 `agent_demo` 已迁移至 Schema 012，`agent_demo_test` 未纳入迁移。正式入口启用 Schema 012 门禁、FencedPostgresSaver、V7ContextRepository 和 Session Lease。服务在 `127.0.0.1:8000` 就绪。[Schema 门禁](../app/infrastructure/postgres.py) · [应用装配](../app/main.py)
- 正式冒烟完成同会话订单续问、两轮有来源的知识问答与 SSE，原订单保持一致，未产生退款或审批。正式库未有历史摘要，Epoch 采纳继续以已通过的隔离验证为依据。[正式部署报告](v7/v7-deployment-result.md#正式应用与验证)
- `v2` 归档交付提交为 `7d665e97f6537ea1f151ea1ae0527777f568aa1a`，目标 `origin/v2`。部署报告与状态独立提交作为回执。旧升级脚本、临时测试目录和本机凭据未纳入归档。已有 012 写入须保留，011 备份仅作恢复与对账依据。

## 非阻断技术债务

- V7-03 的两项 P3 涉及最小权限下 `reconcile_run_bindings` 查重实现与设计文字的差异，以及锁观测测试未绑定写者 PID。
- 整体联调已修复早期偏好回归断言漂移。Knowledge 工具选择节点的当前问题重复表示保留 P3。历史全仓 Ruff 债务（此前记录 515 项）与跨轮强指代 Query Rewrite 待独立处理。
- V7-02 已知的低优先级测试覆盖项与自定义模型缺少模型名时的指纹限制见该阶段验收记录。Tracing-only key 的云端回读权限限制及临时目录也有记录。[V7-03 验收台账](v7/v7-03-overall-acceptance-report.md#4-遗留非阻断技术债务台账) · [V7-02 及其他历史状态](history/state-through-v7-02.md)
