import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile

import install_workspace as installer
import workspace_diagnostics as diagnostics
import workspace_history as history
import workspace_overview as overview
from workspace_agent import Workspace


ARCHIVE_ROOT = ".workspace-agent-archives"
TASK = r"T-[0-9A-F]{12}"
EVENT = r"(?:[0-9a-f]{24}|[0-9a-f]{32})"
SESSION = r"[0-9a-f]{24}"
AGENT_FILES = re.compile(
    r"(?:workspace\.json|README\.md|OVERVIEW\.md|task_abstract/(?:tasks|sessions)\.json"
    r"|history-todo/(?:status|to-verify)\.json|memory_index/index\.json"
    r"|path_index/P-[0-9A-F]{12}\.json|memory_index/M-[0-9A-F]{12}\.json|memory/M-[0-9A-F]{12}\.md"
    rf"|task/{TASK}/(?:state\.json|sessions/{SESSION}/\d{{8}}\.json)"
    rf"|_journal/\d{{16}}-{EVENT}\.json"
    rf"|_runtime/(?:checkpoint\.json|hooks\.jsonl|lock|turns/{EVENT}\.json"
    rf"|(?:sessions|turn_refs|selections)/{SESSION}\.json))"
)
AGENT_DIRECTORIES = re.compile(
    rf"(?:{'|'.join(installer.AGENT_DIRS)}|task/{TASK}(?:/sessions(?:/{SESSION})?)?"
    r"|_journal|_runtime(?:/(?:turns|sessions|turn_refs|selections))?)"
)


def validate_owned_state(root, agent, *, archiving=True):
    directory = root / ".workspace-agent"
    installer.directory_exists(directory)
    installer.directory_exists(agent)
    plan = installer.Plan(root)
    manifest_path = directory / "install.json"
    registration = agent / "workspace.json"
    before, manifest = installer.load_manifest(plan, manifest_path, registration)
    if before is None:
        raise installer.InstallError(f"No managed workspace records in {root}")
    installer.check_workspace(plan, registration, manifest, fresh=False, doctor=True)
    installer.check_bundle(plan, directory, manifest["bundle"], fresh=False, doctor=True)
    known = {"install.json", *installer.BUNDLE}
    for path in directory.iterdir():
        if path.name not in known or not stat.S_ISREG(path.lstat().st_mode):
            raise installer.InstallError(f"Unmanaged entry in workspace runtime: {path.relative_to(root)}")
    for path in agent.rglob("*"):
        relative = path.relative_to(agent).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            owned = AGENT_DIRECTORIES.fullmatch(relative)
        elif stat.S_ISREG(mode):
            owned = AGENT_FILES.fullmatch(relative)
            if archiving and relative == "README.md":
                owned = path.read_bytes() == installer.README.encode("utf-8")
            if archiving and relative == overview.OVERVIEW:
                owned = overview.owned(path, manifest["workspace_id"])
        else:
            owned = False
        if not owned:
            raise installer.InstallError(f"Unmanaged entry in workspace records: {path.relative_to(root)}")
    return manifest


def check_restore_targets(target, roots):
    for name in roots:
        if (target / name).exists() or (target / name).is_symlink():
            raise installer.InstallError(f"Restore target already exists: {target / name}")


def move_roots(source, target, roots):
    check_restore_targets(target, roots)
    moved = []
    try:
        for name in roots:
            os.replace(source / name, target / name)
            moved.append(name)
    except BaseException:
        for name in reversed(moved):
            os.replace(target / name, source / name)
        raise


@contextmanager
def idle_runtime(agent):
    current_lock = agent / "_runtime/lock"
    with (current_lock.open("rb") if current_lock.is_file() else nullcontext()) as lock:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise installer.InstallError("Workspace has a running hook. Finish the current turn and retry.") from exc
        yield


def archive(root):
    agent = installer.state_directory(root)
    roots = (agent.name, ".workspace-agent")
    validate_owned_state(root, agent)
    with idle_runtime(agent):
        validate_owned_state(root, agent)
        parent = root / ARCHIVE_ROOT
        if not installer.directory_exists(parent):
            parent.mkdir(mode=0o700)
        target = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-"), dir=parent))
        try:
            installer.manage(root, "uninstall", [])
            move_roots(root, target, roots)
        except BaseException:
            if not any(target.iterdir()):
                target.rmdir()
            raise
    print(f"Workspace records archived: {target}")
    print(f"Restore with: restore {target.name}")


def restore(root, name, dry_run=False):
    if not diagnostics.ARCHIVE_NAME.fullmatch(name):
        raise installer.InstallError("Provide the archive directory name printed by uninstall")
    parent = root / ARCHIVE_ROOT
    if not installer.directory_exists(parent):
        raise installer.InstallError(f"No managed archives in {root}")
    source = parent / name
    if not installer.directory_exists(source):
        raise installer.InstallError(f"Archive not found: {name}")
    agent = installer.state_directory(source)
    roots = (agent.name, ".workspace-agent")
    if not all(installer.directory_exists(source / directory) for directory in roots):
        raise installer.InstallError(f"Archive is incomplete: inspect its data and runtime directories at {source}")
    manifest = validate_owned_state(source, agent)
    if manifest["clients"]:
        raise installer.InstallError("Archive must contain a detached workspace")
    check_restore_targets(root, tuple(dict.fromkeys((*roots, installer.state_directory(root).name))))
    if dry_run:
        show({"action": "restore", "source": str(source), "target": str(root), "paths": list(roots),
              "enables_hooks": False})
        return
    move_roots(source, root, roots)
    if not any(source.iterdir()):
        source.rmdir()
    if not any(parent.iterdir()):
        parent.rmdir()
    print(f"Workspace records restored: {root / agent.name}")
    print("Run init to enable client recording again.")


def rebase_indexes(plan, source, target):
    for name, kind in (("tasks.json", list), ("sessions.json", dict)):
        path = source / "task_abstract" / name
        before = plan.read(path)
        view = installer.read_json(path, before, kind)
        if kind is list:
            rows = view
        else:
            rows = []
            for session in view.values():
                if not isinstance(session, dict) or not isinstance(session.get("entries"), list):
                    raise installer.InstallError(f"Invalid session entries in {path}")
                rows.extend(session["entries"])
        for row in rows:
            value = row.get("path") if isinstance(row, dict) else None
            prefix, _, relative = value.partition("/") if isinstance(value, str) else ("", "", "")
            if prefix not in (source.name, target.name) or not relative.startswith("task/") or not AGENT_FILES.fullmatch(relative):
                raise installer.InstallError(f"Invalid generated task path in {path}")
            row["path"] = f"{target.name}/{relative}"
        plan.set(path, before, installer.json_bytes(view))


def migrate(root, rollback, dry_run):
    source = installer.state_directory(root)
    target = root / (installer.LEGACY_DATA_DIR if rollback else installer.DATA_DIR)
    manifest = validate_owned_state(root, source, archiving=False)
    if source == target:
        show({"action": "migrate", "state": "already_current", "data_directory": source.name})
        return
    if target.exists() or target.is_symlink():
        raise installer.InstallError(f"Migration target already exists: {target}")
    with idle_runtime(source):
        if diagnostics.journal(root, source)["state"] == "inconsistent":
            raise installer.InstallError("Workspace task journal is inconsistent; run doctor before migrating")
        plan = installer.Plan(root)
        identifier = manifest["workspace_id"]
        for client, record in manifest["clients"].items():
            instructions = root / installer.CLIENTS[client][1]
            installer.update_instructions(plan, instructions, identifier, record, True, True, target.name,
                                          moving_from=source.name)
        rebase_indexes(plan, source, target)
        runtime = root / ".workspace-agent"
        installer.check_bundle(plan, runtime, manifest["bundle"], fresh=False, doctor=False)
        marker = runtime / "install.json"
        plan.set(marker, plan.read(marker), installer.json_bytes(manifest))
        if not dry_run:
            plan.apply(move=(source, target))
        show({
            "action": "migrate", "state": "preview" if dry_run else "migrated",
            "source": str(source), "target": str(target), "workspace_id": identifier,
            "updated_files": [path.relative_to(root).as_posix() for path in plan.changes],
        })


def show(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))


def inspect_workspace(root, limit):
    from workspace_inspect import survey
    return survey(root, history_limit=limit)


def initialize(root, args):
    agent = installer.state_directory(root)
    path = agent / overview.OVERVIEW
    plan = installer.Plan(root)
    prior = plan.read(path)
    marker, manifest = installer.load_manifest(
        plan, root / ".workspace-agent/install.json", agent / "workspace.json"
    )
    if prior is not None and args.refresh_overview and (
        marker is None or not overview.owned(path, manifest["workspace_id"])
    ):
        raise installer.InstallError("Overview contains manual edits or has no matching owner; preserve it before refreshing")
    body = None
    tasks = []
    if prior is None or args.refresh_overview or args.report is not None:
        inspection = inspect_workspace(root, args.history_limit)
        report = overview.parse_report(args.report, inspection)
        tasks = history.prepare(root, report)
        if tasks and diagnostics.journal(root, agent)["state"] == "inconsistent":
            raise installer.InstallError("Workspace task journal is inconsistent; run doctor before importing history")
        if prior is None or args.refresh_overview:
            body = overview.render(inspection, report)
    installer.manage(root, "init", args.clients, hook_mode=args.hook_mode)
    if tasks:
        print("Historical task import: " + json.dumps(history.apply(root, tasks), ensure_ascii=False))
    if body is not None:
        marker = diagnostics.read(root, ".workspace-agent/install.json", dict)
        overview.save(root, path, marker["workspace_id"], body)
        print(f"Workspace overview saved: {path}")
    else:
        print(f"Retained existing overview text: {path}")
    # This command already holds the exclusive project lock.
    Workspace(root).project_overview()


def preview_uninstall(root, archive_data):
    agent = installer.state_directory(root)
    if archive_data:
        validate_owned_state(root, agent)
        with idle_runtime(agent):
            pass
    plan = installer.Plan(root)
    before, manifest = installer.load_manifest(
        plan, root / ".workspace-agent/install.json", agent / "workspace.json"
    )
    for client, record in manifest["clients"].items():
        installer.integrate(plan, client, manifest["workspace_id"], record, False, agent.name)
    paths = [str(path.relative_to(root)) for path in plan.changes]
    if before is not None and manifest["clients"]:
        paths.append(".workspace-agent/install.json")
    show({
        "action": "uninstall",
        "workspace": str(root),
        "registered_clients": list(manifest["clients"]),
        "configuration_changes": sorted(set(paths)),
        "archive_paths": [agent.name, ".workspace-agent"] if archive_data else [],
    })


def main():
    parser = argparse.ArgumentParser(description="Initialize, diagnose, migrate, or retire workspace records")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("inspect", "init", "doctor", "migrate", "uninstall", "restore"):
        command = commands.add_parser(action)
        command.add_argument("--workspace", type=Path, default=Path.cwd())
        if action in ("inspect", "init"):
            command.add_argument("--history-limit", type=int, choices=range(0, 13), default=6)
        if action == "init":
            installer.add_hook_options(command)
            command.add_argument("--report", type=Path)
            command.add_argument("--refresh-overview", action="store_true")
        elif action == "uninstall":
            command.add_argument("--archive-data", action="store_true")
            command.add_argument("--dry-run", action="store_true")
        elif action == "restore":
            command.add_argument("archive_name")
            command.add_argument("--dry-run", action="store_true")
        elif action == "migrate":
            command.add_argument("--dry-run", action="store_true")
            command.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    try:
        target = args.workspace.expanduser().absolute()
        if not installer.directory_exists(target):
            raise installer.InstallError(f"Workspace directory must exist: {target}")
        root = target.resolve()
        if root in (Path(root.anchor), Path.home().resolve()):
            raise installer.InstallError(f"Use a project directory instead of {root}")
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            mode = fcntl.LOCK_EX
            if args.action == "migrate" or (args.action == "uninstall" and args.archive_data):
                mode |= fcntl.LOCK_NB
            try:
                fcntl.flock(fd, mode)
            except BlockingIOError as exc:
                raise installer.InstallError("Workspace is busy. Finish the current turn or management command and retry.") from exc
            if args.action == "inspect":
                show(inspect_workspace(root, args.history_limit))
            elif args.action == "init":
                initialize(root, args)
            elif args.action == "doctor":
                result = diagnostics.diagnose(root)
                show(result)
                return 1 if result["status"] == "needs_attention" else 0
            elif args.action == "restore":
                restore(root, args.archive_name, args.dry_run)
            elif args.action == "migrate":
                migrate(root, args.rollback, args.dry_run)
            elif args.action == "uninstall" and args.dry_run:
                preview_uninstall(root, args.archive_data)
            elif args.action == "uninstall" and args.archive_data:
                archive(root)
            else:
                installer.manage(root, args.action, getattr(args, "clients", []))
        finally:
            os.close(fd)
    except (installer.InstallError, OSError, UnicodeError, ValueError) as exc:
        parser.exit(1, f"Workspace Agent: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
