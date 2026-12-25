#!/usr/bin/env python3
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path


CLIENTS = {
    "codex": (".codex/hooks.json", "AGENTS.md", ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt")),
    "claude": (".claude/settings.json", "CLAUDE.md", ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure")),
}
DATA_DIR = ".workspace-memory"
LEGACY_DATA_DIR = "AGENT"
AGENT_DIRS = ("task", "task_abstract", "path_index", "memory_index", "memory", "history-todo")
INITIAL_DATA = {
    "task_abstract/tasks.json": [],
    "task_abstract/sessions.json": {},
    "memory_index/index.json": [],
    "history-todo/status.json": {key: [] for key in ("todo", "in_progress", "waiting", "blocked", "done")},
}
BUNDLE = ("workspace_agent.py", "install_workspace.py")
PORTABLE_ENTRY = ".codex/skills/workspace-agent/scripts/workspace_hook.py"
SCHEMA_VERSION = 1
README = """# 项目工作区

- `task/` 存放任务详情，`task_abstract/` 存放任务与会话索引。
- `path_index/` 存放任务相关路径，`memory_index/` 与 `memory/` 存放可跨会话复用的项目经验。
- `history-todo/` 存放各任务状态的待办视图。

从项目根目录运行 `python3 .workspace-agent/workspace_agent.py --workspace . --help` 查看命令。
"""
INSTRUCTIONS = """项目任务与跨会话记录见 `{directory}/README.md`。开始工作前查阅与当前请求相关的任务和记忆。将有依据、可复用的项目经验及用户纠正写入项目记忆。"""


class InstallError(Exception):
    pass


@dataclass(frozen=True)
class File:
    data: bytes
    mode: int


def directory_exists(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise InstallError(f"Expected a real directory: {path}")
    return True


def state_directory(project: Path) -> Path:
    hidden = project / DATA_DIR
    legacy = project / LEGACY_DATA_DIR
    registration = legacy / "workspace.json"
    if registration.exists() or registration.is_symlink():
        if directory_exists(hidden):
            raise InstallError(f"Both {hidden.name} and {legacy.name} exist in {project}")
        directory_exists(legacy)
        return legacy
    directory_exists(hidden)
    return hidden


def has_registration(project: Path) -> bool:
    return any((project / relative).is_file() for relative in (
        ".workspace-agent/install.json", f"{DATA_DIR}/workspace.json", f"{LEGACY_DATA_DIR}/workspace.json",
    ))


def read_file(path: Path) -> File | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise InstallError(f"Expected a regular file: {path}") from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise InstallError(f"Expected a regular file: {path}")
        return File(stream.read(), stat.S_IMODE(mode))


def replace_file(path: Path, file: File | None) -> None:
    if file is None:
        path.unlink()
        return
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(file.data)
            os.fchmod(stream.fileno(), file.mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class Plan:
    def __init__(self, project: Path):
        self.project = project
        self.new_dirs: set[Path] = set()
        self.changes: dict[Path, tuple[File | None, File | None]] = {}

    def check_dir(self, path: Path) -> bool:
        if path == self.project:
            return directory_exists(path)
        return self.check_dir(path.parent) and directory_exists(path)

    def read(self, path: Path) -> File | None:
        return read_file(path) if self.check_dir(path.parent) else None

    def mkdir(self, path: Path) -> None:
        if not self.check_dir(path):
            self.mkdir(path.parent)
            self.new_dirs.add(path)

    def set(self, path: Path, before: File | None, data: bytes | None) -> None:
        after = None if data is None else File(data, before.mode if before else 0o600)
        if before != after:
            if after is not None:
                self.mkdir(path.parent)
            self.changes[path] = (before, after)

    def apply(self, *, move: tuple[Path, Path] | None = None) -> None:
        created = []
        changed = []
        try:
            for directory in sorted(self.new_dirs, key=lambda path: (len(path.parts), path)):
                directory.mkdir()
                created.append(directory)
            for path, (before, after) in self.changes.items():
                if self.read(path) != before:
                    raise InstallError(f"File changed during installation: {path}")
                changed.append(path)
                replace_file(path, after)
            if move is not None:
                source, target = move
                if target.exists() or target.is_symlink():
                    raise InstallError(f"Migration target already exists: {target}")
                source.rename(target)
        except (OSError, InstallError, KeyboardInterrupt) as error:
            failures = []
            for path in reversed(changed):
                before, after = self.changes[path]
                try:
                    current = self.read(path)
                    if current == before:
                        continue
                    if current != after:
                        raise InstallError("file changed after write")
                    replace_file(path, before)
                except (OSError, InstallError) as rollback_error:
                    failures.append(f"{path}: {rollback_error}")
            for directory in reversed(created):
                try:
                    directory.rmdir()
                except OSError as rollback_error:
                    failures.append(f"{directory}: {rollback_error}")
            if failures:
                raise InstallError(f"{error}\nRollback incomplete:\n" + "\n".join(failures)) from error
            raise InstallError(f"{error or 'Interrupted'}. Changes rolled back.") from error


def unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON value {value!r}")


def read_json(path: Path, file: File, expected_type: type):
    try:
        value = json.loads(file.data, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as error:
        raise InstallError(f"Invalid JSON in {path}: {error}") from error
    if not isinstance(value, expected_type):
        raise InstallError(f"Expected a JSON {expected_type.__name__} in {path}")
    return value


def json_bytes(value) -> bytes:
    try:
        return (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    except ValueError as error:
        raise InstallError(f"Could not write JSON: {error}") from error


def workspace_id(value: dict, path: Path) -> str:
    identifier = value.get("workspace_id")
    try:
        version = value.get("schema_version")
        if type(version) is not int or version != SCHEMA_VERSION or str(uuid.UUID(identifier)) != identifier:
            raise ValueError
    except (ValueError, AttributeError, TypeError) as error:
        raise InstallError(f"Unrecognized workspace metadata in {path}") from error
    return identifier


def portable_command(identifier: str, client: str) -> str:
    # Only HOME expands in the shell. The UUID and client come from validated registration metadata.
    return f'/usr/bin/env python3 -I -S -B "$HOME/{PORTABLE_ENTRY}" {client} {identifier}'


def command_parts(command: str, client: str) -> list[str]:
    try:
        parts = shlex.split(command)
        if len(parts) == 6 and Path(parts[0]).is_absolute() and Path(parts[3]).is_absolute():
            if parts[1:] == [str(Path(parts[3]) / ".workspace-agent/workspace_agent.py"),
                            "--workspace", parts[3], "hook", client] and command == shlex.join(parts):
                return parts
    except (ValueError, AttributeError, TypeError):
        pass
    raise InstallError(f"Invalid ownership metadata for {client} hook command")


def load_manifest(plan: Plan, path: Path, registration: Path) -> tuple[File | None, dict]:
    before = plan.read(path)
    workspace_file = plan.read(registration)
    if before is None:
        if workspace_file is not None or plan.check_dir(path.parent) or plan.check_dir(registration.parent):
            raise InstallError(f"Existing workspace data has no recognized installer manifest: {path}")
        return None, {"schema_version": SCHEMA_VERSION, "workspace_id": str(uuid.uuid4()), "bundle": {}, "clients": {}}

    manifest = read_json(path, before, dict)
    identifier = workspace_id(manifest, path)
    if workspace_file is None:
        raise InstallError(f"Missing workspace registration: {registration}")
    if identifier != workspace_id(read_json(registration, workspace_file, dict), registration):
        raise InstallError(f"Workspace registration does not match {path}")
    bundle = manifest.get("bundle")
    clients = manifest.get("clients")
    if not isinstance(bundle, dict) or set(bundle) != set(BUNDLE) or not isinstance(clients, dict):
        raise InstallError(f"Invalid manifest in {path}")
    for client, record in clients.items():
        if client not in CLIENTS or not isinstance(record, dict) or not isinstance(record.get("command"), str):
            raise InstallError(f"Invalid client ownership metadata in {path}")
        if record["command"] != portable_command(identifier, client):
            command_parts(record["command"], client)
        for flag in ("created_settings", "created_hooks", "created_instructions", "added_separator"):
            if not isinstance(record.get(flag), bool):
                raise InstallError(f"Invalid {client} ownership flag {flag} in {path}")
        events = record.get("created_events")
        if not isinstance(events, list) or any(event not in CLIENTS[client][2] for event in events):
            raise InstallError(f"Invalid created events for {client} in {path}")
    return before, manifest


def check_workspace(plan: Plan, registration: Path, manifest: dict, fresh: bool, doctor: bool) -> None:
    if fresh:
        identity = {key: manifest[key] for key in ("schema_version", "workspace_id")}
        plan.set(registration, None, json_bytes(identity))
    for name in AGENT_DIRS:
        directory = registration.parent / name
        if doctor and not plan.check_dir(directory):
            raise InstallError(f"Missing workspace directory: {directory}")
        plan.mkdir(directory)
    readme = registration.parent / "README.md"
    if plan.read(readme) is None:
        if doctor:
            raise InstallError(f"Missing workspace guide: {readme}")
        plan.set(readme, None, README.encode("utf-8"))
    for name, initial in INITIAL_DATA.items():
        path = registration.parent / name
        before = plan.read(path)
        if fresh and before is None:
            plan.set(path, None, json_bytes(initial))
        elif fresh or before is None:
            raise InstallError(f"Unexpected preexisting or missing workspace record: {path}")
        else:
            value = read_json(path, before, type(initial))
            if name == "history-todo/status.json" and any(not isinstance(value.get(key), list) for key in initial):
                raise InstallError(f"Invalid task status lists in {path}")


def check_bundle(plan: Plan, directory: Path, bundle: dict, fresh: bool, doctor: bool) -> None:
    for name in BUNDLE:
        path = directory / name
        before = plan.read(path)
        if not fresh and (before is None or hashlib.sha256(before.data).hexdigest() != bundle[name]):
            raise InstallError(f"Installed bundle file is missing or changed: {path}")
        if not doctor:
            data = Path(__file__).resolve().with_name(name).read_bytes()
            plan.set(path, before, data)
            bundle[name] = hashlib.sha256(data).hexdigest()


def update_settings(plan: Plan, path: Path, client: str, record: dict, old_command: str | None, install: bool) -> None:
    before = plan.read(path)
    config = {} if before is None else read_json(path, before, dict)
    if install and client == "codex" and config.keys() - {"description", "hooks"}:
        raise InstallError(f"Unsupported Codex hook fields in {path}; expected description and hooks")
    if install and client == "claude" and config.get("disableAllHooks") is True:
        raise InstallError(f"Hooks are disabled in {path}")
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        raise InstallError(f"Expected a hook events object in {path}")
    if install:
        record["created_settings"] |= before is None
        record["created_hooks"] |= "hooks" not in config
    changed = False
    for event in CLIENTS[client][2]:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise InstallError(f"Expected a list for {event} in {path}")
        owned = []
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise InstallError(f"Invalid {event} hook group in {path}")
            for index, hook in enumerate(group["hooks"]):
                if not isinstance(hook, dict) or not isinstance(hook.get("type"), str):
                    raise InstallError(f"Invalid {event} hook in {path}")
                if hook["type"] != "command":
                    continue
                command = hook.get("command")
                if not isinstance(command, str):
                    raise InstallError(f"Invalid command for {event} in {path}")
                if command == old_command:
                    owned.append((group_index, index))
                elif install and command == record["command"]:
                    raise InstallError(f"Unowned Workspace Agent hook conflicts with {event} in {path}")
        if len(owned) > 1:
            raise InstallError(f"Multiple matching Workspace Agent hooks for {event} in {path}")
        if install and owned:
            group_index, index = owned[0]
            if old_command != record["command"]:
                groups[group_index]["hooks"][index]["command"] = record["command"]
                changed = True
        elif install:
            if event not in hooks and event not in record["created_events"]:
                record["created_events"].append(event)
            entry = {"type": "command", "command": record["command"]}
            if event == "Interrupt":
                entry["timeout"] = 3
            hooks.setdefault(event, []).append({"hooks": [entry]})
            changed = True
        elif owned:
            group_index, index = owned[0]
            group = groups[group_index]
            del group["hooks"][index]
            if not group["hooks"] and set(group) == {"hooks"}:
                del groups[group_index]
            if not groups and event in record["created_events"]:
                del hooks[event]
            changed = True
    if changed:
        if hooks or not record["created_hooks"]:
            config["hooks"] = hooks
        else:
            config.pop("hooks", None)
        data = None if not config and record["created_settings"] else json_bytes(config)
        plan.set(path, before, data)


def update_instructions(
    plan: Plan, path: Path, identifier: str, record: dict, owned: bool, install: bool,
    data_directory: str, *, moving_from: str | None = None,
) -> None:
    before = plan.read(path)
    data = before.data if before else b""
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    start = f"<!-- workspace-agent:start {identifier} -->".encode()
    end = f"<!-- workspace-agent:end {identifier} -->".encode()
    lines = data.splitlines(keepends=True)
    markers = [(index, line.rstrip(b"\r\n")) for index, line in enumerate(lines) if b"<!-- workspace-agent:" in line]
    generated = INSTRUCTIONS.format(directory=data_directory).encode("utf-8")
    if markers:
        if not owned or [marker for _, marker in markers] != [start, end]:
            raise InstallError(f"Conflicting Workspace Agent markers in {path}")
        if not install or moving_from is not None:
            start_line, end_line = (index for index, _ in markers)
            body = b"".join(lines[start_line + 1:end_line])
            expected = INSTRUCTIONS.format(directory=moving_from or data_directory).encode("utf-8")
            if body not in {expected + b"\n", expected + b"\r\n"}:
                raise InstallError(f"Workspace Agent section was edited in {path}; move custom instructions outside its markers")
            prefix = b"".join(lines[:start_line])
            suffix = b"".join(lines[end_line + 1:])
            if moving_from is not None:
                body_newline = body[len(expected):]
                remaining = prefix + lines[start_line] + generated + body_newline + lines[end_line] + suffix
                plan.set(path, before, remaining)
            else:
                if record["added_separator"] and not suffix and prefix.endswith(newline):
                    prefix = prefix[:-len(newline)]
                remaining = prefix + suffix
                plan.set(path, before, remaining if remaining or not record["created_instructions"] else None)
    elif install:
        if moving_from is not None:
            raise InstallError(f"Missing Workspace Agent section in {path}; run init to repair it first")
        record["created_instructions"] = before is None
        record["added_separator"] = bool(data and not data.endswith((b"\n", b"\r")))
        block = newline.join((start, generated, end, b""))
        plan.set(path, before, data + (newline if record["added_separator"] else b"") + block)


def hook_command(project: Path, client: str, identifier: str, old: str | None, mode: str | None) -> str:
    portable = portable_command(identifier, client)
    if mode == "portable" or (mode is None and old == portable):
        entry = Path.home() / PORTABLE_ENTRY
        if not entry.is_file() or not os.access(entry, os.R_OK):
            raise InstallError(f"Install the portable Workspace Agent hook on this device: {entry}")
        if not shutil.which("python3"):
            raise InstallError("Portable hooks require python3 on PATH")
        return portable
    python = sys.executable
    if old and old != portable:
        parts = command_parts(old, client)
        if parts[3] == str(project) and Path(parts[0]).is_file() and os.access(parts[0], os.X_OK):
            python = parts[0]
    return shlex.join((python, str(project / ".workspace-agent/workspace_agent.py"),
                       "--workspace", str(project), "hook", client))


def integrate(plan: Plan, client: str, identifier: str, record: dict, install: bool, data_directory: str,
              *, hook_mode: str | None = None) -> None:
    settings, instructions, _ = CLIENTS[client]
    old_command = record.get("command")
    if install:
        record["command"] = hook_command(plan.project, client, identifier, old_command, hook_mode)
        for flag in ("created_settings", "created_hooks", "created_instructions", "added_separator"):
            record.setdefault(flag, False)
        record.setdefault("created_events", [])
    update_settings(plan, plan.project / settings, client, record, old_command, install)
    update_instructions(plan, plan.project / instructions, identifier, record, old_command is not None,
                        install, data_directory)


def manage(project: Path, action: str, requested_clients: list[str] | None, *, hook_mode: str | None = None) -> None:
    plan = Plan(project)
    agent = state_directory(project)
    registration = agent / "workspace.json"
    manifest_path = project / ".workspace-agent/install.json"
    before, manifest = load_manifest(plan, manifest_path, registration)
    clients = manifest["clients"]
    identifier = manifest["workspace_id"]
    if action == "uninstall":
        if not clients:
            print(f"No client integrations to remove in {project}")
            return
        for client, record in clients.items():
            integrate(plan, client, identifier, record, False, agent.name)
        clients.clear()
        plan.set(manifest_path, before, json_bytes(manifest))
        plan.apply()
        print(f"Removed client integrations in {project}. Project records and runtime files retained.")
        return

    doctor = action == "doctor"
    if doctor and before is None:
        raise InstallError(f"Workspace Agent is not initialized in {project}")
    check_workspace(plan, registration, manifest, fresh=before is None, doctor=doctor)
    check_bundle(plan, manifest_path.parent, manifest["bundle"], fresh=before is None, doctor=doctor)
    shared = {name for name, row in clients.items() if row["command"] == portable_command(identifier, name)}
    if requested_clients is None:
        requested_clients = list(clients) if clients and (hook_mode or shared) else list(CLIENTS)
    if shared and shared == clients.keys() and hook_mode is None:
        hook_mode = "portable"
    for client in dict.fromkeys(clients if doctor else requested_clients):
        integrate(plan, client, identifier, clients.setdefault(client, {}), True, agent.name, hook_mode=hook_mode)
    if doctor:
        if plan.changes:
            drift = ", ".join(str(path.relative_to(project)) for path in plan.changes)
            raise InstallError(f"Client configuration needs init repair: {drift}")
        print(f"Workspace files and installed client configuration verified in {project}")
        for client in CLIENTS:
            print(f"  {client}: {'configured' if client in clients else 'not installed'}")
        if clients:
            print("Verify hook execution in a project session after completing the client's trust flow.")
    else:
        plan.set(manifest_path, before, json_bytes(manifest))
        plan.apply()
        print(f"Initialized {project} for {', '.join(clients)}")
        print("Open the project in the client and review applicable project and hook trust prompts.")


def add_hook_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--clients", nargs="+", choices=CLIENTS)
    command.add_argument("--hook-mode", choices=("local", "portable"),
                         help="Portable hooks use the skill in each user's home. Existing hooks keep their mode by default.")


def main() -> int:
    import fcntl

    parser = argparse.ArgumentParser(description="Manage project-local Workspace Agent integration")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "doctor", "uninstall"):
        command = commands.add_parser(action)
        command.add_argument("project", type=Path)
        if action == "init":
            add_hook_options(command)
    args = parser.parse_args()
    try:
        target = args.project.expanduser().absolute()
        if not directory_exists(target):
            raise InstallError(f"Project directory must already exist: {target}")
        project = target.resolve()
        if project in (Path(project.anchor), Path.home().resolve()):
            raise InstallError(f"Use a project directory instead of {project}")
        descriptor = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            manage(project, args.action, getattr(args, "clients", []), hook_mode=getattr(args, "hook_mode", None))
        finally:
            os.close(descriptor)
    except (InstallError, OSError, UnicodeError) as error:
        print(f"Workspace Agent: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
