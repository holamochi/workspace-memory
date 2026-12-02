#!/usr/bin/env python3
"""Localhost-only web dashboard for inspecting and managing Workspace Memory records."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
from urllib.parse import parse_qs, unquote, urlparse
import uuid

if __name__ == "__main__":
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import install_workspace as installer
from workspace_agent import (
    MAX_UPDATE_BYTES,
    RUN_ESTIMATE_KINDS,
    RUN_ESTIMATE_UNITS,
    STATES,
    Workspace,
    clip,
    digest,
    local_path,
    text_field,
)
from workspace_diagnostics import ARCHIVE_NAME


LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
ASSET_PATH = SCRIPT_DIR.parent / "assets" / "workspace_dashboard.html"

TASK_ID_RE = re.compile(r"T-[0-9A-F]{12}\Z")
PATH_ID_RE = re.compile(r"P-[0-9A-F]{12}\Z")
MAX_METADATA_BYTES = 16 * 1024
MAX_DETAIL_BYTES = 64 * 1024
MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_SCAN = 100
MAX_OVERVIEW_ACTIVE_RUNS = 8
MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50
RUN_ESTIMATE_FIELDS = frozenset(("kind", "unit", "total", "start", "latest", "rate", "finish_at", "source"))
RUN_ESTIMATE_POINT_FIELDS = frozenset(("at", "completed"))
INCOMPLETE_STATES = frozenset(("todo", "in_progress", "waiting", "blocked"))
STATUS_PRIORITY = {
    "in_progress": 0,
    "blocked": 1,
    "waiting": 2,
    "todo": 3,
    "done": 4,
}
UPDATE_PAYLOAD_FIELDS = frozenset(("revision", "status", "next", "verification", "summary"))
ALLOWED_SORTS = frozenset(("priority", "title", "status"))

SAFE_ERRORS = (installer.InstallError, OSError, ValueError, KeyError, TypeError, LookupError, RuntimeError)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


def _lstat_mode(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise installer.InstallError("Unsupported reparse point")
    return info.st_mode


def _is_real_dir(path: Path) -> bool:
    mode = _lstat_mode(path)
    if mode is None:
        return False
    if not stat.S_ISDIR(mode):
        raise installer.InstallError("Expected a real directory")
    return True


def _ensure_regular_under(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise installer.InstallError("Path escapes workspace boundary") from exc
    if ".." in relative.parts:
        raise installer.InstallError("Path traversal rejected")
    for parent in reversed(relative.parents):
        if parent == Path("."):
            continue
        if not _is_real_dir(root / parent):
            return False
    mode = _lstat_mode(path)
    if mode is None:
        return False
    if not stat.S_ISREG(mode):
        raise installer.InstallError("Expected a regular file")
    return True


@contextmanager
def _open_regular(path: Path, root: Path):
    if not _ensure_regular_under(path, root):
        raise FileNotFoundError("Missing workspace record")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise installer.InstallError("Expected a regular file")
            yield stream
    finally:
        if fd >= 0:
            os.close(fd)


def _read_safe_json(path: Path, root: Path, expected: type, limit: int):
    with _open_regular(path, root) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise installer.InstallError("Record exceeds read size limit")
    return installer.read_json(path, installer.File(data, 0), expected)


def _legacy_present(root: Path) -> bool:
    legacy = root / installer.LEGACY_DATA_DIR
    mode = _lstat_mode(legacy)
    if mode is None or not stat.S_ISDIR(mode):
        return False
    marker = legacy / "workspace.json"
    if _lstat_mode(marker) is not None:
        return True
    ta = _lstat_mode(legacy / "task_abstract")
    mi = _lstat_mode(legacy / "memory_index")
    return (ta is not None and stat.S_ISDIR(ta)) and (mi is not None and stat.S_ISDIR(mi))


def _validate_managed_root(root: Path) -> tuple[Path, str, list[str]]:
    has_current = _is_real_dir(root / installer.DATA_DIR)
    has_legacy = _legacy_present(root)
    if has_current and has_legacy:
        raise installer.InstallError("Both workspace data layouts exist")
    if not has_current and not has_legacy:
        raise installer.InstallError("Missing workspace data directory")
    data_dir = root / (installer.LEGACY_DATA_DIR if has_legacy else installer.DATA_DIR)
    manifest_path = root / ".workspace-agent" / "install.json"
    version_path = data_dir / "workspace.json"
    manifest = _read_safe_json(manifest_path, root, dict, MAX_METADATA_BYTES)
    version = _read_safe_json(version_path, root, dict, MAX_METADATA_BYTES)
    ws_id = installer.workspace_id(manifest, manifest_path)
    if ws_id != installer.workspace_id(version, version_path):
        raise installer.InstallError("Workspace registration mismatch")
    clients = manifest.get("clients")
    bundle = manifest.get("bundle")
    if not isinstance(clients, dict) or clients.keys() - installer.CLIENTS.keys() or any(
        not isinstance(value, dict) or not isinstance(value.get("command"), str) or not value["command"].strip()
        for value in clients.values()
    ):
        raise installer.InstallError("Invalid client configuration")
    if not isinstance(bundle, dict) or bundle.keys() != set(installer.BUNDLE) or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in bundle.values()
    ):
        raise installer.InstallError("Invalid bundle metadata")
    for required_dir in installer.AGENT_DIRS:
        if not _is_real_dir(data_dir / required_dir):
            raise installer.InstallError("Missing workspace directory")
    for required_index in ("task_abstract/tasks.json", "memory_index/index.json"):
        if not _ensure_regular_under(data_dir / required_index, root):
            raise installer.InstallError("Missing workspace lookup index")
    return data_dir, ws_id, sorted(clients.keys())


def _parse_archive_time(name: str) -> str | None:
    prefix = name.split("-", 1)[0]
    try:
        dt = datetime.strptime(prefix, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return dt.isoformat(timespec="seconds")
    except ValueError:
        return None


def _parse_utc_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 40:
        return None
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.utcoffset() == timedelta(0) else None


def _validate_run_estimate(raw: object) -> dict | None:
    if not isinstance(raw, dict) or raw.keys() != RUN_ESTIMATE_FIELDS:
        return None
    kind = raw.get("kind")
    unit = raw.get("unit")
    total = raw.get("total")
    start = raw.get("start")
    latest = raw.get("latest")
    rate = raw.get("rate")
    if kind not in RUN_ESTIMATE_KINDS or unit not in RUN_ESTIMATE_UNITS:
        return None
    if type(total) is not int or not 0 < total < 2**53:
        return None
    if not isinstance(start, dict) or start.keys() != RUN_ESTIMATE_POINT_FIELDS:
        return None
    if not isinstance(latest, dict) or latest.keys() != RUN_ESTIMATE_POINT_FIELDS:
        return None
    start_completed = start.get("completed")
    latest_completed = latest.get("completed")
    if type(start_completed) is not int or type(latest_completed) is not int:
        return None
    if not 0 <= start_completed < latest_completed < total:
        return None
    start_dt = _parse_utc_iso(start.get("at"))
    latest_dt = _parse_utc_iso(latest.get("at"))
    finish_dt = _parse_utc_iso(raw.get("finish_at"))
    if start_dt is None or latest_dt is None or finish_dt is None:
        return None
    if latest_dt <= start_dt or finish_dt <= latest_dt:
        return None
    if type(rate) not in (int, float) or rate <= 0:
        return None
    try:
        if not math.isfinite(rate):
            return None
        text_field(raw.get("source"), "run_estimate source", 250, True)
    except (OverflowError, ValueError):
        return None
    return {
        "kind": kind,
        "unit": unit,
        "total": total,
        "start": {"at": start_dt.isoformat(), "completed": start_completed},
        "latest": {"at": latest_dt.isoformat(), "completed": latest_completed},
        "rate": rate,
        "finish_at": finish_dt.isoformat(),
    }


def _normalize_index_rows(raw_rows: list, *, include_run_estimate: bool = True) -> list[dict]:
    rows = []
    seen = set()
    for item in raw_rows:
        if not isinstance(item, dict):
            raise installer.InstallError("Invalid task index row")
        task_id = item.get("id")
        title = item.get("title")
        status = item.get("status")
        if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            continue
        if task_id in seen or not isinstance(title, str) or status not in STATES:
            continue
        aliases_raw = item.get("aliases", [])
        aliases = [a for a in aliases_raw if isinstance(a, str)] if isinstance(aliases_raw, list) else []
        summary = item.get("summary", "")
        next_step = item.get("next", "")
        revision = item.get("revision")
        seen.add(task_id)
        row = {
            "id": task_id,
            "title": title,
            "status": status,
            "aliases": aliases,
            "summary": summary if isinstance(summary, str) else "",
            "next": next_step if isinstance(next_step, str) else "",
            "revision": revision if type(revision) is int and revision >= 0 else None,
        }
        if include_run_estimate and status == "in_progress":
            estimate = _validate_run_estimate(item.get("run_estimate"))
            if estimate is not None:
                row["run_estimate"] = estimate
        rows.append(row)
    return rows


def _summarize_active_runs(rows: list[dict]) -> dict:
    active = [row for row in rows if row["status"] == "in_progress" and "run_estimate" in row]
    active.sort(
        key=lambda row: (
            row["run_estimate"]["finish_at"],
            row["title"].casefold(),
            row["id"],
        )
    )
    items = [
        {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "run_estimate": row["run_estimate"],
        }
        for row in active[:MAX_OVERVIEW_ACTIVE_RUNS]
    ]
    return {
        "total": len(active),
        "truncated": len(active) > MAX_OVERVIEW_ACTIVE_RUNS,
        "items": items,
    }


def _read_to_verify_count(data_dir: Path, base_root: Path) -> int:
    path = data_dir / "history-todo" / "to-verify.json"
    if _lstat_mode(path) is None:
        return 0
    rows = _read_safe_json(path, base_root, list, MAX_INDEX_BYTES)
    return sum(1 for row in rows if isinstance(row, dict) and row.get("status") == "to_verify")


def _summarize_rows(rows: list[dict], to_verify_count: int) -> dict:
    counts = {state: 0 for state in STATES}
    for row in rows:
        counts[row["status"]] += 1
    total = len(rows)
    done = counts["done"]
    incomplete = total - done
    rate = round((done / total) * 100, 1) if total else 0.0
    return {
        "total": total,
        "done": done,
        "incomplete": incomplete,
        "completion_rate": rate,
        "counts": counts,
        "to_verify_count": to_verify_count,
    }


def _filter_and_paginate(rows: list[dict], status_filter: str, query: str, sort_by: str, page: int, page_size: int) -> dict:
    if status_filter == "incomplete":
        filtered = [row for row in rows if row["status"] in INCOMPLETE_STATES]
    elif status_filter == "all":
        filtered = list(rows)
    elif status_filter in STATES:
        filtered = [row for row in rows if row["status"] == status_filter]
    else:
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_filter", "无效的状态筛选条件")

    needle = query.strip().casefold()
    if needle:
        tokens = needle.split()
        matched = []
        for row in filtered:
            haystack = " ".join((row["title"], *row["aliases"], row["next"])).casefold()
            if all(token in haystack for token in tokens):
                matched.append(row)
        filtered = matched

    if sort_by == "title":
        filtered.sort(key=lambda row: (row["title"].casefold(), STATUS_PRIORITY[row["status"]]))
    elif sort_by == "status":
        filtered.sort(key=lambda row: (STATES.index(row["status"]), row["title"].casefold()))
    else:
        filtered.sort(key=lambda row: (STATUS_PRIORITY[row["status"]], row["title"].casefold()))

    total_filtered = len(filtered)
    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
    clamped_page = min(page, total_pages)
    start = (clamped_page - 1) * page_size
    page_items = []
    for row in filtered[start:start + page_size]:
        entry = {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "aliases": row["aliases"],
            "summary": row["summary"],
            "next": row["next"],
        }
        if "run_estimate" in row:
            entry["run_estimate"] = row["run_estimate"]
        page_items.append(entry)
    return {
        "items": page_items,
        "total_filtered": total_filtered,
        "page": clamped_page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def _safe_relative_label(value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        return None
    return cleaned


def _read_task_detail(
    data_dir: Path, base_root: Path, task_id: str, *, editable: bool, include_run_estimate: bool = True
) -> dict:
    if not TASK_ID_RE.fullmatch(task_id):
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_task_id", "任务标识无效")
    rows = _normalize_index_rows(
        _read_safe_json(data_dir / "task_abstract" / "tasks.json", base_root, list, MAX_INDEX_BYTES),
        include_run_estimate=False,
    )
    if not any(row["id"] == task_id for row in rows):
        raise ApiError(HTTPStatus.NOT_FOUND, "task_not_found", "未找到对应的正式任务")

    state_path = data_dir / "task" / task_id / "state.json"
    try:
        state = _read_safe_json(state_path, base_root, dict, MAX_DETAIL_BYTES)
    except FileNotFoundError as exc:
        raise ApiError(HTTPStatus.NOT_FOUND, "task_not_found", "任务详情文件不存在") from exc
    except SAFE_ERRORS as exc:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "damaged_record", "任务详情记录损坏或存在非法链接") from exc

    if state.get("id") != task_id or state.get("status") not in STATES or type(state.get("revision")) is not int:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "damaged_record", "任务详情字段校验未通过")

    recent_entries = []
    if isinstance(state.get("recent"), list):
        for entry in state["recent"]:
            if isinstance(entry, dict) and isinstance(entry.get("summary"), str):
                recent_entries.append({
                    "client": entry.get("client") if isinstance(entry.get("client"), str) else "unknown",
                    "summary": entry["summary"],
                })

    evidence = []
    if isinstance(state.get("evidence"), list):
        for item in state["evidence"]:
            if isinstance(item, str):
                safe_item = _safe_relative_label(item)
                if safe_item:
                    evidence.append(safe_item)

    paths = []
    if isinstance(state.get("path_ids"), list):
        for path_id in state["path_ids"][-12:]:
            if not isinstance(path_id, str) or not PATH_ID_RE.fullmatch(path_id):
                continue
            path_file = data_dir / "path_index" / f"{path_id}.json"
            if _lstat_mode(path_file) is None:
                continue
            try:
                record = _read_safe_json(path_file, base_root, dict, MAX_METADATA_BYTES)
            except SAFE_ERRORS:
                continue
            kind = record.get("kind")
            raw_path = record.get("path")
            purpose = record.get("purpose") if isinstance(record.get("purpose"), str) else ""
            if not isinstance(raw_path, str):
                continue
            if kind == "ssh":
                host = record.get("host")
                if isinstance(host, str) and host.strip():
                    paths.append({"kind": "ssh", "label": f"{host}:{raw_path}", "purpose": purpose})
            else:
                safe_local = _safe_relative_label(raw_path)
                if safe_local:
                    paths.append({"kind": "local", "label": safe_local, "purpose": purpose})

    aliases_raw = state.get("aliases", [])
    aliases = [a for a in aliases_raw if isinstance(a, str)] if isinstance(aliases_raw, list) else []

    detail = {
        "id": task_id,
        "revision": state["revision"],
        "title": state.get("title") if isinstance(state.get("title"), str) else "",
        "status": state["status"],
        "goal": state.get("goal") if isinstance(state.get("goal"), str) else "",
        "acceptance": state.get("acceptance") if isinstance(state.get("acceptance"), str) else "",
        "aliases": aliases,
        "summary": recent_entries[-1]["summary"] if recent_entries else "",
        "recent": recent_entries,
        "next": state.get("next") if isinstance(state.get("next"), str) else "",
        "verification": state.get("verification") if isinstance(state.get("verification"), str) else "",
        "evidence": evidence,
        "paths": paths,
        "updated_at": state.get("updated_at") if isinstance(state.get("updated_at"), str) else "",
        "editable": editable,
    }
    if include_run_estimate and state["status"] == "in_progress":
        estimate = _validate_run_estimate(state.get("run_estimate"))
        if estimate is not None:
            detail["run_estimate"] = estimate
    return detail


class DashboardService:
    def __init__(self, root: Path, *, read_only: bool = False):
        self.root = root
        self.read_only = read_only
        self.write_lock = threading.Lock()

    def _scan_archives(self) -> dict:
        archive_parent = self.root / ".workspace-agent-archives"
        mode = _lstat_mode(archive_parent)
        if mode is None:
            return {"state": "none", "valid": [], "invalid": []}
        if not stat.S_ISDIR(mode):
            return {
                "state": "invalid",
                "valid": [],
                "invalid": [{"name": ".workspace-agent-archives", "reason": "归档目录不是有效文件夹"}],
            }

        valid = []
        invalid = []
        try:
            entries = sorted(
                (item for item in archive_parent.iterdir() if ARCHIVE_NAME.fullmatch(item.name)),
                key=lambda item: item.name,
                reverse=True,
            )[:MAX_ARCHIVE_SCAN]
        except OSError:
            return {"state": "invalid", "valid": [], "invalid": []}

        for item in entries:
            try:
                _, data_dir, rows, to_verify = self._resolve_valid_archive(item.name)
                valid.append({
                    "name": item.name,
                    "archived_at": _parse_archive_time(item.name),
                    "layout": data_dir.name,
                    "summary": _summarize_rows(rows, to_verify),
                })
            except ApiError as exc:
                invalid.append({"name": item.name, "reason": exc.message})

        state = "present" if valid else ("invalid" if invalid else "none")
        return {"state": state, "valid": valid, "invalid": invalid}

    def _inspect_active(self) -> dict:
        has_data = _lstat_mode(self.root / installer.DATA_DIR) is not None
        has_runtime = _lstat_mode(self.root / ".workspace-agent") is not None
        has_legacy = _legacy_present(self.root)
        if not has_data and not has_runtime and not has_legacy:
            return {"state": "missing", "data_dir": None, "clients": [], "notice": ""}
        try:
            data_dir, _ws_id, clients = _validate_managed_root(self.root)
            raw_rows = _read_safe_json(data_dir / "task_abstract" / "tasks.json", self.root, list, MAX_INDEX_BYTES)
            rows = _normalize_index_rows(raw_rows)
            to_verify = _read_to_verify_count(data_dir, self.root)
        except SAFE_ERRORS:
            return {
                "state": "damaged",
                "data_dir": None,
                "clients": [],
                "notice": "当前工作区记录不完整、已损坏或包含无效链接，请先使用诊断命令核查后再操作。",
            }

        if not clients:
            return {
                "state": "detached",
                "data_dir": data_dir,
                "clients": [],
                "rows": rows,
                "to_verify": to_verify,
                "notice": "当前工作区已停用客户端钩子，记录保留为只读预览状态。",
            }
        return {
            "state": "active",
            "data_dir": data_dir,
            "clients": clients,
            "rows": rows,
            "to_verify": to_verify,
            "notice": "",
        }

    def get_overview(self) -> dict:
        active = self._inspect_active()
        archives = self._scan_archives()
        state = active["state"]
        notice = active["notice"]
        if state == "missing":
            if archives["valid"]:
                state = "archives_only"
                notice = "当前项目暂无活跃工作区，但检测到已分离的历史归档快照。看板不会自动初始化或恢复归档，请在「归档快照」页签只读查看。"
            elif archives["invalid"]:
                notice = "当前项目尚未初始化活跃工作区，且检测到异常归档条目。看板不会自动初始化或恢复归档。"
            else:
                notice = "当前项目尚未初始化 Workspace Memory。看板仅用于查看和管理现有记录，不会自动初始化。"

        writable = state == "active" and not self.read_only
        if state == "active" and self.read_only:
            notice = "当前看板以只读模式运行，任务状态与下一步暂不支持保存修改。"

        if active.get("rows") is not None:
            summary = _summarize_rows(active["rows"], active["to_verify"])
            active_runs = _summarize_active_runs(active["rows"])
        else:
            summary = _summarize_rows([], 0)
            active_runs = _summarize_active_runs([])

        return {
            "project_name": self.root.name or "工作区",
            "workspace_state": state,
            "layout": active["data_dir"].name if active.get("data_dir") else None,
            "clients": active["clients"],
            "read_only": self.read_only,
            "writable": writable,
            "notice": notice,
            "summary": summary,
            "active_runs": active_runs,
            "archive_summary": {
                "state": archives["state"],
                "valid_count": len(archives["valid"]),
                "invalid_count": len(archives["invalid"]),
            },
        }

    def list_tasks(self, status_filter: str, query: str, sort_by: str, page: int, page_size: int) -> dict:
        active = self._inspect_active()
        if active["state"] == "missing":
            return {
                "workspace_state": "missing",
                "items": [],
                "total_filtered": 0,
                "page": 1,
                "page_size": page_size,
                "total_pages": 1,
            }
        if active["state"] == "damaged":
            raise ApiError(HTTPStatus.UNPROCESSABLE_ENTITY, "workspace_damaged", active["notice"])
        page_data = _filter_and_paginate(active["rows"], status_filter, query, sort_by, page, page_size)
        return {"workspace_state": active["state"], **page_data}

    def get_task_detail(self, task_id: str) -> dict:
        active = self._inspect_active()
        if active["state"] in ("missing", "damaged"):
            raise ApiError(HTTPStatus.NOT_FOUND, "workspace_unavailable", "当前工作区暂无可读取的活跃任务")
        editable = active["state"] == "active" and not self.read_only
        return _read_task_detail(active["data_dir"], self.root, task_id, editable=editable)

    def update_task(self, task_id: str, payload: dict) -> dict:
        if self.read_only:
            raise ApiError(HTTPStatus.FORBIDDEN, "read_only", "当前看板以只读模式运行，禁止写入修改")
        if not TASK_ID_RE.fullmatch(task_id):
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_task_id", "任务标识无效")
        if not isinstance(payload, dict) or payload.keys() - UPDATE_PAYLOAD_FIELDS:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_payload", "提交的数据字段无效")

        expected_revision = payload.get("revision")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_revision", "缺少有效的任务版本号")

        active = self._inspect_active()
        if active["state"] == "detached":
            raise ApiError(HTTPStatus.FORBIDDEN, "workspace_detached", "当前工作区钩子已停用，仅支持只读查看")
        if active["state"] != "active":
            raise ApiError(HTTPStatus.CONFLICT, "workspace_unavailable", "当前工作区不可写入，请检查工作区状态")

        with self.write_lock:
            try:
                data_dir, ws_id, clients = _validate_managed_root(self.root)
            except SAFE_ERRORS as exc:
                raise ApiError(HTTPStatus.CONFLICT, "workspace_damaged", "工作区校验未通过，无法保存修改") from exc
            if not clients:
                raise ApiError(HTTPStatus.FORBIDDEN, "workspace_detached", "当前工作区钩子已停用，仅支持只读查看")

            store = Workspace(self.root)
            if store.agent != data_dir:
                raise ApiError(HTTPStatus.CONFLICT, "workspace_changed", "工作区目录布局已变化，请刷新页面重试")

            with store.lock():
                try:
                    locked_dir, locked_id, locked_clients = _validate_managed_root(self.root)
                except SAFE_ERRORS as exc:
                    raise ApiError(HTTPStatus.CONFLICT, "workspace_damaged", "工作区校验未通过，无法保存修改") from exc
                if locked_dir != data_dir or ws_id != locked_id or store.workspace_id != locked_id:
                    raise ApiError(HTTPStatus.CONFLICT, "workspace_changed", "工作区已变化，请刷新页面重试")
                if not locked_clients:
                    raise ApiError(HTTPStatus.FORBIDDEN, "workspace_detached", "当前工作区钩子已停用，仅支持只读查看")

                raw_rows = _read_safe_json(store.file("task_abstract", "tasks.json"), self.root, list, MAX_INDEX_BYTES)
                rows = _normalize_index_rows(raw_rows)
                if not any(row["id"] == task_id for row in rows):
                    raise ApiError(HTTPStatus.NOT_FOUND, "task_not_found", "未找到对应的正式任务")

                state_path = store.task_file(task_id)
                try:
                    current_state = _read_safe_json(state_path, self.root, dict, MAX_DETAIL_BYTES)
                except FileNotFoundError as exc:
                    raise ApiError(HTTPStatus.NOT_FOUND, "task_not_found", "任务详情文件不存在") from exc
                except SAFE_ERRORS as exc:
                    raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "damaged_record", "任务文件校验失败") from exc

                if current_state.get("id") != task_id:
                    raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "damaged_record", "任务文件内容与标识不一致")
                if current_state.get("revision") != expected_revision:
                    raise ApiError(
                        HTTPStatus.CONFLICT, "conflict",
                        "该任务已被其他客户端更新，本次修改未保存。请核对最新状态后再提交草稿。",
                        {"latest_revision": current_state.get("revision")},
                    )

                status = payload.get("status", current_state.get("status"))
                if status not in STATES:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_status", "不支持的任务状态")

                raw_next = payload.get("next", current_state.get("next", ""))
                raw_verification = payload.get("verification", current_state.get("verification", ""))
                raw_summary = payload.get("summary")

                try:
                    next_step = text_field(raw_next, "next", 550)
                except ValueError as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_next", "「下一步」内容需为文本且不超过 550 字节") from exc

                try:
                    verification = text_field(raw_verification, "verification", 450)
                except ValueError as exc:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST, "invalid_verification", "「核验依据」内容需为文本且不超过 450 字节"
                    ) from exc

                existing_proof = []
                if status == "done" and not verification:
                    if current_state.get("status") == "done":
                        for path in current_state.get("evidence", []):
                            try:
                                existing_proof.append(local_path(self.root, path))
                            except ValueError:
                                continue
                            break
                    if not existing_proof:
                        raise ApiError(HTTPStatus.BAD_REQUEST, "verification_required", "保存已完成任务需要可核对的依据，请填写核验结果")

                previous_summary = ""
                if isinstance(current_state.get("recent"), list) and current_state["recent"]:
                    last = current_state["recent"][-1]
                    if isinstance(last, dict) and isinstance(last.get("summary"), str):
                        previous_summary = last["summary"].strip()

                new_summary = isinstance(raw_summary, str) and bool(raw_summary.strip())
                if new_summary:
                    try:
                        summary = text_field(raw_summary, "summary", 850, True)
                    except ValueError as exc:
                        raise ApiError(
                            HTTPStatus.BAD_REQUEST, "invalid_summary", "「进展补充」内容需为文本且不超过 850 字节"
                        ) from exc
                elif raw_summary is not None and not isinstance(raw_summary, str):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_summary", "「进展补充」格式无效")
                else:
                    summary = clip(previous_summary, 850).strip() or "在看板中更新了任务状态或下一步"

                turn = {
                    "id": uuid.uuid4().hex,
                    "client": "dashboard",
                    "session_id": "dashboard",
                    "session_key": digest("dashboard", store.workspace_id, "dashboard"),
                    "task_id": task_id,
                    "base_revision": expected_revision,
                }
                delta = {
                    "task_id": task_id,
                    "status": status,
                    "summary": summary,
                    "next": next_step,
                    "verification": verification,
                    "evidence": existing_proof,
                }
                try:
                    record = store.prepare_delta(turn, delta)
                except ValueError as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_update", "任务更新内容校验未通过") from exc

                if record == "conflict":
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "conflict",
                        "该任务已被其他客户端更新，为避免覆盖最新进展，本次修改未保存。你的草稿已保留，请拉取最新状态后再确认提交。",
                        {"latest_revision": current_state.get("revision")},
                    )

                if existing_proof:
                    # The existing proof authorizes keeping the completed status without recording new evidence.
                    record.update(evidence=[], paths=[])
                    record["state"].update(evidence=current_state["evidence"], path_ids=current_state["path_ids"])
                if not new_summary and current_state.get("recent"):
                    record["state"]["recent"] = current_state["recent"]
                    record["summary"] = "在看板中保存了任务字段"
                store.commit_update(record)

        detail = self.get_task_detail(task_id)
        overview = self.get_overview()
        return {"task": detail, "overview": overview}

    def _resolve_valid_archive(self, archive_name: str) -> tuple[Path, Path, list[dict], int]:
        if not ARCHIVE_NAME.fullmatch(archive_name):
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_archive", "归档快照名称无效")
        archive_parent = self.root / ".workspace-agent-archives"
        try:
            if not _is_real_dir(archive_parent):
                raise ApiError(HTTPStatus.NOT_FOUND, "archive_not_found", "未找到归档目录")
            archive_root = archive_parent / archive_name
            if not _is_real_dir(archive_root):
                raise ApiError(HTTPStatus.NOT_FOUND, "archive_not_found", "未找到对应的归档快照")
            data_dir, _ws_id, clients = _validate_managed_root(archive_root)
            if clients:
                raise ApiError(HTTPStatus.FORBIDDEN, "archive_not_detached", "该归档未处于已分离状态，禁止读取")
            plan = installer.Plan(archive_root)
            manifest = _read_safe_json(
                archive_root / ".workspace-agent" / "install.json", archive_root, dict, MAX_METADATA_BYTES
            )
            installer.check_bundle(plan, archive_root / ".workspace-agent", manifest["bundle"], fresh=False, doctor=True)
            installer.check_workspace(plan, data_dir / "workspace.json", manifest, fresh=False, doctor=True)
            raw_rows = _read_safe_json(data_dir / "task_abstract" / "tasks.json", archive_root, list, MAX_INDEX_BYTES)
            return archive_root, data_dir, _normalize_index_rows(raw_rows, include_run_estimate=False), _read_to_verify_count(data_dir, archive_root)
        except ApiError:
            raise
        except SAFE_ERRORS as exc:
            raise ApiError(HTTPStatus.UNPROCESSABLE_ENTITY, "archive_invalid", "该归档快照不完整或校验未通过") from exc

    def list_archives(self) -> dict:
        return self._scan_archives()

    def list_archive_tasks(
        self, archive_name: str, status_filter: str, query: str, sort_by: str, page: int, page_size: int
    ) -> dict:
        _, data_dir, rows, to_verify = self._resolve_valid_archive(archive_name)
        page_data = _filter_and_paginate(rows, status_filter, query, sort_by, page, page_size)
        return {
            "archive": {
                "name": archive_name,
                "archived_at": _parse_archive_time(archive_name),
                "layout": data_dir.name,
                "read_only": True,
                "summary": _summarize_rows(rows, to_verify),
            },
            **page_data,
        }

    def get_archive_task_detail(self, archive_name: str, task_id: str) -> dict:
        archive_root, data_dir, _, _ = self._resolve_valid_archive(archive_name)
        detail = _read_task_detail(data_dir, archive_root, task_id, editable=False, include_run_estimate=False)
        detail["archive_name"] = archive_name
        detail["read_only_snapshot"] = True
        return detail


def _parse_int_param(params: dict[str, list[str]], key: str, default: int, minimum: int, maximum: int) -> int:
    raw = (params.get(key) or [str(default)])[0]
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_param", f"参数 {key} 格式无效") from exc
    if value < minimum or value > maximum:
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_param", f"参数 {key} 超出允许范围")
    return value


def _parse_query_controls(params: dict[str, list[str]], *, default_status: str) -> tuple[str, str, str, int, int]:
    status_filter = (params.get("status") or [default_status])[0]
    query = (params.get("q") or [""])[0][:200]
    sort_by = (params.get("sort") or ["priority"])[0]
    if sort_by not in ALLOWED_SORTS:
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_sort", "不支持的排序方式")
    page = _parse_int_param(params, "page", 1, 1, 100000)
    page_size = _parse_int_param(params, "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    return status_filter, query, sort_by, page, page_size


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: DashboardService, html_template: str, *, verbose: bool = False):
        self.service = service
        self.html_template = html_template
        self.csrf_token = secrets.token_urlsafe(32)
        self.verbose = verbose
        super().__init__(server_address, DashboardHandler)

    @property
    def expected_host(self) -> str:
        return LOOPBACK_HOST if self.server_port == 80 else f"{LOOPBACK_HOST}:{self.server_port}"

    @property
    def expected_origin(self) -> str:
        return f"http://{self.expected_host}"


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        if getattr(self.server, "verbose", False):
            super().log_message(format, *args)

    def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if host != self.server.expected_host:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_host", "message": "仅允许通过本机回环地址访问"})
            return False
        return True

    def _check_write_origin_and_token(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if origin != self.server.expected_origin:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_origin", "message": "拒绝非同源写入请求"})
            return False
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip()
        if fetch_site and fetch_site != "same-origin":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_origin", "message": "拒绝跨站写入请求"})
            return False
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().casefold()
        if content_type != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "invalid_content_type", "message": "仅接受 JSON 请求体"})
            return False
        token = (self.headers.get("X-Workspace-Token") or "").strip()
        if not token.isascii() or not secrets.compare_digest(token, self.server.csrf_token):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_token", "message": "请求凭证无效，请刷新页面后重试"})
            return False
        return True

    def _read_json_body(self) -> dict:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ApiError(HTTPStatus.LENGTH_REQUIRED, "missing_length", "缺少请求体长度")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_length", "请求体长度无效") from exc
        if length < 0 or length > MAX_UPDATE_BYTES:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large", "提交的数据体积超出限制")
        body = self.rfile.read(length)
        try:
            parsed = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=installer.unique_object,
                parse_constant=installer.invalid_constant,
            )
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_json", "请求体不是有效的 JSON") from exc
        if not isinstance(parsed, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_json", "请求体须为 JSON 对象")
        return parsed

    def _serve_index(self) -> None:
        nonce = secrets.token_urlsafe(16)
        rendered = (
            self.server.html_template
            .replace("__CSP_NONCE__", nonce)
            .replace("__DASHBOARD_TOKEN__", self.server.csrf_token)
        )
        csp = (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}'; "
            f"style-src 'nonce-{nonce}'; "
            "connect-src 'self'; "
            "img-src 'self' data:; "
            "base-uri 'none'; "
            "form-action 'none'; "
            "frame-ancestors 'none'"
        )
        self._send_bytes(
            HTTPStatus.OK,
            "text/html; charset=utf-8",
            rendered.encode("utf-8"),
            {"Content-Security-Policy": csp},
        )

    def _dispatch_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)

        if path == "/":
            self._serve_index()
            return
        if path == "/api/overview":
            self._send_json(HTTPStatus.OK, self.server.service.get_overview())
            return
        if path == "/api/tasks":
            status_filter, query, sort_by, page, page_size = _parse_query_controls(params, default_status="incomplete")
            self._send_json(HTTPStatus.OK, self.server.service.list_tasks(status_filter, query, sort_by, page, page_size))
            return
        if path == "/api/archives":
            self._send_json(HTTPStatus.OK, self.server.service.list_archives())
            return

        parts = [unquote(part) for part in path.strip("/").split("/") if part]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "tasks":
            self._send_json(HTTPStatus.OK, self.server.service.get_task_detail(parts[2]))
            return
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "archives" and parts[3] == "tasks":
            status_filter, query, sort_by, page, page_size = _parse_query_controls(params, default_status="all")
            self._send_json(
                HTTPStatus.OK,
                self.server.service.list_archive_tasks(parts[2], status_filter, query, sort_by, page, page_size),
            )
            return
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "archives" and parts[3] == "tasks":
            self._send_json(HTTPStatus.OK, self.server.service.get_archive_task_detail(parts[2], parts[4]))
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": "请求的页面或接口不存在"})

    def _dispatch_patch(self) -> None:
        parsed = urlparse(self.path)
        parts = [unquote(part) for part in parsed.path.strip("/").split("/") if part]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "tasks":
            if not self._check_write_origin_and_token():
                return
            payload = self._read_json_body()
            result = self.server.service.update_task(parts[2], payload)
            self._send_json(HTTPStatus.OK, result)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": "请求的写入接口不存在"})

    def do_GET(self) -> None:
        if not self._check_host():
            return
        try:
            self._dispatch_get()
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.code, "message": exc.message, **exc.extra})
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error", "message": "读取工作区数据时发生内部错误"})

    def do_PATCH(self) -> None:
        if not self._check_host():
            return
        try:
            self._dispatch_patch()
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.code, "message": exc.message, **exc.extra})
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error", "message": "保存任务修改时发生内部错误"})

    def _reject_method(self) -> None:
        if not self._check_host():
            return
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed", "message": "不支持该请求方式"})

    do_POST = _reject_method
    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_OPTIONS = _reject_method


def validate_workspace_arg(workspace: Path) -> Path:
    target = workspace.expanduser()
    if not target.exists():
        raise ValueError("指定的工作区目录不存在")
    root = target.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("指定的路径不是目录")
    if root in (Path(root.anchor), Path.home().resolve()):
        raise ValueError("请指定具体的项目根目录，而非主目录或系统根目录")
    return root


def create_server(workspace: Path, port: int = DEFAULT_PORT, *, read_only: bool = False, verbose: bool = False) -> DashboardServer:
    root = validate_workspace_arg(workspace)
    html_template = ASSET_PATH.read_text(encoding="utf-8")
    service = DashboardService(root, read_only=read_only)
    return DashboardServer((LOOPBACK_HOST, port), service, html_template, verbose=verbose)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start the local Workspace Memory dashboard for one workspace")
    parser.add_argument("--workspace", type=Path, required=True, help="Target project workspace directory")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Loopback port (default: {DEFAULT_PORT}, 0 for ephemeral)")
    parser.add_argument("--read-only", action="store_true", help="Serve in read-only preview mode")
    parser.add_argument("--verbose", action="store_true", help="Log HTTP requests to stderr")
    args = parser.parse_args(argv)

    if args.port < 0 or args.port > 65535:
        parser.exit(1, "Workspace Dashboard: 端口号必须在 0 到 65535 之间\n")

    try:
        server = create_server(args.workspace, args.port, read_only=args.read_only, verbose=args.verbose)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Workspace Dashboard: {exc}\n")

    url = f"http://{LOOPBACK_HOST}:{server.server_port}/"
    mode_label = "只读预览" if args.read_only else "可读写"
    print(f"Workspace Memory 看板已启动（{mode_label}）：{url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
