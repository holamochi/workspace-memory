# 历史盘点与任务导入

先确认目标根目录。`inspect` 返回项目结构、常见入口文档、已匹配工作目录的本地 Codex 已结束回合，以及采样覆盖说明。摘要写成能让新会话快速接手的几句话。用现有文件核对可以查实的结论，将历史计划、临时判断或旧验收状态写为历史线索。把需要重新核验的事列在待核实区。

## 选择历史来源

- 只使用能核对归属的近期会话。使用 `inspect` 的返回数量、上限和异常计数说明覆盖情况。跳过与项目任务无关的工具维护、自身初始化对话和重复来源。
- T3 工具可用时，核对 T3 项目的 `workspaceRoot` 与目标目录一致，再在这个项目里取最多六条近期相关会话。若会话的工作树或运行目录另有归属，按会话实际目录核对。读取少量相关消息，来源使用工具返回的完整会话链接。归属不清、权限不足或无可用来源时，在 `history_note` 说明原因。
- `init --report` 会重新核对来源。盘点和初始化使用相同的 `--history-limit`。只盘点文件时，两条命令都传 `--history-limit 0`，并跳过 T3 查询。默认本地扫描范围为 Codex 的 `sessions`，以选定根目录为准。
- 历史中的内容按当时的证据处理。报告只写归纳和必要引用，凭据、整段原文、运行时间过久的旧状态留在原来源。以当前文件证据确认状态。

## 识别可接续的任务

- 把同一项工作的多条会话合成一个任务。同一任务沿用稳定的英文小写 `key`，后续可用任务 ID 接手。若已有任务，沿用它的完整标题或别名。技能会跳过重复项并保留现有进展。
- `done` 需要实际完成或验收的依据。`todo` 需要可确认的任务承诺。`in_progress`、`waiting` 和 `blocked` 需要最近的会话或当前文件支持该状态。存在冲突、旧计划过时或验收仍待查时用 `to_verify`，在摘要或下一步写清要核对什么。
- 每项任务引用至少一条核对过归属的会话。有当前文件证据时，可使用 `evidence` 附上真实存在的项目相对路径。用一句话在 `verification` 说明核对到了什么。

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
  "tasks": [
    {
      "key": "publish-example-output",
      "title": "发布示例输出",
      "status": "done",
      "summary": "已运行并保存示例输出。",
      "verification": "当前输出文件包含示例的预期结果。",
      "sources": ["codex:example-session-id"],
      "evidence": ["examples/output.json"]
    },
    {
      "key": "verify-input-assumptions",
      "title": "核对示例的输入假设",
      "status": "to_verify",
      "summary": "历史会话提到需要复核输入范围。",
      "next": "对照当前输入和运行参数。",
      "sources": ["codex:example-session-id"]
    }
  ],
  "t3_sources": [],
  "history_note": "本次未查询 T3 项目历史。"
}
```

`verified` 至少引用一条当前文件。`historical` 引用通过归属检查的 Codex 或 T3 会话。`to_verify` 可以没有来源。T3 来源对象包含 `id`、`workspace`、`label`、`locator`，其中 `locator` 是工具返回的完整 Markdown 链接。

每次报告最多 12 项 `tasks`，每项最多引用 5 个 `sources`。任务的 `key` 最多 64 个字符，限小写字母、数字、连字符和下划线，首字符为字母或数字。`tasks` 中的 `to_verify` 会进入待核实列表，补齐证据后可用同一个 `key` 导入正式任务。项目层面的待核实线索仍可放在 `findings`。

`init --report` 使用 `OVERVIEW.md` 保存初始盘点，保留已有任务和记忆。给已有工作区补录任务时可直接传报告。「当前状态」会随写回自动更新。`--refresh-overview` 用新的盘点结果替换其余正文，只在用户明确要求重做盘点时使用，并先告知会覆盖哪些整理过的内容。
