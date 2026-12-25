# 开发文档索引

## 最小必读

1. [AGENTS.md](../AGENTS.md) 和 [STATE.md](STATE.md) 给出长期约束、当前部署与 Git 状态、任务授权边界。
2. 接手 V7 的上下文与缓存工作时读 [V7 总体设计](v7/v7-01-prompt-profile-and-kv-cache-design.md) 第 6～8、11～13 节、[V7-03 总体验收](v7/v7-03-overall-acceptance-report.md) 第 3～6 节及 [V7-04 缓存实测](v7/v7-04-kv-cache-optimization-result.md)。涉及历史、Epoch、Fencing 或恢复时，再读 [V7-03 冻结设计](v7/v7-03-append-only-history-and-epoch-design.md) 中相关条款。

其余材料按改动范围查阅。运行行为以当前源码、实际部署及相应验收证据为准。V7-03 冻结设计优先解释历史、Epoch 和恢复协议，总体设计提供 V7-04、V7-05 的阶段范围。V7-03 设计页首的候选描述保留原样，冻结由 [第 22 轮静态复审](v7/v7-03-codex-design-review-result-round22.md) 和 [总体验收](v7/v7-03-overall-acceptance-report.md) 确认。

## 实施与验收入口

| 版本 | 最终实施记录 | 验收证据 |
| --- | --- | --- |
| V1 | [01～06 阶段索引](v1/README.md) 含各阶段设计、最终交付和归档 | [V1 最终验收](v1/v1-06/final-acceptance.md) · [分阶段 QA](v1/qa-index.md) |
| V2 | [V2-01 六 Task 实施与证据](v2/v2-01/v2-01-stage-acceptance.md) · [V2-02 阶段交付](v2/v2-02/v2-02-stage-delivery-report.md) · [V2-03 阶段交付](v2/v2-03/v2-03-stage-delivery-report.md) | [V2-01 阶段验收](v2/v2-01/v2-01-stage-acceptance.md) · [V2-02 分 Task QA 与主复核](v2/v2-02/README.md) · [V2-03 最终 QA](v2/v2-03/qa/v2-03-final-qa-report.md) · [全项目联调](integration/2026-11-20/report.md) |
| V3 | 当前仓库与已检索的 Git 历史无独立 `docs/v3` 交付记录 | 未找到独立验收记录 |
| V4 / V5 / V6 | [交接状态归档](history/state-through-v7-02.md) 中的 Tracing、RAG 优化、Context & State Governance 各节 | 同节保留当时的实测和复审口径，V4 未见独立终验文件，V5 留有独立 QA，V6 记录独立复审 PASS 与回归 |
| V7-01 | [总体冻结设计](v7/v7-01-prompt-profile-and-kv-cache-design.md) | [设计定稿记录](history/state-through-v7-02.md) |
| V7-02 | [最终实施记录](history/state-through-v7-02.md#v7-02-最终验收归档与开发冻结2026-12-12pass--frozen) | 同节记录独立复审、真实模型及回归 |
| V7-03 | Task 3.1 见[总体验收](v7/v7-03-overall-acceptance-report.md)，Task [3.2](v7/v7-03-task32-implementation-result.md)、[3.3](v7/v7-03-task33-implementation-result.md)、[3.4](v7/v7-03-task34-implementation-result.md)、[3.5](v7/v7-03-task35-implementation-result.md) 各有实施报告 | [工程总体验收](v7/v7-03-overall-acceptance-report.md) · [隔离 PG 环境](v7/v7-03-task32-postgres-environment.md) |
| V7-04 | [KV Cache 实施与实测报告](v7/v7-04-kv-cache-optimization-result.md) | 已获用户验收 |
| V7-05 | [上下文压缩实现与验证](v7/v7-05-context-compaction-result.md) | 已获用户验收 |
| V7 整体 | [整体工程验收报告](v7/v7-final-acceptance-report.md) | 八层契约核验、三 Specialist 联调、12 轮真实用量、隔离部署与恢复 |
| V7 正式部署 | [部署与归档回执](v7/v7-deployment-result.md) | 正式 012 迁移、备份还原、V7 启动及业务冒烟 |

## 文档分类与追溯

| 状态 | 适用材料 |
| --- | --- |
| **ACTIVE** | 开发规范、当前状态、本索引及 [原生子 Agent 使用说明](../.codex/README.md) |
| **FROZEN** | V7 总体设计、V7-03 冻结设计与工程验收基线。V1/V2 已冻结的阶段设计及验收继续作为对应交付的基线。 |
| **HISTORICAL** | [历史总览](history/README.md)、[V2 阶段索引](v2/README.md)、逐任务实施、QA、修复、验收证据与 Git 回执。V7-03 各轮审查提示和报告保留在 [V7 目录](v7/)，名为 `result-final` 的报告是较早轮次的审查快照，最终冻结以第 22 轮和工程验收为准。 |
| **SUPERSEDED** | [早期 Graph 协议](graph-protocol.md)、旧电商路线图、Session Bridge 和 V7-03 较早轮次的已替代条款。用于追溯历史，当前契约按对应冻结设计和源码核对。 |
| **TEMPORARY** | 根目录 `.pytest_cache/`、`.pytest-p2-1798097599132/`、`.pytest-t35-1798095051557/`。后两项有 ACL 限制，待用户确认并检查内容后再清理。 |

历史材料可能包含采证机绝对路径或旧代码行号，冻结设计内的本机链接及历史证据原样保留。当前导航使用仓库相对路径。待清理范围限于表中的临时目录，历史测试、审查与验收材料继续保留。
