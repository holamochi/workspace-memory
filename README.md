# Workspace Memory

**把项目进展、交接记录和经验留在工作区，换个会话也能接着做。**

[快速开始](#快速开始) · [数据与隐私](#数据与隐私) · [测试](#测试) · [许可证](#许可证)

Workspace Memory 提供 `workspace-memory` 技能。Codex 和使用 Claude Code 钩子协议的客户端可以共用项目根目录里的 `.workspace-memory/`，按任务读写同一份记录。

## 为什么做 Workspace Memory

隔几天回到一个项目，最花时间的往往是翻聊天记录，确认上次做到了哪一步，哪些结论已经核对过。Workspace Memory 把这些信息按任务留在项目里。需要接手时，客户端只取当前任务和少量相关记忆。

- **初始化项目**时，技能根据现有文档和能核对归属的近期会话整理概览。状态已确认的历史任务带着来源进入任务列表，待核实的事项单独显示。
- **继续任务**时，钩子按请求加载相关内容。同一会话可直接说「继续」，也可以用完整标题或唯一别名切换任务。
- **记录进展**时，模型在最终回复前通过项目内的 `record` 命令保存结果、验证证据和下一步。写回会核对当前任务版本，避免过期的会话更新覆盖新进展。已有成果的任务归属还未确定时，可保存成项目级笔记，供后续检索。每次写回后，`OVERVIEW.md` 的「当前状态」会自动刷新。
- **回答结束时检查**本轮是否改过文件或写回失败。如果仍无记录，钩子提醒模型检查一次。模型可以判断无需记录并直接结束，纯问答不会触发。
- **没有钩子也能写回**。Antigravity 或尚未信任钩子的 Codex 用 `workspace_start.py` 读取项目时，会同时拿到可直接使用的 `record` 命令，也可以在项目里运行 `python3 .workspace-agent/workspace_agent.py guide` 获取。这类会话没有结束提醒，由模型自行检查。

## 快速开始

脚本使用 Python 标准库，需要 macOS 或 Linux 上的 Python 3.9 及以上版本。

### 1. 安装技能

在 Codex 中发送以下命令。

```text
$skill-installer install https://github.com/holamochi/workspace-memory/tree/main/skills/workspace-memory
```

### 2. 初始化目标工作区

在目标项目的新 Codex 会话里发送下面这句。

```text
用 $workspace-memory 初始化当前工作区，完成后运行 doctor 检查。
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
control="skills/workspace-memory/scripts/workspace_control.py"
python3 "$control" init --workspace "$project_root" --history-limit 0
python3 "$control" doctor --workspace "$project_root"
```

只接入 Codex 时传入 `--clients codex`。Claude Code 和使用 Claude 钩子的 T3 DeepSeek 对应 `--clients claude`。 [技能操作说明](skills/workspace-memory/SKILL.md)

如果项目和钩子配置一起在多台电脑之间同步，先在各机安装技能，再在一台电脑上用 `init --hook-mode portable` 切换。两端可以使用不同的用户名、项目目录和 Python 路径。详见[跨设备同步与切回单机模式](skills/workspace-memory/references/management.md#跨设备同步)。

跨设备钩子沿用旧技能名 `workspace-agent` 的固定路径。切换前，在每台电脑上建立兼容入口。

```sh
mkdir -p "$HOME/.codex/skills/workspace-agent"
ln -s ../workspace-memory/scripts "$HOME/.codex/skills/workspace-agent/scripts"
```

如果本机装过旧名技能，先安装 `workspace-memory`，再移走旧的 `workspace-agent` 目录，然后运行上面的命令。

### 从全局指令接入

按需将下方规则加入 Codex 用户级 `AGENTS.md` 或 Claude Code 用户级 `CLAUDE.md`。按实际安装位置调整技能路径。只读入口也支持 Windows，可用 `python -B` 运行。

<!-- workspace-agent-global:start -->
```markdown
## Workspace Memory

- 新会话首次处理本地项目时，优先复用当前请求的 Workspace Agent 注入。纯聊天或项目目录不明时跳过。
- 缺少相关注入时运行 `python3 -B "$HOME/.codex/skills/workspace-memory/scripts/workspace_start.py" --workspace "<实际工作目录>" --query "<任务 ID、标题或少量非敏感关键词>"`。无具体任务时省略 `--query`。
- `available` 时使用 `context`，信息够用即停止检索。`source` 是相对 `workspace` 的已读路径，仅在缺少必要信息时定点补读同一任务。只有选错会影响工作时，才按用途和已核实的差异请用户选择。
- `missing` 时继续原任务。用户已明确要求或同意时按 `workspace-memory` 在返回的项目根目录初始化。否则在本次回复中询问一次，拒绝后本会话不再询问该项目。
- 工具缺失、`disabled` 或 `excluded` 时继续原任务。`damaged` 时说明问题，按需用 `doctor` 排查。
- 有实质进展时，按本轮钩子或上述读取结果给出的 `record` 命令在回复前写回。任务编号、回合 ID、`source` 和回执仅供内部使用。
```
<!-- workspace-agent-global:end -->

探测沿工作目录向上查找最近的已接入项目或 Git 仓库边界。全新的非 Git 项目请传项目根目录。已停用或归档的项目返回 `disabled`，用户主目录和文件系统根目录返回 `excluded`。指定 `--query` 时先查摘要索引，再读取匹配条目。整个过程不创建运行锁、不执行项目脚本，也不扫描个人会话。

## 数据与隐私

每个工作区有自己的 `.workspace-memory/` 数据。日常记录保存在项目目录，钩子注入的上下文会随请求交给所选模型客户端。默认在本机筛选，每轮最多注入一个匹配任务和两条记忆，总上限为 3,000 UTF-8 字节。

| 路径 | 内容 |
| --- | --- |
| `OVERVIEW.md` | 自动更新的当前状态，以及初始化时的项目概览和来源索引 |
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

接续已确定的任务时，只召回该任务的记忆，以及请求中明确提到完整标题、别名或编号的项目笔记。任务有歧义或仍待核实时，候选任务的记忆不会混入上下文。没有指定任务的普通关键词查询仍可跨任务检索。

直接用项目笔记的标题或别名查询时，精确匹配的笔记优先于名称相近的任务。要继续某项工作，可明确说「继续」并附上任务标题，或使用任务编号。

可用 `prepare-selection` 指定候选 ID。需要按会话处理「继续」时，同时传入 `--client claude --session-id <会话ID>`，Codex 使用 `--client codex`。会话 ID 可在钩子诊断中找到。

任务名称含糊时，`context` 和回合钩子最多给出 3 条供模型检查的候选摘要。如果选择会改变实际操作，模型用版本用途和可核对的差异向用户确认，再用选定的任务编号关联后续进展。匹配到 `to_verify` 时会提示先核对证据。要建立独立事项，可以明确说「新建任务」。

设置 `WORKSPACE_AGENT_RERANKER` 可接入自定义筛选程序。该程序接收查询和最多八条候选摘要，返回最多两个候选 ID。筛选超时或输出无效时，钩子回到本地排序。

</details>

## 本地任务看板

可在本地回环地址启动单项目 HTML 看板，查看当前正式任务的进度分布、筛选搜索与详情，并更新任务状态、下一步与核验依据，同时在独立页签只读浏览已分离的历史归档快照。写回复用现有事务锁、版本校验和账本，客户端钩子会直接看到最新进展。

在项目会话里发送下面这句，按需打开看板。已在同一项目以同一模式运行的看板可直接复用。

```text
用 $workspace-memory board 打开当前项目看板
```

也可从终端手动启动。

```sh
python3 skills/workspace-memory/scripts/workspace_dashboard.py --workspace "/absolute/path/to/your/project"
```

默认监听 `http://127.0.0.1:8765/`。用 `--port <端口>` 指定端口（`0` 表示自动分配），用 `--read-only` 开启只读预览。归档页显示最近 100 份归档快照。

看板的「运行估时」按预计结束时间排列，显示训练或评测的实测进度、速率和倒计时。到点后显示「待复核」，任务完成以实际验收为准。写入新采样后点击「刷新」即可更新。详见[训练与评测估时](skills/workspace-memory/references/recording.md#训练与评测估时)。

## 升级与停用

更新技能后，在已接入项目运行 `init` 更新项目内脚本。单端接入时沿用原来的 `--clients` 选项。

迁移、停用、归档和恢复前，先用 `--dry-run` 核对范围。普通停用保留项目记录。完整命令和回滚方式见[诊断和维护](skills/workspace-memory/references/management.md)。

## 测试

```sh
python3 -m unittest discover -s tests -v
```

测试覆盖历史任务去重、跨布局续接、迁移回滚、写回兼容性、上下文上限和归档。旧版续接和写回流程曾在 macOS 上通过 T3 DeepSeek V4.1 Flash 验证。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
