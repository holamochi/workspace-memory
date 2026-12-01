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
import workspace_overview as overview


ROOTS = ("AGENT", ".workspace-agent")
ARCHIVE_ROOT = ".workspace-agent-archives"
TASK = r"T-[0-9A-F]{12}"
EVENT = r"(?:[0-9a-f]{24}|[0-9a-f]{32})"
SESSION = r"[0-9a-f]{24}"
AGENT_FILES = re.compile(
    r"(?:workspace\.json|README\.md|OVERVIEW\.md|task_abstract/(?:tasks|sessions)\.json"
    r"|history-todo/status\.json|memory_index/index\.json"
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


def validate_owned_state(root):
    directory = root / ".workspace-agent"
    installer.directory_exists(directory)
    installer.directory_exists(root / "AGENT")
    plan = installer.Plan(root)
    manifest_path = directory / "install.json"
    registration = root / "AGENT/workspace.json"
    before, manifest = installer.load_manifest(plan, manifest_path, registration)
    if before is None:
        raise installer.InstallError(f"No managed workspace to archive in {root}")
    installer.check_workspace(plan, registration, manifest, fresh=False, doctor=True)
    installer.check_bundle(plan, directory, manifest["bundle"], fresh=False, doctor=True)
    known = {"install.json", *installer.BUNDLE}
    for path in directory.iterdir():
        if path.name not in known or not stat.S_ISREG(path.lstat().st_mode):
            raise installer.InstallError(f"Archive would include an unmanaged entry: {path.relative_to(root)}")
    agent = root / "AGENT"
    for path in agent.rglob("*"):
        relative = path.relative_to(agent).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            owned = AGENT_DIRECTORIES.fullmatch(relative)
        elif stat.S_ISREG(mode):
            owned = AGENT_FILES.fullmatch(relative)
            if relative == "README.md":
                owned = path.read_bytes() == installer.README.encode("utf-8")
            if relative == overview.OVERVIEW:
                owned = overview.owned(path, manifest["workspace_id"])
        else:
            owned = False
        if not owned:
            raise installer.InstallError(f"Archive would include an unmanaged entry: AGENT/{relative}")
    return manifest


def check_restore_targets(target):
    for name in ROOTS:
        if (target / name).exists() or (target / name).is_symlink():
            raise installer.InstallError(f"Restore target already exists: {target / name}")


def move_roots(source, target):
    check_restore_targets(target)
    moved = []
    try:
        for name in ROOTS:
            os.replace(source / name, target / name)
            moved.append(name)
    except BaseException:
        for name in reversed(moved):
            os.replace(target / name, source / name)
        raise


@contextmanager
def idle_runtime(root):
    current_lock = root / "AGENT/_runtime/lock"
    with (current_lock.open("rb") if current_lock.is_file() else nullcontext()) as lock:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise installer.InstallError("Workspace has a running hook. Finish the current turn and retry.") from exc
        yield


def archive(root):
    validate_owned_state(root)
    with idle_runtime(root):
        validate_owned_state(root)
        parent = root / ARCHIVE_ROOT
        if not installer.directory_exists(parent):
            parent.mkdir(mode=0o700)
        target = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-"), dir=parent))
        try:
            installer.manage(root, "uninstall", [])
            move_roots(root, target)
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
    if not all((source / directory).is_dir() for directory in ROOTS):
        raise installer.InstallError(f"Archive is incomplete: inspect its AGENT and .workspace-agent directories at {source}")
    manifest = validate_owned_state(source)
    if manifest["clients"]:
        raise installer.InstallError("Archive must contain a detached workspace")
    if dry_run:
        check_restore_targets(root)
        show({"action": "restore", "source": str(source), "target": str(root), "paths": list(ROOTS),
              "enables_hooks": False})
        return
    move_roots(source, root)
    if not any(source.iterdir()):
        source.rmdir()
    if not any(parent.iterdir()):
        parent.rmdir()
    print(f"Workspace records restored: {root / 'AGENT'}")
    print("Run init to enable client recording again.")


def show(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))


def inspect_workspace(root, limit):
    from workspace_inspect import survey
    return survey(root, history_limit=limit)


def initialize(root, args):
    path = root / "AGENT" / overview.OVERVIEW
    plan = installer.Plan(root)
    prior = plan.read(path)
    marker, manifest = installer.load_manifest(
        plan, root / ".workspace-agent/install.json", root / "AGENT/workspace.json"
    )
    if prior is not None and args.report and not args.refresh_overview:
        raise installer.InstallError("Overview already exists. Use --refresh-overview to update a generated overview.")
    if prior is not None and args.refresh_overview and (
        marker is None or not overview.owned(path, manifest["workspace_id"])
    ):
        raise installer.InstallError("Overview contains manual edits or has no matching owner; preserve it before refreshing")
    body = None
    if prior is None or args.refresh_overview:
        inspection = inspect_workspace(root, args.history_limit)
        body = overview.render(inspection, args.report)
    installer.manage(root, "init", args.clients)
    if body is not None:
        marker = diagnostics.read(root, ".workspace-agent/install.json", dict)
        overview.save(root, marker["workspace_id"], body)
        print(f"Workspace overview saved: {path}")
    else:
        print(f"Retained existing overview: {path}")


def preview_uninstall(root, archive_data):
    if archive_data:
        validate_owned_state(root)
        with idle_runtime(root):
            pass
    plan = installer.Plan(root)
    before, manifest = installer.load_manifest(
        plan, root / ".workspace-agent/install.json", root / "AGENT/workspace.json"
    )
    for client, record in manifest["clients"].items():
        installer.integrate(plan, client, manifest["workspace_id"], record, install=False)
    paths = [str(path.relative_to(root)) for path in plan.changes]
    if before is not None and manifest["clients"]:
        paths.append(".workspace-agent/install.json")
    show({
        "action": "uninstall",
        "workspace": str(root),
        "registered_clients": list(manifest["clients"]),
        "configuration_changes": sorted(set(paths)),
        "archive_paths": list(ROOTS) if archive_data else [],
    })


def main():
    parser = argparse.ArgumentParser(description="Initialize, diagnose, or retire the current workspace's AGENT records")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("inspect", "init", "doctor", "uninstall", "restore"):
        command = commands.add_parser(action)
        command.add_argument("--workspace", type=Path, default=Path.cwd())
        if action in ("inspect", "init"):
            command.add_argument("--history-limit", type=int, choices=range(0, 13), default=6)
        if action == "init":
            command.add_argument("--clients", nargs="+", choices=installer.CLIENTS, default=list(installer.CLIENTS))
            command.add_argument("--report", type=Path)
            command.add_argument("--refresh-overview", action="store_true")
        elif action == "uninstall":
            command.add_argument("--archive-data", action="store_true")
            command.add_argument("--dry-run", action="store_true")
        elif action == "restore":
            command.add_argument("archive_name")
            command.add_argument("--dry-run", action="store_true")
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
            if args.action == "uninstall" and args.archive_data:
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
