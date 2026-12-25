import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


SKILL = Path(__file__).resolve().parents[1] / "skills" / "workspace-memory"
SETTINGS = {"codex": ".codex/hooks.json", "claude": ".claude/settings.json"}
MANIFEST = ".workspace-agent/install.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def commands(path, event):
    return [hook["command"] for group in read_json(path)["hooks"][event]
            for hook in group["hooks"] if hook["type"] == "command"]


def snapshot(root):
    return {path.relative_to(root): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
            for path in root.rglob("*") if path.is_file()}


class PortableHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workspace-portable-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.env = self.make_home("用户 甲")
        self.project = self.base / "项目 甲"
        self.project.mkdir()
        self.docs = self.project / "资料 文件夹"
        self.docs.mkdir()
        self.launch_directory = self.base / "客户端 进程"
        self.launch_directory.mkdir()

    def make_home(self, name):
        home = self.base / name
        skills = home / ".codex/skills"
        shutil.copytree(SKILL, skills / "workspace-memory",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        # Portable commands keep the former skill path, so each device links it to the installed scripts.
        (skills / "workspace-agent").mkdir()
        (skills / "workspace-agent/scripts").symlink_to("../workspace-memory/scripts")
        return {
            "HOME": str(home),
            "CODEX_HOME": str(home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }

    def run_command(self, command, *, env, cwd, payload=None, check=True):
        result = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True,
                                input=json.dumps(payload) if payload is not None else "", timeout=15)
        if check:
            self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        return result

    def manage(self, action, *args, project=None, env=None, installer=False, check=True):
        project = self.project if project is None else project
        env = self.env if env is None else env
        scripts = Path(env["HOME"]) / ".codex/skills/workspace-memory/scripts"
        if installer:
            command = [str(scripts / "install_workspace.py"), action, str(project), *args]
        else:
            command = [str(scripts / "workspace_control.py"), action, "--workspace", str(project), *args]
            if action == "init":
                command.extend(("--history-limit", "0"))
        return self.run_command([sys.executable, *command], env=env, cwd=self.launch_directory, check=check)

    def hook(self, command, event, cwd, *, env=None, session="portable-session", check=True, **fields):
        payload = {"cwd": str(cwd), "session_id": session, "hook_event_name": event, **fields}
        return self.run_command(["/bin/sh", "-c", command], env=self.env if env is None else env,
                                cwd=self.launch_directory, payload=payload, check=check)

    def assert_ignored(self, command, cwd, *projects):
        before = [snapshot(project) for project in projects]
        result = self.hook(command, "UserPromptSubmit", cwd,
                           prompt="新建任务：不应读取或写回", turn_id="ignored-turn")
        self.assertEqual(json.loads(result.stdout), {})
        self.assertEqual([snapshot(project) for project in projects], before)

    def test_upgrade_and_run_across_user_and_project_paths(self):
        hook_path = self.project / SETTINGS["codex"]
        hook_path.parent.mkdir()
        custom_hook = {"type": "command", "command": "true"}
        write_json(hook_path, {"hooks": {"SessionStart": [{"hooks": [custom_hook]}]}})
        self.manage("init", "--hook-mode", "local", installer=True)
        identifier = read_json(self.project / MANIFEST)["workspace_id"]
        legacy = read_json(self.project / MANIFEST)
        legacy = {key: legacy[key] for key in ("schema_version", "workspace_id", "bundle", "clients")}
        legacy["clients"] = {
            client: {key: record[key] for key in ("command", "created_settings", "created_hooks",
                                                  "created_instructions", "added_separator", "created_events")}
            for client, record in legacy["clients"].items()
        }
        write_json(self.project / MANIFEST, legacy)
        old_commands = commands(hook_path, "SessionStart")
        self.manage("init", "--hook-mode", "portable")
        self.assertEqual(read_json(self.project / MANIFEST)["workspace_id"], identifier)
        upgraded = commands(hook_path, "SessionStart")
        self.assertEqual(upgraded[0], custom_hook["command"])
        self.assertEqual(len(upgraded), len(old_commands))
        self.assertNotEqual(upgraded[1], old_commands[1])

        second_env = self.make_home("用户 乙")
        for client in SETTINGS:
            with self.subTest(client=client):
                settings = self.project / SETTINGS[client]
                startup = commands(settings, "SessionStart")[-1]
                prompt = commands(settings, "UserPromptSubmit")[0]
                for command in (startup, prompt):
                    self.assertIn(".codex/skills/workspace-agent/scripts/workspace_hook.py", command)
                    self.assertIn(identifier, command)
                    self.assertNotIn(str(self.base), command)
                startup_result = self.hook(startup, "SessionStart", self.docs, session=client)
                self.assertEqual(json.loads(startup_result.stdout)["hookSpecificOutput"]["hookEventName"],
                                 "SessionStart")
                title = f"{client} 便携钩子验证"
                fields = {"turn_id": "portable-turn"} if client == "codex" else {}
                submitted = self.hook(prompt, "UserPromptSubmit", self.docs, session=client,
                                      prompt=f"新建任务：{title}", **fields)
                output = json.loads(submitted.stdout)["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "UserPromptSubmit")
                record = re.search(r"`(python3 \.workspace-agent/workspace_agent\.py record [0-9a-f]+)`",
                                   output["additionalContext"])
                self.assertIsNotNone(record)
                delta = {"new_task": {"title": title, "goal": "验证写回项目"}, "status": "done",
                         "summary": f"已验证 {client} 写回", "verification": "通过项目内命令写回"}
                result = self.run_command(["/bin/sh", "-c", record[1]], env=self.env, cwd=self.project,
                                          payload=delta)
                self.assertEqual(json.loads(result.stdout)["outcome"], "applied")

                if client == "codex":
                    relocated = self.base / "项目 乙"
                    self.project.rename(relocated)
                    self.docs = relocated / self.docs.name
                    self.project = relocated
                    shutil.rmtree(Path(self.env["HOME"]) / ".codex/skills")
                    self.env = second_env

        data = self.project / ".workspace-memory"
        tasks = read_json(data / "task_abstract/tasks.json")
        recorded = {}
        for task in tasks:
            state = read_json(data / "task" / task["id"] / "state.json")
            recorded[state["title"]] = (state["status"], state["recent"][-1]["client"])
        self.assertEqual(recorded, {f"{client} 便携钩子验证": ("done", client) for client in SETTINGS})
        before = snapshot(self.project)
        self.manage("doctor", installer=True)
        self.manage("doctor")
        self.manage("init", installer=True)
        self.manage("init")
        self.assertEqual(snapshot(self.project), before)
        self.assertEqual(list(self.launch_directory.iterdir()), [])

    def test_reject_wrong_workspace_and_disabled_nested_workspace(self):
        self.manage("init", "--hook-mode", "portable", installer=True)
        parent = commands(self.project / SETTINGS["codex"], "UserPromptSubmit")[0]
        unregistered = self.base / "未登记 项目"
        unregistered.mkdir()
        self.assert_ignored(parent, unregistered, self.project, unregistered)

        nested = self.docs / "嵌套 项目"
        nested.mkdir()
        self.manage("init", "--hook-mode", "portable", project=nested)
        child = commands(nested / SETTINGS["codex"], "UserPromptSubmit")[0]
        self.assertNotEqual(parent, child)
        self.assert_ignored(child, self.project, self.project)
        self.assert_ignored(parent, nested, self.project)
        self.manage("uninstall", project=nested)
        self.assertFalse((nested / SETTINGS["codex"]).exists())
        self.assert_ignored(child, nested, self.project)
        self.assert_ignored(parent, nested, self.project)

    def test_reject_rewritten_command(self):
        self.manage("init", "--hook-mode", "portable")
        hook_path = self.project / SETTINGS["codex"]
        event = "UserPromptSubmit"
        portable = commands(hook_path, event)[0]
        edited = read_json(hook_path)
        rewritten = f"env {portable}"
        edited["hooks"][event][0]["hooks"][0]["command"] = rewritten
        write_json(hook_path, edited)
        self.assert_ignored(rewritten, self.docs, self.project)
        self.assert_ignored(portable, self.docs, self.project)
        self.assertNotEqual(self.manage("doctor", check=False).returncode, 0)

    def test_portable_single_client_and_missing_launcher(self):
        self.manage("init", "--clients", "codex")
        self.manage("init", "--hook-mode", "portable")
        self.manage("init")
        self.assertEqual(list(read_json(self.project / MANIFEST)["clients"]), ["codex"])
        self.assertFalse((self.project / SETTINGS["claude"]).exists())
        self.manage("init", "--clients", "claude")
        self.assertIn("workspace_hook.py", commands(self.project / SETTINGS["claude"], "SessionStart")[0])
        entry = Path(self.env["HOME"]) / ".codex/skills/workspace-agent/scripts/workspace_hook.py"
        entry.unlink()
        self.assertNotEqual(self.manage("doctor", check=False).returncode, 0)
        self.manage("uninstall", "--dry-run")
        self.manage("uninstall")
        self.assertFalse(read_json(self.project / MANIFEST)["clients"])

    def test_manifest_cannot_claim_another_workspaces_command(self):
        self.manage("init", "--hook-mode", "portable")
        manifest = read_json(self.project / MANIFEST)
        record = manifest["clients"]["codex"]
        record["command"] = record["command"].replace(manifest["workspace_id"], "0" * 32)
        write_json(self.project / MANIFEST, manifest)
        before = snapshot(self.project)
        self.assertNotEqual(self.manage("uninstall", check=False).returncode, 0)
        self.assertEqual(snapshot(self.project), before)

    def test_reject_unregistered_client_then_return_to_local(self):
        self.manage("init", "--hook-mode", "portable")
        hook_path = self.project / SETTINGS["codex"]
        event = "UserPromptSubmit"
        portable = commands(hook_path, event)[0]
        claude_path = self.project / SETTINGS["claude"]
        claude_settings = read_json(claude_path)
        claude = commands(claude_path, event)[0]
        self.manage("uninstall", installer=True)
        self.manage("init", "--hook-mode", "portable", "--clients", "codex", installer=True)
        claude_path.parent.mkdir(exist_ok=True)
        write_json(claude_path, claude_settings)
        self.assert_ignored(claude, self.docs, self.project)

        self.manage("init", "--hook-mode", "local", "--clients", "codex")
        local = commands(hook_path, event)[0]
        self.assertNotEqual(local, portable)
        self.assertIn(str(self.project / ".workspace-agent/workspace_agent.py"), local)
        self.assert_ignored(portable, self.docs, self.project)
        result = self.hook(local, event, self.docs, prompt="核对本地钩子", turn_id="local-turn")
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"], event)
