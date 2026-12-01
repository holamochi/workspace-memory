#!/usr/bin/env python3
"""Locate workspace records and optionally read context for one request."""

import argparse
from contextlib import contextmanager
from itertools import islice
import json
import os
from pathlib import Path
import re
import stat
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import install_workspace as installer
from workspace_agent import MAX_CONTEXT_BYTES, MAX_MEMORY_CONTENT_BYTES, Workspace, clip
from workspace_diagnostics import ARCHIVE_NAME


RUNTIME = ".workspace-agent"
ARCHIVES = ".workspace-agent-archives"
MANIFEST = Path(RUNTIME, "install.json")
MAX_METADATA_BYTES = 16 * 1024
MAX_DETAIL_BYTES = 64 * 1024
LOOKUP_INDEXES = {
    Path("task_abstract/tasks.json"), Path("memory_index/index.json"), Path("history-todo/to-verify.json"),
}
ERRORS = (installer.InstallError, OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)


def metadata(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def entry(path):
    result = metadata(path)
    if result is None:
        return None
    if getattr(result, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise installer.InstallError(f"Expected a regular workspace entry: {path}")
    return result.st_mode


def directory(path):
    mode = entry(path)
    if mode is None:
        return False
    if not stat.S_ISDIR(mode):
        raise installer.InstallError(f"Expected a real directory: {path}")
    return True


def regular(path, root):
    for parent in reversed(path.relative_to(root).parents):
        if not directory(root / parent):
            return False
    mode = entry(path)
    if mode is None:
        return False
    if not stat.S_ISREG(mode):
        raise installer.InstallError(f"Expected a regular file: {path}")
    return True


@contextmanager
def open_record(path, root):
    if not regular(path, root):
        raise installer.InstallError(f"Missing workspace record: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise installer.InstallError(f"Expected a regular file: {path}")
        yield stream


def record_json(path, root, expected, limit):
    with open_record(path, root) as stream:
        data = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise installer.InstallError(f"Workspace record exceeds the startup read limit of {limit} bytes: {path}")
    return installer.read_json(path, installer.File(data, 0), expected)


def legacy_present(root):
    legacy = root / installer.LEGACY_DATA_DIR
    if legacy.is_symlink() or not legacy.is_dir():
        return False
    return (legacy / "workspace.json").exists() or (legacy / "workspace.json").is_symlink() or (
        (legacy / "task_abstract").is_dir() and (legacy / "memory_index").is_dir()
    )


def registration(root):
    has_current = directory(root / installer.DATA_DIR)
    has_legacy = legacy_present(root)
    if has_current and has_legacy:
        raise installer.InstallError(f"Found both workspace data layouts in {root}")
    data = root / (installer.LEGACY_DATA_DIR if has_legacy else installer.DATA_DIR)
    version_path = data / "workspace.json"
    manifest_path = root / MANIFEST
    manifest = record_json(manifest_path, root, dict, MAX_METADATA_BYTES)
    version = record_json(version_path, root, dict, MAX_METADATA_BYTES)
    if installer.workspace_id(manifest, manifest_path) != installer.workspace_id(version, version_path):
        raise installer.InstallError(f"Workspace registration does not match {manifest_path}")
    clients = manifest.get("clients")
    bundle = manifest.get("bundle")
    if not isinstance(clients, dict) or clients.keys() - installer.CLIENTS.keys() or any(
        not isinstance(value, dict) or not isinstance(value.get("command"), str) or not value["command"].strip()
        for value in clients.values()
    ):
        raise installer.InstallError(f"Invalid client configuration in {manifest_path}")
    if not isinstance(bundle, dict) or bundle.keys() != set(installer.BUNDLE) or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in bundle.values()
    ):
        raise installer.InstallError(f"Invalid bundle metadata in {manifest_path}")
    return data, version["workspace_id"], list(clients)


def verify_archive(root):
    archive_root = root / ARCHIVES
    if not directory(archive_root):
        raise installer.InstallError(f"Missing archive directory: {archive_root}")
    with os.scandir(archive_root) as entries:
        for item in islice(entries, 64):
            if ARCHIVE_NAME.fullmatch(item.name):
                child = Path(item.path)
                if directory(child) and not registration(child)[2]:
                    return
    raise installer.InstallError(f"No detached workspace archive found in {archive_root}")


class StartupContext(Workspace):
    def __init__(self, root, data, workspace_id):
        self.root = root
        self.agent = data
        self.workspace_id = workspace_id

    def read_context_json(self, path, expected):
        limit = None if path.relative_to(self.agent) in LOOKUP_INDEXES else MAX_DETAIL_BYTES
        return record_json(path, self.root, expected, limit)

    def read_memory_preview(self, path):
        with open_record(path, self.root) as stream:
            return stream.read(MAX_MEMORY_CONTENT_BYTES)


def locate(start):
    home = Path.home().resolve()
    for parent in (start, *start.parents):
        if parent in (home, Path(parent.anchor)):
            break
        if any(metadata(parent / name) is not None for name in (installer.DATA_DIR, RUNTIME, ARCHIVES)) or legacy_present(parent):
            return parent
        if (parent / ".git").exists() or (parent / ".git").is_symlink():
            return parent
    return start


def probe(workspace, query):
    start = workspace.expanduser().resolve(strict=True)
    if not start.is_dir():
        raise ValueError(f"Workspace must be a directory: {start}")
    result = {"workspace": str(start), "status": "excluded"}
    if start in (Path.home().resolve(), Path(start.anchor)):
        return result

    try:
        root = locate(start)
        result["workspace"] = str(root)
        if entry(root / installer.DATA_DIR) is None and entry(root / RUNTIME) is None and not legacy_present(root):
            if entry(root / ARCHIVES) is None:
                return {**result, "status": "missing"}
            verify_archive(root)
            return {**result, "status": "disabled", "reason": "archived"}

        data, workspace_id, clients = registration(root)
        result.update(data_directory=data.name, clients=clients)
        if not clients:
            return {**result, "status": "disabled", "reason": "detached"}

        for relative in ("task_abstract/tasks.json", "memory_index/index.json"):
            if not regular(data / relative, root):
                raise installer.InstallError(f"Missing workspace lookup index: {data / relative}")
        relative = Path(data.name, "OVERVIEW.md")
        if regular(root / relative, root):
            result["overview"] = relative.as_posix()
        result["status"] = "available"
        if query:
            store = StartupContext(root, data, workspace_id)
            found = store.context(clip(query, 1200))
            result["context"] = clip(found["context"], MAX_CONTEXT_BYTES)
            result["task_id"] = found["task_id"]
            if result["task_id"]:
                result["source"] = store.task_file(result["task_id"]).relative_to(root).as_posix()
        return result
    except ERRORS as exc:
        return {**result, "status": "damaged", "detail": str(exc)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--query", help="A task ID, title, or short keywords for read-only context")
    args = parser.parse_args()
    try:
        result = probe(args.workspace, args.query)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Workspace Agent: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
