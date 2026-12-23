# Workspace Memory

**把项目进展、交接记录和经验留在工作区，换个会话也能接着做。**

[快速开始](#快速开始) · [数据与隐私](#数据与隐私) · [测试](#测试) · [许可证](#许可证)

Workspace Memory 提供 `workspace-agent` 技能。Codex 和使用 Claude Code 钩子协议的客户端可以共用项目根目录里的 `.workspace-memory/`，按任务读写同一份记录。

## 为什么做 Workspace Memory

隔几天回到一个项目，最花时间的往往是翻聊天记录，确认上次做到了哪一步，哪些结论已经核对过。Workspace Memory 把这些信息按任务留在项目里。需要接手时，客户端只取当前任务和少量相关记忆。

- **初始化项目**时，技能根据现有文档和能核对归属的近期会话整理概览。状态已确认的历史任务带着来源进入任务列表，待核实的事项单独显示。
- **继续任务**时，钩子按请求加载相关内容。同一会话可直接说「继续」，也可以用完整标题或唯一别名切换任务。
- **记录进展**时，模型在最终回复前通过项目内的 `record` 命令保存结果、验证证据和下一步。写回会核对当前任务版本，避免过期的会话更新覆盖新进展。已有成果的任务归属还未确定时，可保存成项目级笔记，供后续检索。

## 快速开始

脚本使用 Python 标准库，需要 macOS 或 Linux 上的 Python 3.9 及以上版本。

### 1. 安装技能

在 Codex 中发送以下命令。

```text
$skill-installer install https://github.com/holamochi/workspace-memory/tree/main/skills/workspace-agent
```

### 2. 初始化目标工作区

在目标项目的新 Codex 会话里发送下面这句。

```text
用 $workspace-agent 初始化当前工作区，完成后运行 doctor 检查。
```

初始化默认注册 Codex 和 Claude 两端的项目钩子。首次接入时，可指定只启用一个客户端，也可只盘点文件并跳过会话历史。

### 3. 确认钩子生效

按客户端提示信任项目和钩子，然后在项目里完成一轮简单任务。用 `doctor` 确认观察到对应客户端的钩子事件。之后换会话接手时，可以说「继续安装验收」。

### 从终端初始化

终端入口可直接完成文件盘点、概览生成和钩子注册。下面这组命令跳过历史采样。

```sh
git clone https://github.com/holamochi/workspace-memory.git
cd workspace-memory

project_root="/absolute/path/to/your/project"
control="skills/workspace-agent/scripts/workspace_control.py"
python3 "$control" init --workspace "$project_root" --history-limit 0
python3 "$control" doctor --workspace "$project_root"
```

只接入 Codex 时传入 `--clients codex`。Claude Code 和使用 Claude 钩子的 T3 DeepSeek 对应 `--clients claude`。 [技能操作说明](skills/workspace-agent/SKILL.md)

### 从全局指令接入

把下方规则加入 Codex 的用户级 `AGENTS.md` 和 Claude Code 的用户级 `CLAUDE.md`。命令假定技能安装在 `$HOME/.codex/skills/workspace-agent`，安装在其他位置时使用实际路径。启动入口仅用 Python 3.9+ 的标准库，可在 macOS、Linux 和 Windows 读取记录。在 Windows 上可用 `python -B` 运行。项目初始化和钩子仍需要 macOS 或 Linux。

<!-- workspace-agent-global:start -->
```markdown
## Workspace Memory

- 每个新会话首次处理能确定本地项目目录的请求时，先使用当前请求的 Workspace Agent 注入上下文。已有相关注入时直接复用，跳过探测和重复读取。纯聊天或没有可确认项目目录时跳过。
- 缺少注入时，用这个入口首次读取项目历史。运行 `python3 -B "$HOME/.codex/skills/workspace-agent/scripts/workspace_start.py" --workspace "<当前项目的实际工作目录>" --query "<当前任务 ID、标题或少量无敏感信息的关键词>"`。无具体任务时省略 `--query`。工具缺失时继续原任务。
- `available` 时用返回的 `context` 回答。`source` 是本轮已读取的内部证据路径，相对于 `workspace`。信息足以回答时立即结束历史检索。只有用户的问题确需缺失字段时，才定点读取同一任务的来源文件，避免枚举项目和相邻工作区。
- `missing` 时继续原任务，并在本次回复中主动询问一次是否初始化。用户明确同意或已经明确要求创建时，按 `workspace-agent` 技能在返回的项目根目录初始化。用户拒绝后，本会话对同一项目不再询问。`disabled` 或 `excluded` 时继续原任务。`damaged` 时说明发现的问题，需进一步排查时使用 `doctor`。
- 只有选错会影响实际工作时，才请用户按用途和可核对的差异选择，例如「最新验收版」「复训主线」「上次评测版」。任务编号、回合 ID 和 `source` 路径用于内部定位。
- 有实质进展且本轮钩子提供了记录命令时，从项目根目录运行 `python3 .workspace-agent/workspace_agent.py record <回合ID>`，通过标准输入提交更新。单次进度、跑分和验收写入对应任务。需要跨会话复用的决策、方法和已核实的现行事实先检索同主题，用稳定标题更新或合并已有记忆。可复用的事实在任务归属未定时可写入项目级 `memory`。记录和回执留在工具中，最终回复直接交付成果。
```
<!-- workspace-agent-global:end -->

探测沿工作目录向上查找最近的已接入项目或 Git 仓库边界，支持 `.workspace-memory/` 和已登记的 `AGENT/`。在全新的非 Git 项目里，请传入项目根目录。停用后保留的记录和归档都返回 `disabled`。用户主目录与文件系统根目录返回 `excluded`。带 `--query` 时先检索项目任务和记忆摘要索引，再读取匹配的条目。匹配到任务时，`source` 指向本次实际读取的 `task/<任务 ID>/state.json`。返回的上下文与钩子共用 3,000 UTF-8 字节上限。探测和读取都无需创建运行锁、执行项目脚本或扫描个人会话。`doctor` 可进一步检查配置、记录完整性和钩子事件。

## 数据与隐私

每个工作区有自己的 `.workspace-memory/` 数据。日常记录保存在项目目录，钩子注入的上下文会随请求交给所选模型客户端。默认在本机筛选，每轮最多注入一个匹配任务和两条记忆，总上限为 3,000 UTF-8 字节。

| 路径 | 内容 |
| --- | --- |
| `OVERVIEW.md` | 初始化时的项目概览和来源索引 |
| `task/` 和 `task_abstract/` | 任务状态、证据、下一步和会话索引 |
| `memory/`、`memory_index/` 和 `path_index/` | 可复用经验、记忆索引和相关路径 |
| `history-todo/status.json` | 按状态查看当前任务 |
| `history-todo/to-verify.json` | 状态待核实的历史事项及其来源 |
| `_journal/` 和 `_runtime/` | 更新记录、回合和钩子诊断 |

<details>
<summary>手动查看上下文与筛选候选记忆</summary>

在已初始化的项目根目录运行。

```sh
python3 .workspace-agent/workspace_agent.py context "T-实际任务ID"
python3 .workspace-agent/workspace_agent.py candidates "安装验收"
```

可用 `prepare-selection` 指定候选 ID。需要按会话处理「继续」时，同时传入 `--client claude --session-id <会话ID>`，Codex 使用 `--client codex`。会话 ID 可在钩子诊断中找到。

任务名称含糊时，`context` 和回合钩子最多给出 3 条供模型检查的候选摘要。如果选择会改变实际操作，模型用版本用途和可核对的差异向用户确认，再用选定的任务编号关联后续进展。匹配到 `to_verify` 时会提示先核对证据。要建立独立事项，可以明确说「新建任务」。

设置 `WORKSPACE_AGENT_RERANKER` 可接入自定义筛选程序。该程序接收查询和最多八条候选摘要，返回最多两个候选 ID。筛选超时或输出无效时，钩子回到本地排序。

</details>

## 本地任务看板

可在本地回环地址启动单项目 HTML 看板，查看当前正式任务的进度分布、筛选搜索与详情，并更新任务状态、下一步与核验依据，同时在独立页签只读浏览已分离的历史归档快照。写回复用现有事务锁、版本校验和账本，客户端钩子会直接看到最新进展。

在项目会话里发送下面这句，按需打开看板。已在同一项目以同一模式运行的看板可直接复用。

```text
用 $workspace-agent board 打开当前项目看板
```

也可从终端手动启动。

```sh
python3 skills/workspace-agent/scripts/workspace_dashboard.py --workspace "/absolute/path/to/your/project"
```

默认监听 `http://127.0.0.1:8765/`。用 `--port <端口>` 指定端口（`0` 表示自动分配），用 `--read-only` 开启只读预览。归档页显示最近 100 份归档快照。

训练和评测进行中时，Agent 可用同一次运行的两次日志进度读数写回估时。看板的「运行估时」按预计结束时间排列，展示实测进度、速率和倒计时。到点后显示「待复核」，任务是否完成以实际验收为准。Agent 写入新采样后，点击「刷新」即可加载新估时。普通开发任务沿用状态和下一步。采样与写回方式见 [训练与评测估时](skills/workspace-agent/SKILL.md#训练与评测估时)。

## 升级与停用

更新技能后，在每个已接入项目上运行 `init` 以更新项目内的运行脚本并保留数据目录。需要保持单客户端接入时，传入原来的 `--clients` 选项。升级后的新回合通过 `record` 写回，升级前已经开始的回合仍兼容原有写回格式。

已有 `AGENT/` 的项目可先运行 `migrate --dry-run` 检查范围，再执行 `migrate` 切换到 `.workspace-memory/`。在嵌套工作区中，也要升级上一级工作区的运行脚本，让它识别子项目的新布局。

| 操作 | 命令 |
| --- | --- |
| 恢复旧目录布局并保留新进展 | `migrate --rollback` |
| 预演停用 | `uninstall --dry-run` |
| 停用钩子并保留项目记录 | `uninstall` |
| 停用并把记录移入项目内的归档 | `uninstall --archive-data` |
| 恢复已归档的记录 | `restore <归档目录名>` |

这些命令由 `workspace_control.py` 执行，目标项目用 `--workspace` 指定。 [停用与恢复说明](skills/workspace-agent/SKILL.md#诊断和回收)

## 测试

```sh
python3 -m unittest discover -s tests -v
```

测试覆盖历史任务去重、跨布局续接、迁移回滚、写回兼容性、上下文上限和归档。旧版续接和写回流程曾在 macOS 上通过 T3 DeepSeek V4.1 Flash 验证。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
