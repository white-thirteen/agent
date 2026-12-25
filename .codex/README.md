# 项目级原生子 Agent

按任务复杂度和风险决定是否使用原生子 Agent 及独立 QA。开发行为见 [AGENTS.md](../AGENTS.md)。

| 配置 | 职责 |
| --- | --- |
| [config.toml](config.toml) | 启用子 Agent，配置并行上限 2，默认 `gpt-6.1-terra` / `high`。 |
| [implementer.toml](agents/implementer.toml) | 实现指定任务、自测及定向修复。 |
| [qa.toml](agents/qa.toml) | 独立验证指定任务，核对实际证据、边界与恢复。默认按只读职责工作，底层权限继承父会话。 |

两个角色均显式配置 `gpt-6.1-terra` / `high`。派发前确认当前宿主已加载对应角色。原生接口支持时，显式指定角色、模型、推理强度及 `fork_turns="none"`，提供当前任务、必要文件、范围和验收条件，并核对实际运行元数据。旧会话需要独立核验，无法确认目标模型或强度时先停止派发并报告。

已归档的原生验证见 [Terra/high 运行证据](terra-high-validation-evidence.json) 和 [早期角色加载证据](validation-evidence.json)。旧版兼容性、会话与执行记录见 Git 基线 `c088f51:.codex/README.md`。
