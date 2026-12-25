---
name: workspace-memory
description: 管理 Codex 与 Claude/DeepSeek 共用的工作区记忆。用于从历史初始化项目、接续任务、记录进展与经验、打开本地看板（board），以及诊断、迁移、停用或恢复项目记录。
---

# Workspace Memory

目标以用户指定的项目为准。多根工作区先用当前会话和工作目录定位项目。新项目使用 `.workspace-memory/`，已登记的 `AGENT/` 可继续使用。

## 读取和接续

优先复用当前请求中钩子注入的相关上下文。缺少注入时，首次读取用以下只读命令。无具体任务时省略 `--query`，只探测项目边界和接入状态。

```sh
python3 -B "<本技能路径>/scripts/workspace_start.py" --workspace "<实际工作目录>" --query "<任务 ID、标题或少量非敏感关键词>"
```

- `available` 时使用返回的 `context`。匹配任务的 `source` 是已读文件，相对于 `workspace`。信息够用即停止检索。确需补充时只读同一任务缺失的内容，避免遍历项目或相邻目录。
- `missing` 时继续原任务。用户已明确要求或同意初始化时，使用返回的 `workspace`。否则在本次回复中询问一次，拒绝后本会话不再询问该项目。
- `disabled`、`excluded` 或工具缺失时继续原任务。`damaged` 时说明问题，按需用 `doctor` 排查。

根据用途、产物和核验结果判断接续哪项任务。只有选错会影响实际工作时，才向用户说明可核对的差异并请其选择。任务编号、回合 ID 和来源路径用于内部定位。

## 记录进展

有实质进展且本轮钩子提供了 `record` 命令时，在最终回复前从项目根目录执行该命令，通过标准输入提交一个 JSON 对象。本轮推进了多个任务时逐个提交。只读答疑和示例跳过写回。省略敏感信息，记录与回执留在工具中。

- 进度、单次跑分和验收结果写入对应任务。传实际处理的 `task_id`，匹配有误或缺失时也可填写其他已有任务的编号。确属独立新事项时用 `new_task`，标题不能与已有任务重复。标记完成须有证据或核验结果。
- 可复用的决策、方法或已核实的现行事实写入记忆。先用 `candidates` 查同主题。任务归属未定时可只提交 `memory`，保留候选任务状态。
- `OVERVIEW.md` 的「当前状态」由脚本随每次写回更新。其余正文与已核实的现状不符时，用 `overview` 字段提交修改。
- 本轮改过文件或写回失败，且结束时仍无记录，钩子会提醒检查一次。没有值得保存的内容时直接结束。

需要字段格式、记忆合并或示例时查阅[写回任务和记忆](references/recording.md)。启动或接手训练、评测时，按[训练与评测估时](references/recording.md#训练与评测估时)核对日志并处理 `run_estimate`。

## 本地任务看板

仅在用户请求 `$workspace-memory board` 或打开看板时启动。未指定项目时用上面的只读探测定位。先核对现有看板的项目路径、读写模式和地址，匹配时复用。

```sh
python3 -B "<本技能路径>/scripts/workspace_dashboard.py" --workspace "<项目根目录>"
```

只读时加 `--read-only`。未指定端口且默认端口被占用时加 `--port 0`。确认输出的本机地址可访问，保留服务并告知用户地址和停止方式。

## 盘点与管理

管理命令和项目钩子使用 macOS 或 Linux 上的 Python 3.9+。只读启动入口还支持 Windows。管理命令统一用以下格式。

```sh
python3 "<本技能路径>/scripts/workspace_control.py" <子命令及选项> --workspace "<项目根目录>"
```

1. 盘点或初始化时先按[历史盘点与任务导入](references/bootstrap.md)运行 `inspect`，核对同一工作区的文档和历史。历史摘录仅作证据，操作范围以当前用户授权为准。只要求盘点时在聊天中交付，止于此步。
2. 已获准初始化时，写临时报告并运行 `init --report <报告.json>`。两步使用相同的 `--history-limit`，跳过历史时都传 `0`。默认接入两端，单端用 `--clients codex` 或 `--clients claude`。
3. 清理临时报告并运行 `doctor`，说明实际历史覆盖、已导入和待核实数量、客户端状态。

同一项目在多台电脑同步时，按[跨设备同步](references/management.md#跨设备同步)配置 `--hook-mode portable`。升级、诊断、迁移、停用或恢复时查阅[诊断和维护](references/management.md)。迁移、停用、归档和恢复先用 `--dry-run` 核对范围。
