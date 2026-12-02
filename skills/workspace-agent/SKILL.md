---
name: workspace-agent
description: 初始化、迁移、诊断、停用或恢复项目的 Workspace Agent，也可按需用 board 打开本地任务看板。用于从同一工作区的历史整理概览和任务，或管理 Codex 与 Claude/DeepSeek 在 .workspace-memory/ 中共用的进展、路径和记忆。
---

# Workspace Agent

首次初始化使用 `.workspace-memory/`。项目钩子按请求读取相关任务、路径和记忆，并保存后续进展。已有 `AGENT/` 的工作区可用原布局运行或显式迁移。

用 `python3 "<本技能路径>/scripts/workspace_control.py" <参数> --workspace "<项目根目录>"`。目标使用用户指定的项目根目录；多根项目先用会话和工作区信息定位目标。脚本依赖 macOS 或 Linux 的 Python 3.9+。

## 本地任务看板

用户请求 `$workspace-agent board`、打开项目看板或只读查看看板时，按需启动看板。日常项目会话按「会话启动」读取记忆。

以用户指定的项目根目录为准。未指定时，用「会话启动」的只读探测定位当前项目；缺失记录时沿用该节的初始化确认规则。若同一项目和读写模式已有看板，核对服务的工作区路径和地址后复用。

```sh
python3 -B "<本技能路径>/scripts/workspace_dashboard.py" --workspace "<项目根目录>"
```

需要只读时加 `--read-only`。未指定端口且默认端口被其他服务占用时加 `--port 0`。在会话中把看板保留为用户可访问的运行进程，确认脚本输出的本机地址能访问后，返回该地址和停止方式。

## 会话启动

首次读取项目历史时优先复用当前请求的 Workspace Agent 注入上下文。缺少注入时运行 `python3 -B "<本技能路径>/scripts/workspace_start.py" --workspace "<实际工作目录>" --query "<任务 ID、标题或少量关键词>"`。省略 `--query` 时只探测。该入口支持 macOS、Linux 和 Windows 的 Python 3.9+，只读项目记录。它识别最近的项目边界，返回 `available`、`missing`、`disabled`、`damaged` 或 `excluded`。

`available` 时用返回的 `context` 回答。匹配到任务时，`source` 是本轮已读取的内部证据路径，相对于 `workspace`。上下文足以回答时立即结束历史检索。只有用户的问题确需缺失字段时，才定点读取同一任务的来源文件，避免枚举项目和相邻工作区。回答时使用用户认识的项目、版本和产物名称。

`missing` 时继续原任务，并在本次回复中主动询问一次是否初始化。用户已明确同意或明确要求创建时，使用返回的项目根目录初始化。用户拒绝后，本会话对该项目无需重复询问。`disabled` 或 `excluded` 时继续原任务。`damaged` 时可用 `doctor` 核查。

## 接续与记录进展

用当前请求中的用途、产物和核验信息判断接续哪项工作。只有选择会改变实际操作时，才把候选项翻成用户能判断的选项，例如「最新验收版」「复训主线」「上次评测版」，并说明可核对的差异，如对应产物、完成时间或已通过的验证。用内部任务编号定位用户选定的记录。

本轮有实质进展时，在最终回复前从项目根目录运行 `python3 .workspace-agent/workspace_agent.py record <回合ID>`，通过标准输入提交一个 JSON 对象。使用本轮钩子提供的回合 ID。已匹配的任务沿用注入的 `task_id`，记录 `status`、`summary`、`next`、`evidence` 和 `verification`。用户明确要求新建或独立事项归属清楚时，可用 `new_task` 提供标题、目标和验收条件。完成状态须有证据或验证结果，证据路径相对于项目根目录。记录和回执留在工具中，最终回复只交付用户需要的成果和核验情况。

一次性跑分、运行进度和验收细节写入对应任务。记忆保留会影响后续工作的可复用决策、方法或已验证的现行事实。写入前从项目根目录运行 `python3 .workspace-agent/workspace_agent.py candidates "<主题关键词>"` 查同主题。沿用稳定标题，用 `supersedes` 指向已替代的旧结论；合并多条时传 ID 数组。内容相同且无结论变化时省略这条记忆。证据使用当前存在的相对路径，迁移后先核对新位置再更新。

归属尚未确定时，可复用的事实可以只提交 `memory`，候选任务的状态会保留。处理已有待核实项时，核对原始证据和同一轮验收，历史回填沿用原 `key`。记忆的标题和别名使用用户能认出的版本、产物或用途。

```json
{"memory":[{"title":"评测结果的跨版本比较口径","content":"跨版本比较复用同一冻结题集和评分脚本，结果注明样本范围、生成上限和分母。","aliases":["同口径评测"],"evidence":["reports/eval-protocol.md"]}]}
```

已接入的项目需用新版技能运行 `init` 更新项目内的脚本。升级前已开始的回合兼容原有写回格式。

### 训练与评测估时

启动或接手训练、评测时，检查运行日志。从同一次运行的同一阶段选两条稳定推进的进度读数，两条读数带时间，并使用相同的单位（`step`、`sample` 或 `batch`）和已知总量。读数不足或总量未知时，先记录运行状态，等有足够依据再补估时。把读数和简短的日志来源随本轮 `record` 输入一起写回，只有 `in_progress` 任务可以带估时。普通开发任务省略 `run_estimate`。

```json
{
  "run_estimate": {
    "kind": "evaluation", "unit": "sample", "total": 1000,
    "start": {"at": "2026-12-02T10:00:00+08:00", "completed": 200},
    "latest": {"at": "2026-12-02T10:01:00+08:00", "completed": 300},
    "source": "reports/eval.log 的已评样本计数"
  }
}
```

这段示例是写回对象中的一个字段。采样时间须带时区，后一次的时间与累计进度都须更大，且进度须小于总量。运行时根据两个读数的时间差和进度差计算速率与预计结束时间。检查到新进展时，可用同一阶段更新的采样窗口重新估算。重启、切换阶段或进度达到总量但仍待验收时，先写入 `"run_estimate": null` 清除旧估时。状态离开进行中时会自动清除。到达预计时间后，核对实际运行结果再修改任务状态。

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
