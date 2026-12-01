# Workspace Memory

**把项目进展、交接记录和经验留在工作区，换个会话也能接着做。**

[快速开始](#快速开始) · [数据与隐私](#数据与隐私) · [测试](#测试)

Workspace Memory 提供 `workspace-agent` 技能。Codex 和使用 Claude Code 钩子协议的客户端可以共用项目根目录里的 `.workspace-memory/`，按任务读写同一份记录。

## 为什么做 Workspace Memory

隔几天回到一个项目，最花时间的往往是翻聊天记录，确认上次做到了哪一步，哪些结论已经核对过。Workspace Memory 把这些信息按任务留在项目里。需要接手时，客户端只取当前任务和少量相关记忆。

- **初始化项目**时，技能根据现有文档和能核对归属的近期会话整理概览。状态已确认的历史任务带着来源进入任务列表，待核实的事项单独显示。
- **继续任务**时，钩子按请求加载相关内容。同一会话可直接说「继续」，也可以用任务 ID、完整标题或唯一别名切换任务。
- **记录进展**时，模型可以在回复末尾用普通 `json` 代码块写回状态、验证证据、下一步和可复用经验。写回会核对当前任务版本，避免过期的会话更新覆盖新进展。

## 快速开始

脚本使用 Python 标准库，需要 macOS 或 Linux 上的 Python 3.9 及以上版本。

### 1. 安装技能

在 Codex 中发送以下命令。访问私有仓库需要已授权的 GitHub 账号和本机 Git 凭证。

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

按客户端提示信任项目和钩子，然后在项目里完成一轮简单任务。用 `doctor` 确认观察到对应客户端的钩子事件。之后换会话接手时，可以说「继续 T-…」。

### 从终端初始化

终端入口可直接完成文件盘点、概览生成和钩子注册。下面这组命令跳过历史采样。

```sh
gh repo clone holamochi/workspace-memory
cd workspace-memory

project_root="/absolute/path/to/your/project"
control="skills/workspace-agent/scripts/workspace_control.py"
python3 "$control" init --workspace "$project_root" --history-limit 0
python3 "$control" doctor --workspace "$project_root"
```

只接入 Codex 时传入 `--clients codex`。Claude Code 和使用 Claude 钩子的 T3 DeepSeek 对应 `--clients claude`。 [技能操作说明](skills/workspace-agent/SKILL.md)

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

任务名称含糊时，`context` 和回合钩子最多给出 3 条候选摘要。用选中的任务 ID 开始下一回合即可更新它。匹配到 `to_verify` 时会提示先核对证据。要建立独立事项，可以明确说「新建任务」。

设置 `WORKSPACE_AGENT_RERANKER` 可接入自定义筛选程序。该程序接收查询和最多八条候选摘要，返回最多两个候选 ID。筛选超时或输出无效时，钩子回到本地排序。

</details>

## 升级与停用

升级后运行 `init` 可更新运行脚本并保留数据目录。已有 `AGENT/` 的项目可先运行 `migrate --dry-run` 检查范围，再执行 `migrate` 切换到 `.workspace-memory/`。在嵌套工作区中，也要升级上一级工作区的运行脚本，让它识别子项目的新布局。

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

测试覆盖历史任务去重、跨布局续接、迁移回滚、JSON 写回、上下文上限和归档。macOS 上已用 T3 DeepSeek V4.1 Flash 验证过实际续接和写回。
