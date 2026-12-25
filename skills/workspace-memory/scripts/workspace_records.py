"""Read and validate workspace records without using the project runtime lock."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat

import install_workspace as installer


RUNTIME_DIR = ".workspace-agent"
ARCHIVE_DIR = ".workspace-agent-archives"
MANIFEST = Path(RUNTIME_DIR, "install.json")
MAX_METADATA_BYTES = 16 * 1024
MAX_DETAIL_BYTES = 64 * 1024
LOOKUP_INDEXES = (Path("task_abstract/tasks.json"), Path("memory_index/index.json"))


def _entry(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _is_reparse_point(info) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _entry_mode(path: Path) -> int | None:
    info = _entry(path)
    if info is None:
        return None
    if _is_reparse_point(info):
        raise installer.InstallError(f"Unsupported reparse point: {path}")
    return info.st_mode


def real_directory(path: Path) -> bool:
    mode = _entry_mode(path)
    if mode is None:
        return False
    if not stat.S_ISDIR(mode):
        raise installer.InstallError(f"Expected a real directory: {path}")
    return True


def regular_record(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise installer.InstallError(f"Path escapes workspace boundary: {path}") from exc
    if ".." in relative.parts:
        raise installer.InstallError(f"Path traversal rejected: {path}")
    for parent in reversed(relative.parents):
        if not real_directory(root / parent):
            return False
    mode = _entry_mode(path)
    if mode is None:
        return False
    if not stat.S_ISREG(mode):
        raise installer.InstallError(f"Expected a regular file: {path}")
    return True


@contextmanager
def open_record(path: Path, root: Path):
    if not regular_record(path, root):
        raise FileNotFoundError(f"Missing workspace record: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise installer.InstallError(f"Expected a regular file: {path}")
            yield stream
    finally:
        if fd >= 0:
            os.close(fd)


def read_record_json(path: Path, root: Path, expected: type, limit: int | None):
    with open_record(path, root) as stream:
        data = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise installer.InstallError(f"Workspace record exceeds the read limit of {limit} bytes: {path}")
    return installer.read_json(path, installer.File(data, 0), expected)


def _legacy_present(root: Path) -> bool:
    legacy = root / installer.LEGACY_DATA_DIR
    info = _entry(legacy)
    if info is None:
        return False
    # A linked layout is a project boundary, but its target cannot establish registration.
    if stat.S_ISLNK(info.st_mode) or _is_reparse_point(info):
        return True
    return stat.S_ISDIR(info.st_mode) and (
        _entry(legacy / "workspace.json") is not None
        or all(_entry(legacy / index.parent) is not None for index in LOOKUP_INDEXES)
    )


def has_workspace_entries(root: Path, *, include_archives: bool = False) -> bool:
    names = (installer.DATA_DIR, RUNTIME_DIR)
    if include_archives:
        names += (ARCHIVE_DIR,)
    return any(_entry(root / name) is not None for name in names) or _legacy_present(root)


def read_registration(root: Path) -> tuple[Path, dict]:
    current = root / installer.DATA_DIR
    has_current = real_directory(current)
    has_legacy = _legacy_present(root)
    if has_current and has_legacy:
        raise installer.InstallError(f"Found both workspace data layouts in {root}")
    if not has_current and not has_legacy:
        raise installer.InstallError(f"Missing workspace data directory in {root}")
    data = root / installer.LEGACY_DATA_DIR if has_legacy else current
    if has_legacy and not real_directory(data):
        raise installer.InstallError(f"Missing workspace data directory: {data}")

    manifest_path = root / MANIFEST
    version_path = data / "workspace.json"
    manifest = read_record_json(manifest_path, root, dict, MAX_METADATA_BYTES)
    version = read_record_json(version_path, root, dict, MAX_METADATA_BYTES)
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
    return data, manifest


def check_lookup_indexes(data: Path, root: Path) -> None:
    for relative in LOOKUP_INDEXES:
        path = data / relative
        if not regular_record(path, root):
            raise installer.InstallError(f"Missing workspace lookup index: {path}")
