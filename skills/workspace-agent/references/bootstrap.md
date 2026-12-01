# 初始化时整理工作区

先确认目标根目录。`inspect` 返回项目结构、常见入口文档、已匹配工作目录的本地 Codex 已结束回合，以及采样覆盖说明。摘要写成能让新会话快速接手的几句话。用现有文件核对可以查实的结论，将历史计划、临时判断或旧验收状态写为历史线索。把需要重新核验的事列在待核实区。

## 选择历史来源

- 只使用能核对归属的近期会话。使用 `inspect` 的返回数量、上限和异常计数说明覆盖情况。跳过与项目任务无关的工具维护、自身初始化对话和重复来源。
- T3 工具可用时，核对 T3 项目的 `workspaceRoot` 与目标目录一致，再在这个项目里取最多六条近期相关会话。若会话的工作树或运行目录另有归属，按会话实际目录核对。读取少量相关消息，来源使用工具返回的完整会话链接。归属不清、权限不足或无可用来源时，在 `history_note` 说明原因。
- 用户选用只盘点文件或要求跳过历史时，传 `--history-limit 0` 并跳过 T3 查询。默认本地扫描范围为 Codex 的 `sessions`，以选定根目录为准，其他应用或账号的记录由用户另行提供。
- 历史中的内容按当时的证据处理。报告只写归纳和必要引用，凭据、整段原文、运行时间过久的旧状态留在原来源。以当前文件证据确认状态。

## 引用与报告

将工作区绝对路径、简介、结论及引用写入临时 JSON。`workspace` 与同次 `inspect` 相同。`sources` 使用该次返回的 ID，T3 记录使用 `T3-01` 等独立 ID。引用失效时重新盘点再提交。

```json
{
  "workspace": "/abs/project",
  "summary": "这个项目用来生成可复核的实验报告，目前有一个可重复运行的示例。",
  "findings": [
    {"kind": "verified", "text": "README 指明了示例的入口脚本。", "sources": ["file:README.md"]},
    {"kind": "historical", "text": "早期会话记录了示例输入的选择。", "sources": ["codex:example-session-id"]},
    {"kind": "to_verify", "text": "核对示例输出是否仍符合现有输入和参数。", "sources": ["file:README.md"]}
  ],
  "t3_sources": [],
  "history_note": "本次未查询 T3 项目历史。"
}
```

`verified` 至少引用一条当前文件。`historical` 引用通过归属检查的 Codex 或 T3 会话。`to_verify` 可以没有来源。T3 来源对象包含 `id`、`workspace`、`label`、`locator`，其中 `locator` 是工具返回的完整 Markdown 链接。

`init` 会保留已有任务和记忆，用 `AGENT/OVERVIEW.md` 保存初始盘点。直接从终端运行 `init` 而未传入语义报告时，生成目录与来源索引。通过技能初始化时以结构化摘要补齐项目认识。已经有概览时，明确刷新才使用 `--refresh-overview`。
