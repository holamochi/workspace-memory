# 写回任务和记忆

使用本轮钩子给出的 `python3 .workspace-agent/workspace_agent.py record <回合ID>`。Antigravity、尚未信任钩子的 Codex 等没有注入的会话，改用 `workspace_start.py` 结果中 `record` 字段给出的完整命令，也可运行 `python3 .workspace-agent/workspace_agent.py guide` 取得。同一对话的后续请求可继续使用这条命令。读取本身不留下记录，首次写回时才登记回合。每个 JSON 对象更新一个任务，可附带相关记忆、估时和概览修改。本轮推进了多个任务时逐个提交。写回后还能继续补充，内容完全相同的重复提交只写一次，返回 `replayed`。

## 任务更新

- 传实际处理的 `task_id`。钩子按关键词匹配任务，匹配有误、有歧义或缺失时，先用 `python3 .workspace-agent/workspace_agent.py context "<任务标题>"` 核对，再填写该任务的编号。用户要求新建，或核对后确认是独立事项时传 `new_task` 对象，填写 `title`、`goal`，可加文本 `acceptance` 和数组 `aliases`。标题与已有任务或待核实事项相同会被拒绝，此时改用原任务。两者只选一个。
- 填写 `status`（`todo`、`in_progress`、`waiting`、`blocked` 或 `done`）和 `summary`。用 `next` 记录下一步，用 `verification` 说明核验结果。`done` 至少提供 `evidence` 或 `verification` 之一。
- `evidence` 是项目内已存在的相对路径数组，迁移后先核对新位置。需补充路径用途时用 `paths` 数组，每项含 `path` 和 `purpose`。SSH 路径另填主机别名 `host`，`path` 用远端绝对路径。

本轮开始后，该任务若被其他会话更新，写回返回 `conflict`，同时给出对方的最新进展和版本号。把双方进展合并到 `status`、`summary` 和 `next`，加上 `"base_revision": <版本号>` 重新提交。双方结论矛盾时先核对现场，再决定写什么。

无法确认归属时，保留候选任务状态。对 `to_verify` 项，核对原始证据和同一轮验收后，按[历史回填流程](bootstrap.md)沿用原 `key` 导入。

## 记忆更新

从项目根目录运行 `python3 .workspace-agent/workspace_agent.py candidates "<主题关键词>"`。沿用稳定、易识别的标题，结论未变时跳过。替代旧结论时用 `supersedes` 指定原记忆 ID，合并多条时传 ID 数组。

任务记忆随任务更新一起提交。可复用的事实尚无明确归属时，只提交项目级记忆。

```json
{
  "memory": [{
    "title": "评测结果的跨版本比较口径",
    "content": "跨版本比较复用同一冻结题集和评分脚本，结果注明样本范围、生成上限和分母。",
    "aliases": ["同口径评测"],
    "evidence": ["reports/eval-protocol.md"]
  }]
}
```

## 概览更新

`OVERVIEW.md` 的「当前状态」由脚本根据任务和记忆生成，每次写回后自动刷新，无需提交。其余正文保留原文。发现正文与已核实的现状不符时，用 `overview` 提交最多 5 处替换，可与任务或记忆合并，也可单独提交。

```json
{
  "overview": [{
    "old": "128 份错稿的独立留出集仍未开封。",
    "new": "独立留出集已开封，确认门槛未达到，详见验收报告。"
  }]
}
```

`old` 须与正文完全一致，且只出现一次。`new` 留空表示删除。通过这个字段修改，概览仍可由脚本管理。直接编辑文件会被视为手改，之后需先保存这份内容才能刷新或归档。

## 训练与评测估时

仅对 `in_progress` 的训练（`training`）或评测（`evaluation`）任务估时。从同一次运行的同一阶段选两条稳定推进的日志读数。两次使用相同单位（`step`、`sample` 或 `batch`），时间带时区且递增，累计进度满足 `0 ≤ start < latest < total`。读数不足或总量未知时先记录进展。

将以下字段并入任务更新。提供日志来源，速率与预计结束时间由脚本计算。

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

普通开发省略 `run_estimate`。任务仍在进行时，省略该字段会保留已有估时，可用新读数更新。重启、切换阶段或进度达到总量但仍待验收时，传 `"run_estimate": null` 清除旧估时。离开进行中状态会自动清除。到达预计时间后，核对实际结果再更改任务状态。
