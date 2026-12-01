import json
import os
import re
import stat
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


PROJECT_FILE_PATHS = (
    "AGENTS.md",
    "README.md",
    "README.rst",
    "README.txt",
    "README",
    "CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "docs/index.md",
    "docs/README.md",
)

MAX_PROJECT_ENTRIES = 24
MAX_DIRECTORY_ENTRIES = 512
MAX_HISTORY_FILES = 300
MAX_HISTORY_DIRECTORIES = 150
MAX_HISTORY_SECONDS = 4
MAX_HISTORY_BYTES = 32 * 1024 * 1024
MAX_SESSION_BYTES = 4 * 1024 * 1024
MAX_RECORD_BYTES = 1024 * 1024
MAX_FILE_BYTES = 16 * 1024
MAX_SOURCE_BYTES = 6000
MAX_TURNS_PER_SOURCE = 4

SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"),
    re.compile(r"(?i)\b(?:vless|vmess|ss|ssr|trojan|hysteria2|tuic)://[^\s<>'\"`]+"),
    re.compile(r"(?i)\b(?:https?|socks5?|redis|postgres(?:ql)?|mysql|mongodb(?:\+srv)?)://[^\s/@<>'\"`]+:[^\s/@<>'\"`]+@"),
    re.compile(r"(?i)\b(?:bearer|basic)[ \t]+[a-z0-9_./+=-]{8,}"),
    re.compile(
        r"(?i)\b(?:[a-z0-9_-]*(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|credentials?)|authorization)"
        r"[\"']?[ \t]*[:=][ \t]*(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;\"'<>`]+)"
    ),
    re.compile(
        r"\b(?:github_pat_[A-Za-z0-9_]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|sk-[A-Za-z0-9_-]{16,}|"
        r"xox[a-z]-[A-Za-z0-9-]{12,}|npm_[A-Za-z0-9]{16,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
        r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b"
    ),
)

GENERATED_MESSAGE_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<turn_aborted>",
    "<user_shell_command>",
)


def scrub(value: str) -> str:
    for pattern in SECRET_PATTERNS:
        value = pattern.sub("[已隐去]", value)
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()


def _excerpt(value: str, limit: int) -> str:
    value = scrub(value)
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return encoded.decode("utf-8")
    return encoded[:limit - 3].decode("utf-8", errors="ignore").rstrip() + "…"


@contextmanager
def _open_regular(path: Path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"Expected a regular file: {path.name}")
        yield stream


def _scoped_path(value, workspace: Path, *, directory: bool = True) -> bool:
    if not isinstance(value, str) or "\0" in value:
        return False
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or len(path.parts) > 64:
        return False
    try:
        parts = path.relative_to(workspace).parts
    except ValueError:
        for ancestor in (path, *path.parents):
            try:
                same_workspace = ancestor.samefile(workspace)
            except OSError:
                continue
            if same_workspace:
                parts = path.relative_to(ancestor).parts
                break
        else:
            return False

    current = workspace
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError:
            return False
        if not directory and index == len(parts) - 1:
            return stat.S_ISREG(mode)
        if not stat.S_ISDIR(mode):
            return False
        try:
            (current / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        else:
            return False
    return directory


def _project_info(workspace: Path) -> dict:
    project = {"kind": "directory", "entries": [], "entries_truncated": False}
    for root in (workspace, *workspace.parents):
        marker = root / ".git"
        try:
            mode = marker.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            break
        if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
            project.update(kind="git", git_root=str(root))
        if stat.S_ISDIR(mode):
            try:
                with _open_regular(marker / "HEAD") as stream:
                    head = stream.readline(512).decode("utf-8").strip()
                if head.startswith("ref: refs/heads/"):
                    project["branch"] = _excerpt(head[len("ref: refs/heads/"):], 200)
            except (OSError, UnicodeError):
                pass
        break

    entries = []
    try:
        with os.scandir(workspace) as children:
            for index, child in enumerate(children):
                if index == MAX_DIRECTORY_ENTRIES:
                    project["entries_truncated"] = True
                    break
                if child.name.startswith("."):
                    continue
                if child.is_dir(follow_symlinks=False):
                    entries.append({"name": _excerpt(child.name, 255), "kind": "directory"})
                elif child.is_file(follow_symlinks=False):
                    entries.append({"name": _excerpt(child.name, 255), "kind": "file"})
    except OSError:
        project["entries_unreadable"] = True
    entries.sort(key=lambda entry: (entry["kind"], entry["name"].casefold(), entry["name"]))
    if len(entries) > MAX_PROJECT_ENTRIES:
        project["entries_truncated"] = True
    project["entries"] = entries[:MAX_PROJECT_ENTRIES]
    return project


def _project_sources(workspace: Path, notes: list) -> list:
    sources = []
    for relative in PROJECT_FILE_PATHS:
        path = workspace / relative
        if not _scoped_path(str(path), workspace, directory=False):
            continue
        try:
            with _open_regular(path) as stream:
                raw = stream.read(MAX_FILE_BYTES + 1)
            if b"\x00" in raw:
                continue
            content = raw[:MAX_FILE_BYTES].decode("utf-8", errors="ignore")
            excerpt = _excerpt(content, MAX_SOURCE_BYTES)
        except OSError:
            notes.append(f"无法读取项目资料 {relative}。")
            continue
        if excerpt:
            sources.append({
                "id": f"file:{relative}",
                "kind": "file",
                "label": relative,
                "locator": relative,
                "excerpt": excerpt,
                "sampled_prefix": len(raw) > MAX_FILE_BYTES or excerpt.endswith("…"),
            })
    return sources


def _history_paths(root: Path, depth: int, stats: dict, deadline: float, limits: set):
    if time.monotonic() >= deadline:
        limits.add("time")
        return
    if stats["directories_examined"] >= MAX_HISTORY_DIRECTORIES:
        limits.add("directories")
        return
    stats["directories_examined"] += 1
    matches = []
    try:
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index == MAX_DIRECTORY_ENTRIES:
                    limits.add("directory_entries")
                    break
                if depth == 3:
                    if entry.name.startswith("rollout-") and entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                        matches.append(Path(entry.path))
                elif re.fullmatch(r"[0-9]{4}" if depth == 0 else r"[0-9]{2}", entry.name) and entry.is_dir(follow_symlinks=False):
                    matches.append(Path(entry.path))
    except OSError:
        stats["unreadable_directories"] += 1
        return

    for candidate in sorted(matches, reverse=True):
        if limits.intersection({"time", "directories", "files", "bytes", "sources"}):
            return
        if depth == 3:
            yield candidate
        else:
            yield from _history_paths(candidate, depth + 1, stats, deadline, limits)


def _message_excerpt(payload: dict) -> str:
    role = payload.get("role")
    content = payload.get("content")
    if not isinstance(content, list):
        return ""
    text_type = "input_text" if role == "user" else "output_text"
    parts = [
        part["text"] for part in content
        if isinstance(part, dict) and part.get("type") == text_type
        and isinstance(part.get("text"), str)
        and not part["text"].lstrip().startswith(GENERATED_MESSAGE_PREFIXES)
    ]
    return _excerpt("\n".join(parts), 480 if role == "user" else 800)


def _roots_in_scope(payload: dict, workspace: Path) -> bool:
    roots = payload.get("runtime_workspace_roots", [])
    return isinstance(roots, list) and len(roots) <= 16 and all(_scoped_path(root, workspace) for root in roots)


def _session_sample(stream, workspace: Path, stats: dict, deadline: float, limits: set):
    session_id = None
    timestamp = None
    completed = deque(maxlen=MAX_TURNS_PER_SOURCE)
    current = None
    matched = False
    malformed = False
    session_bytes = 0
    file_size = os.fstat(stream.fileno()).st_size
    while True:
        if time.monotonic() >= deadline:
            limits.add("time")
            break
        session_remaining = MAX_SESSION_BYTES - session_bytes
        total_remaining = MAX_HISTORY_BYTES - stats["bytes_read"]
        available = min(session_remaining, total_remaining)
        if available == 0:
            if session_bytes < file_size:
                limits.add("bytes" if total_remaining == 0 else "session_bytes")
            break
        line = stream.readline(min(available, MAX_RECORD_BYTES + 1))
        if not line:
            break
        stats["bytes_read"] += len(line)
        session_bytes += len(line)
        if len(line) > MAX_RECORD_BYTES:
            limits.add("record_bytes")
            break
        if not line.endswith(b"\n"):
            if len(line) == available and session_bytes < file_size:
                limits.add("bytes" if available == total_remaining else "session_bytes")
            else:
                limits.add("incomplete_record")
            break
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            malformed = True
            break
        if not isinstance(item, dict) or not isinstance(item.get("payload"), dict):
            malformed = True
            break

        kind = item.get("type")
        payload = item["payload"]
        if session_bytes == len(line):
            session_id = payload.get("id") or payload.get("session_id")
            if (kind != "session_meta" or not isinstance(session_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", session_id)):
                malformed = True
                break
            if not isinstance(payload.get("cwd"), str):
                malformed = True
                break
            session_source = payload.get("source")
            if (payload.get("parent_thread_id") or payload.get("thread_source") == "subagent"
                    or isinstance(session_source, dict) and "subagent" in session_source
                    or not _scoped_path(payload["cwd"], workspace)
                    or not _roots_in_scope(payload, workspace)):
                break
            matched = True
            raw_timestamp = payload.get("timestamp")
            if isinstance(raw_timestamp, str) and len(raw_timestamp) <= 48:
                try:
                    timestamp = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00")).isoformat()
                except ValueError:
                    pass
            continue

        if kind == "session_meta":
            # A second metadata record can describe a different session or workspace.
            malformed = True
            break
        if kind == "event_msg":
            event = payload.get("type")
            if event in ("task_started", "turn_started"):
                current = {"id": payload.get("turn_id"), "in_scope": None, "user": "", "assistant": ""}
            elif event in ("turn_aborted", "task_aborted"):
                current = None
            elif event in ("task_complete", "turn_complete") and current is not None:
                if current["in_scope"] and (not current["id"] or payload.get("turn_id") == current["id"]):
                    if current["user"] or current["assistant"]:
                        completed.append((current["user"], current["assistant"]))
                current = None
        elif kind == "turn_context":
            turn_id = payload.get("turn_id")
            if current is None or current["in_scope"] is not None or (current["id"] and current["id"] != turn_id):
                current = {"id": turn_id, "in_scope": None, "user": "", "assistant": ""}
            current["in_scope"] = _scoped_path(payload.get("cwd"), workspace) and _roots_in_scope(payload, workspace)
        elif kind == "response_item" and payload.get("type") == "message" and current is not None:
            role = payload.get("role")
            if role == "user" and current["in_scope"] is not False and not current["user"]:
                current["user"] = _message_excerpt(payload)
            elif role == "assistant" and current["in_scope"] and payload.get("phase") in (None, "final_answer"):
                current["assistant"] = _message_excerpt(payload) or current["assistant"]

    if not matched and session_bytes == 0:
        malformed = not limits.intersection({"time", "bytes"})
    stats["malformed_files"] += int(malformed)
    if not matched:
        return None, None
    if not completed:
        return session_id, None
    excerpt = "\n\n".join("\n".join(part for part in (
        f"用户：{user}" if user else "", f"助手：{assistant}" if assistant else ""
    ) if part) for user, assistant in completed)
    source = {
        "id": f"codex:{session_id}",
        "kind": "codex",
        "label": f"Codex {session_id}",
        "locator": session_id,
        "excerpt": _excerpt(excerpt, MAX_SOURCE_BYTES),
        "completed_turns_sampled": len(completed),
    }
    if timestamp:
        source["timestamp"] = timestamp
    return session_id, source


def _codex_sources(codex_home: Path, workspace: Path, history_limit: int):
    stats = {
        "status": "disabled",
        "directories_examined": 0,
        "files_examined": 0,
        "matched_sessions": 0,
        "sources_returned": 0,
        "malformed_files": 0,
        "unreadable_files": 0,
        "unreadable_directories": 0,
        "bytes_read": 0,
        "truncated": False,
        "limit_reasons": [],
        "scope": "local Codex sessions only",
        "limits": {"sources": history_limit, "directories": MAX_HISTORY_DIRECTORIES,
                   "files": MAX_HISTORY_FILES, "seconds": MAX_HISTORY_SECONDS,
                   "bytes": MAX_HISTORY_BYTES, "session_bytes": MAX_SESSION_BYTES,
                   "record_bytes": MAX_RECORD_BYTES, "excerpt_bytes": MAX_SOURCE_BYTES,
                   "turns_per_source": MAX_TURNS_PER_SOURCE, "entries_per_directory": MAX_DIRECTORY_ENTRIES},
    }
    sources = []
    if history_limit == 0:
        return sources, stats
    root = codex_home / "sessions"
    try:
        if not stat.S_ISDIR(codex_home.lstat().st_mode) or not stat.S_ISDIR(root.lstat().st_mode):
            stats["status"] = "unavailable"
            return sources, stats
    except OSError:
        stats["status"] = "unavailable"
        return sources, stats

    seen = set()
    limits = set()
    deadline = time.monotonic() + MAX_HISTORY_SECONDS
    for path in _history_paths(root, 0, stats, deadline, limits):
        if stats["bytes_read"] >= MAX_HISTORY_BYTES:
            limits.add("bytes")
            break
        if stats["files_examined"] >= MAX_HISTORY_FILES:
            limits.add("files")
            break
        stats["files_examined"] += 1
        try:
            with _open_regular(path) as stream:
                session_id, source = _session_sample(stream, workspace, stats, deadline, limits)
        except OSError:
            stats["unreadable_files"] += 1
            continue
        if session_id is None or session_id in seen:
            continue
        seen.add(session_id)
        stats["matched_sessions"] += 1
        if source is None:
            continue
        if len(sources) >= history_limit:
            limits.add("sources")
            break
        sources.append(source)

    if stats["unreadable_directories"] and stats["directories_examined"] == 1:
        stats["status"] = "unavailable"
    else:
        stats["status"] = "accessible" if stats["matched_sessions"] else "none"
    stats["sources_returned"] = len(sources)
    stats["truncated"] = bool(limits)
    stats["limit_reasons"] = sorted(limits)
    return sources, stats


def survey(workspace: Path, history_limit: int = 6, codex_home: Optional[Path] = None) -> dict:
    workspace = Path(workspace).expanduser().resolve(strict=True)
    if not workspace.is_dir():
        raise NotADirectoryError(str(workspace))
    if not isinstance(history_limit, int) or history_limit < 0:
        raise ValueError("history_limit must be a non-negative integer")
    if codex_home is None:
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")

    notes = []
    project = _project_info(workspace)
    sources = _project_sources(workspace, notes)
    codex_sources, history = _codex_sources(Path(codex_home).expanduser(), workspace, history_limit)
    sources.extend(codex_sources)
    if history_limit:
        notes.append("Codex 历史只检查本机 sessions 中可核对工作目录的已结束回合，范围不含归档或其他客户端。")
    return {
        "workspace": str(workspace),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "project": project,
        "sources": sources,
        "history": history,
        "notes": notes,
    }
