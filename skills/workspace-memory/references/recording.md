# 写回任务和记忆

使用本轮钩子给出的 `python3 .workspace-agent/workspace_agent.py record <回合ID>`。把同一回合的任务更新、记忆和估时合并为一个 JSON 对象。已成功写入的回合再次提交只会返回 `replayed`。

## 任务更新

- 已绑定且与实际工作相符时传 `task_id`。未绑定且用户要求新建或确认是独立事项时传 `new_task` 对象，填写 `title`、`goal`，可加 `acceptance`、`aliases`。两者只选一个。
- 填写 `status`（`todo`、`in_progress`、`waiting`、`blocked` 或 `done`）和 `summary`。用 `next` 记录下一步，用 `verification` 说明核验结果。`done` 至少提供 `evidence` 或 `verification` 之一。
- `evidence` 是项目内已存在的相对路径数组，迁移后先核对新位置。需补充路径用途时用 `paths` 数组，每项含 `path` 和 `purpose`。SSH 路径另填主机别名 `host`，`path` 用远端绝对路径。

若任务匹配有歧义，保留候选任务状态。对 `to_verify` 项，核对原始证据和同一轮验收后，按[历史回填流程](bootstrap.md)沿用原 `key` 导入。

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
