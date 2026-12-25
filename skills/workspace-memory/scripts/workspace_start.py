#!/usr/bin/env python3
"""Locate workspace records and optionally read context for one request."""

import argparse
from itertools import islice
import json
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import install_workspace as installer
from workspace_agent import MAX_CONTEXT_BYTES, MAX_MEMORY_CONTENT_BYTES, Workspace, clip
from workspace_diagnostics import ARCHIVE_NAME
from workspace_records import (
    ARCHIVE_DIR,
    LOOKUP_INDEXES,
    MAX_DETAIL_BYTES,
    check_lookup_indexes,
    has_workspace_entries,
    open_record,
    read_record_json,
    read_registration,
    real_directory,
    regular_record,
)


UNBOUNDED_INDEXES = (*LOOKUP_INDEXES, Path("history-todo/to-verify.json"))
ERRORS = (installer.InstallError, OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)


def verify_archive(root):
    archive_root = root / ARCHIVE_DIR
    if not real_directory(archive_root):
        raise installer.InstallError(f"Missing archive directory: {archive_root}")
    with os.scandir(archive_root) as entries:
        for item in islice(entries, 64):
            if ARCHIVE_NAME.fullmatch(item.name):
                child = Path(item.path)
                if real_directory(child) and not read_registration(child)[1]["clients"]:
                    return
    raise installer.InstallError(f"No detached workspace archive found in {archive_root}")


class StartupContext(Workspace):
    def __init__(self, root, data, workspace_id):
        self.root = root
        self.agent = data
        self.workspace_id = workspace_id

    def read_context_json(self, path, expected):
        limit = None if path.relative_to(self.agent) in UNBOUNDED_INDEXES else MAX_DETAIL_BYTES
        return read_record_json(path, self.root, expected, limit)

    def read_memory_preview(self, path):
        with open_record(path, self.root) as stream:
            return stream.read(MAX_MEMORY_CONTENT_BYTES)


def locate(start):
    home = Path.home().resolve()
    for parent in (start, *start.parents):
        if parent in (home, Path(parent.anchor)):
            break
        if has_workspace_entries(parent, include_archives=True):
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
        if not has_workspace_entries(root):
            if not real_directory(root / ARCHIVE_DIR):
                return {**result, "status": "missing"}
            verify_archive(root)
            return {**result, "status": "disabled", "reason": "archived"}

        data, manifest = read_registration(root)
        clients = list(manifest["clients"])
        result.update(data_directory=data.name, clients=clients)
        if not clients:
            return {**result, "status": "disabled", "reason": "detached"}

        check_lookup_indexes(data, root)
        relative = Path(data.name, "OVERVIEW.md")
        if regular_record(root / relative, root):
            result["overview"] = relative.as_posix()
        result["status"] = "available"
        store = StartupContext(root, data, manifest["workspace_id"])
        if os.name == "posix":
            result["record"] = store.recording_guidance()
        if query:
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
