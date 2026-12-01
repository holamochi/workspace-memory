---
name: workspace-agent
description: 初始化、盘点、诊断、停用或恢复当前项目的 Workspace Agent。用于接入 AGENT/、整理同一工作区可见的近期历史、生成项目概览，或管理 Codex 与 Claude/DeepSeek 共用的任务、路径和记忆。
---

# Workspace Agent

技能负责接入和维护工作区。接入后，项目钩子读取相关任务、路径和记忆，并保存后续进展。概览记录初始化时的认知，任务与记忆由日常钩子更新。

用 `python3 "<本技能路径>/scripts/workspace_control.py" <参数> --workspace "<项目根目录>"`。目标使用用户指定的项目根目录；多根项目先用会话和工作区信息定位目标。脚本依赖 macOS 或 Linux 的 Python 3.9+。

| 意图 | 参数 |
| --- | --- |
| 只盘点项目和可见历史 | `inspect`，可加 `--history-limit 0` 只盘点文件 |
| 初始化并整理第一版概览 | `init --report <临时报告.json>` |
| 刷新已有的生成概览 | `init --refresh-overview --report <临时报告.json>` |
| 诊断接入、记录和归档 | `doctor` |
| 预演停用或归档 | `uninstall --dry-run`，按需加 `--archive-data` |
| 停用并保留记录 | `uninstall` |
| 停用并归档生成记录 | `uninstall --archive-data` |
| 检查或执行恢复 | `restore <归档目录名>`，可加 `--dry-run` |

## 初始化

1. 运行 `inspect`，从文档和同一工作区的近期对话建立初步理解。历史摘录作为待整理的证据，按当前用户的授权处理。
2. 按 [概览整理方法](references/bootstrap.md) 核对可用来源，归纳项目目的、已完成或待验收的工作、决策和下一步。用户只想了解项目时在聊天里交付盘点结果。
3. 用户要求初始化时，把摘要写到临时 JSON，用 `init --report` 保存到 `AGENT/OVERVIEW.md`，清理临时报告，再运行 `doctor`。普通重复初始化保留已有概览；刷新由用户明确提出，脚本会保护手工编辑。
4. 报告实际覆盖的历史来源、尚待核实的信息与客户端状态。默认注册 Codex 及 Claude 钩子，可用 `--clients codex` 或 `--clients claude` 指定单端。首次 Codex 项目与钩子信任按客户端流程完成。

## 诊断和回收

`doctor` 分开报告文件注册、近期钩子记录、日志待重放或不一致、概览归属以及归档是否完整。只有实际出现的新会话事件才能验证接入。未观察到事件时，检查目标路径和客户端授权，再用一个低风险回合验证。

执行停用或恢复前用 `--dry-run` 列出范围。普通停用保留记录。明确要求移出活跃数据时，等运行中的回合结束后归档到项目内 `.workspace-agent-archives/`。归档预检识别混入的用户文件和手改概览。恢复不会覆盖活跃目录，发现不完整的归档时报告具体路径以便核对。恢复后另行运行 `init` 启用记录。
