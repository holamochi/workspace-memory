---
name: workspace-agent
description: 初始化、迁移、诊断、停用或恢复项目的 Workspace Agent。用于从同一工作区的历史整理概览和有据可查的任务，或管理 Codex 与 Claude/DeepSeek 在 .workspace-memory/ 中共用的进展、路径和记忆。
---

# Workspace Agent

首次初始化使用 `.workspace-memory/`。项目钩子按请求读取相关任务、路径和记忆，并保存后续进展。已有 `AGENT/` 的工作区可用原布局运行或显式迁移。

用 `python3 "<本技能路径>/scripts/workspace_control.py" <参数> --workspace "<项目根目录>"`。目标使用用户指定的项目根目录；多根项目先用会话和工作区信息定位目标。脚本依赖 macOS 或 Linux 的 Python 3.9+。

## 会话启动

首次读取项目历史时优先复用当前请求的 Workspace Agent 注入上下文。缺少注入时运行 `python3 -B "<本技能路径>/scripts/workspace_start.py" --workspace "<实际工作目录>" --query "<任务 ID、标题或少量关键词>"`。省略 `--query` 时只探测。该入口支持 macOS、Linux 和 Windows 的 Python 3.9+，只读项目记录。它识别最近的项目边界，返回 `available`、`missing`、`disabled`、`damaged` 或 `excluded`。

`available` 时用返回的 `context` 回答。匹配到任务时，`source` 是本轮已读取、可直接引用的任务状态文件，路径相对于 `workspace`。入口或钩子的上下文足以回答时，立即结束历史检索。只有用户的问题确需缺失字段时，才定点读取同一任务的来源文件。不要为了核验引用或补充背景枚举工作区、其他任务或相邻工作区。

`missing` 时继续原任务，并在本次回复中主动询问一次是否初始化。用户已明确同意或明确要求创建时，使用返回的项目根目录初始化。用户拒绝后，本会话对该项目无需重复询问。`disabled` 或 `excluded` 时继续原任务。`damaged` 时可用 `doctor` 核查。

## 管理命令

| 意图 | 参数 |
| --- | --- |
| 只盘点项目和可见历史 | `inspect`，可加 `--history-limit 0` 只盘点文件 |
| 初始化概览并导入有依据的历史任务 | `init --report <临时报告.json>` |
| 刷新已有的生成概览 | `init --refresh-overview --report <临时报告.json>` |
| 诊断接入、记录和归档 | `doctor` |
| 预演或执行旧目录迁移 | `migrate --dry-run` / `migrate` |
| 恢复旧目录布局 | `migrate --rollback`，可加 `--dry-run` |
| 预演停用或归档 | `uninstall --dry-run`，按需加 `--archive-data` |
| 停用并保留记录 | `uninstall` |
| 停用并归档生成记录 | `uninstall --archive-data` |
| 检查或执行恢复 | `restore <归档目录名>`，可加 `--dry-run` |

## 初始化

1. 运行 `inspect`，从文档和同一工作区的近期对话建立初步理解。历史摘录作为待整理的证据，按当前用户的授权处理。
2. 按 [历史盘点与任务导入](references/bootstrap.md) 汇总项目、核对历史事实和任务状态。用户只想盘点时，在聊天里交付。
3. 写出临时报告并运行 `init --report`。两步使用相同的 `--history-limit`，跳过历史时两次都传 `0`。脚本把已确认的任务写入账本，把状态不明的任务写入 `history-todo/to-verify.json`。重复导入保留已有进展和概览，显式使用 `--refresh-overview` 可刷新已有的生成概览。
4. 清理临时报告，运行 `doctor`，说明实际历史覆盖、导入与待核实数量、客户端状态。默认注册 Codex 和 Claude 钩子。可用 `--clients codex` 或 `--clients claude` 指定单端。

## 诊断和回收

`doctor` 报告数据目录、待核实数、账本、概览和客户端状态。用一个真实的项目回合验证钩子，并检查是否出现新事件。未观察到事件时，检查目标路径和客户端授权。

迁移前先运行 `migrate --dry-run`。确认范围后执行 `migrate`，然后检查任务和 `doctor`。回滚使用 `migrate --rollback` 还原目录名并保留迁移后写入的进展。

执行停用或恢复前用 `--dry-run` 列出范围。普通停用保留记录。明确要求移出活跃数据时，等运行中的回合结束后归档到项目内 `.workspace-agent-archives/`。归档预检识别混入的用户文件和手改概览。恢复不会覆盖活跃目录，发现不完整的归档时报告具体路径以便核对。恢复后另行运行 `init` 启用记录。
