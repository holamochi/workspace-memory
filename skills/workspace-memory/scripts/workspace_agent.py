#!/usr/bin/env python3
"""Workspace-local task handoff, path index, and memory for Codex and Claude."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from heapq import nlargest
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
from typing import NamedTuple, Optional
import uuid

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # The installed runtime directory is part of the managed archive.

from install_workspace import InstallError, has_registration, invalid_constant, state_directory, unique_object


STATES = ("todo", "in_progress", "waiting", "blocked", "done")
RUN_ESTIMATE_KINDS = ("training", "evaluation")
RUN_ESTIMATE_UNITS = ("step", "sample", "batch")
RUN_ESTIMATE_INPUTS = frozenset(("kind", "unit", "total", "start", "latest", "source"))
MAX_CONTEXT_BYTES = 3000
MAX_TASK_CHOICES = 3
MAX_CANDIDATES = 8
MAX_MEMORIES = 2
MAX_MEMORY_CONTENT_BYTES = 1000
MAX_MEMORY_PREVIEW_BYTES = 540
PREFERRED_MEMORY_PREVIEW_BYTES = 320
MAX_UPDATE_BYTES = 14000
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
TURN_REFERENCE = re.compile(r"(?:[0-9a-f]{24}|[0-9a-f]{32})\Z")
TASK_REFERENCE = re.compile(r"t-[a-z0-9]{12}\Z")
REPLY_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})([^\r\n]*)", re.MULTILINE)
UPDATE_FIELDS = {
    "task_id", "new_task", "status", "summary", "next", "evidence", "verification", "paths", "memory",
    "run_estimate",
}
T3_SENDER = re.compile(r'\A\[T3 Code: the agent in T3 thread "[^"\r\n]+" sent this message, not the user\.\]\r?\n\r?\n')
CONTINUE = re.compile(r"^(?:(?:请(?:帮我)?\s*)?(?:继续|接手|接着)|(?:please\s+)?(?:continue|resume|take over)\b)\s*[:：]?\s*", re.I)
PAUSE_CONTINUATION = re.compile(
    r"^(?:(?:请\s*)?(?:(?:先|暂时)\s*)?(?:别(?:再)?|不要(?:再)?|不用|不必|无需|不)\s*(?:继续|接手|接着)"
    r"|(?:please\s+)?(?:do not|don['’]t|no need to)\s+(?:continue|resume|take over)\b)",
    re.I,
)
BARE_CONTINUATION = {"", "一下", "吧", "上次", "上次的任务", "the previous task", "this task"}
CREATE_TASK = re.compile(
    r"^(?:(?:请(?:帮我)?\s*|帮我\s*)?(?:新建|创建|新增)(?:\s*一(?:条|个))?\s*任务"
    r"|(?:please\s+)?(?:create|add)\s+(?:a\s+)?(?:new\s+)?task\b)", re.I,
)
STATUS_CHANGE = re.compile(
    r"(?:标记为?|标为|改成|改为|设为|更新为)\s*"
    r"(?:done|todo|waiting|blocked|in_progress|已?完成|已?阻塞|待办|等待(?:中)?|进行中)"
    r"(?:状态)?\s*[。.!！?？]*\s*$", re.I,
)
REPLY_GUIDANCE = (
    "Keep Workspace Agent IDs and writebacks internal. Ask only if choices affect work. "
    "Compare options by purpose and verified differences."
)
WRITE_GUIDANCE = (
    "For verified progress run `python3 .workspace-agent/workspace_agent.py record {turn}` from project root "
    "before replying. Skip examples and read-only answers. Omit secrets.\n"
    "Send one JSON object on stdin. Use matching task_id or, for new unbound work, new_task(title,goal[,acceptance,aliases]). "
    "Set status (todo|in_progress|waiting|blocked|done), summary, next, evidence (relative paths), verification. "
    "Optional paths[] take path, purpose and host for absolute SSH paths.\n"
    "Keep one-off results in tasks. For reusable decisions, methods or verified facts run `candidates` first. "
    "Use memory[] with stable title, content and supersedes for replacements. If unassigned send only memory. "
    "Check training/evaluation logs for run_estimate (workspace-agent/references/recording.md)."
)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(*parts):
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:24]


def prompt_text(value):
    return T3_SENDER.sub("", value, count=1).strip()


def task_phrase(value):
    return " ".join(value.strip(" \t\r\n。.!！?？").casefold().split())


def topic_names(row):
    return (task_phrase(name) for name in (row["title"], *row.get("aliases", [])))


def memory_replacements(value):
    if value is None:
        return []
    return [value] if isinstance(value, str) else items(value, "supersedes", 20)


def session_state(turn, last_task):
    task_id = turn["task_id"]
    return {"id": turn["id"], "task_id": task_id, "last_task_id": task_id or last_task}


def clip(value, budget):
    return value.encode("utf-8")[:budget].decode("utf-8", errors="ignore")


def excerpt(value, budget, head_percent=50):
    encoded = value.encode("utf-8")
    if len(encoded) <= budget:
        return value
    separator = " … "
    available = budget - len(separator.encode("utf-8"))
    if available < 2:
        return clip(value, budget)
    tail = max(1, available * (100 - head_percent) // 100)
    return clip(value, available - tail) + separator + encoded[-tail:].decode("utf-8", errors="ignore")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def write_json(path, value):
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_excerpt(value, budget):
    if len(json_text(value).encode("utf-8")) - 2 <= budget:
        return value
    low, high = 0, min(len(value.encode("utf-8")), budget)
    best = ""
    while low <= high:
        middle = (low + high) // 2
        preview = excerpt(value, middle)
        if len(json_text(preview).encode("utf-8")) - 2 <= budget:
            best = preview
            low = middle + 1
        else:
            high = middle - 1
    return best


def text_field(value, label, limit, required=False):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    value = value.strip()
    if (required and not value) or len(value.encode("utf-8")) > limit:
        raise ValueError(f"{label} must fit in {limit} UTF-8 bytes")
    if "\x00" in value:
        raise ValueError(f"{label} contains a null byte")
    return value


def items(value, label, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"{label} must be a list of up to {limit} items")
    return value


def fields(value, allowed, label):
    if not isinstance(value, dict) or value.keys() - set(allowed):
        raise ValueError(f"Invalid {label} fields")
    return value


def estimate_timestamp(value, *, stored=False):
    stamp = text_field(value, "run_estimate timestamp", 40, True)
    if stamp.endswith("Z") or (stored and stamp.endswith("z")):
        stamp = stamp[:-1] + "+00:00"
    try:
        at = datetime.fromisoformat(stamp)
        offset = at.utcoffset()
        if offset is not None and (not stored or offset == timedelta(0)):
            return at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ValueError("run_estimate requires an ISO 8601 timestamp with a time zone")


def estimate_sample(value, *, stored=False):
    sample = fields(value, ("at", "completed"), "run_estimate sample")
    completed = sample.get("completed")
    if type(completed) is not int:
        raise ValueError("run_estimate sample completed must be an integer")
    return estimate_timestamp(sample.get("at"), stored=stored), completed


def estimate_window(estimate, *, stored=False):
    kind, unit, total = (estimate.get(key) for key in ("kind", "unit", "total"))
    if kind not in RUN_ESTIMATE_KINDS or unit not in RUN_ESTIMATE_UNITS:
        raise ValueError("run_estimate requires a training or evaluation run and a step, sample, or batch unit")
    if type(total) is not int or not 0 < total < 2**53:
        raise ValueError("run_estimate total must be a positive safe integer")
    start_at, start_completed = estimate_sample(estimate.get("start"), stored=stored)
    latest_at, latest_completed = estimate_sample(estimate.get("latest"), stored=stored)
    if not 0 <= start_completed < latest_completed < total or latest_at <= start_at:
        raise ValueError("run_estimate requires advancing times and progress below the total")
    return start_at, start_completed, latest_at, latest_completed


def normalize_run_estimate(value):
    estimate = fields(value, RUN_ESTIMATE_INPUTS, "run_estimate")
    start_at, start_completed, latest_at, latest_completed = estimate_window(estimate)
    source = text_field(estimate.get("source"), "run_estimate source", 250, True)
    elapsed = (latest_at - start_at).total_seconds()
    progress = latest_completed - start_completed
    try:
        rate = progress / elapsed
        remaining = timedelta(seconds=(estimate["total"] - latest_completed) * elapsed / progress)
        finish = latest_at + max(remaining, datetime.resolution)
    except OverflowError as error:
        raise ValueError("run_estimate exceeds the supported time or progress range") from error
    return {
        "kind": estimate["kind"], "unit": estimate["unit"], "total": estimate["total"],
        "start": {"at": start_at.isoformat(), "completed": start_completed},
        "latest": {"at": latest_at.isoformat(), "completed": latest_completed},
        "rate": rate, "finish_at": finish.isoformat(), "source": source,
    }


def reply_fences(reply):
    opening = None
    for line in REPLY_FENCE.finditer(reply):
        indent, marker, info = line.groups()
        if opening is None:
            if marker[0] != "`" or "`" not in info:
                opening = line
        elif marker[0] == opening[2][0] and len(marker) >= len(opening[2]) and not info.strip():
            body = reply[opening.end():line.start()].strip()
            yield opening[3].strip().casefold(), body, line.end(), indent == opening[1] == ""
            opening = None


def ordinary_update(body):
    if not body.startswith("{") or len(body.encode("utf-8")) > MAX_UPDATE_BYTES:
        return None
    try:
        delta = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if (delta.keys() <= UPDATE_FIELDS and {"status", "summary"} <= delta.keys()
            and len(delta.keys() & {"task_id", "new_task"}) == 1):
        return delta
    return None


def parse_reply_update(reply):
    fences = list(reply_fences(reply))
    explicit = [body for tag, body, _, _ in fences if tag == "agent-state"]
    if explicit:
        if len(explicit) != 1 or len(explicit[0].encode("utf-8")) > MAX_UPDATE_BYTES:
            raise ValueError("Expected one bounded agent-state block")
        return fields(json.loads(explicit[0]), UPDATE_FIELDS, "update")

    generic = [(body, end) for tag, body, end, flush_left in fences if tag in {"json", ""} and flush_left]
    if not generic or reply[generic[-1][1]:].strip():
        return ordinary_update(reply.strip())
    delta = ordinary_update(generic[-1][0])
    if delta is not None and any(ordinary_update(body) is not None for body, _ in generic[:-1]):
        raise ValueError("Expected one task update in the final reply")
    return delta


def recent_items(previous, current, limit):
    new = dict.fromkeys(current)
    return ([item for item in previous if item not in new] + list(new))[-limit:]


def aliases(value):
    return [text_field(entry, "alias", 80, True) for entry in items(value, "aliases", 8)]


def terms(text):
    lowered = text.casefold()
    words = set(re.findall(r"[a-z0-9][a-z0-9_-]+", lowered))
    for span in re.findall(r"[\u3400-\u9fff]+", lowered):
        words.update(span[i:i + 2] for i in range(len(span) - 1))
    return words


def overlap(query_terms, row):
    primary = " ".join([row["id"], row["title"], *row.get("aliases", [])])
    return 3 * len(query_terms & terms(primary)) + len(query_terms & terms(row.get("summary", "")))


def local_path(root, value):
    value = text_field(value, "workspace path", 450, True)
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("Workspace paths must be relative")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root) or not resolved.exists():
        raise ValueError("Workspace path must exist inside this workspace")
    relative = resolved.relative_to(root)
    for part in relative.parts:
        name = part.casefold()
        if name in {".ssh", ".git", ".gnupg", ".aws", "auth.json", "credentials.json"} or (
            name == ".env" or name.startswith(".env.")
        ):
            raise ValueError("Sensitive paths cannot be registered")
    return relative.as_posix()


class TaskMatch(NamedTuple):
    task: Optional[dict] = None
    reason: Optional[str] = None
    choices: tuple[dict, ...] = ()
    project_topic: bool = False

    @property
    def task_id(self):
        return self.task["id"] if self.task else None

    @property
    def project_only(self):
        return self.project_topic or bool(self.reason)


def selected_task(row):
    if row["status"] == "to_verify":
        return TaskMatch(reason="to_verify", choices=(row,))
    return TaskMatch(task=row)


def task_choice_context(match):
    instructions = {
        "unknown_id": "The task reference was not found.",
        "needs_choice": "Task association is uncertain. Treat the candidates as search leads.",
        "to_verify": "This historic item still needs evidence before it can be treated as a verified task.",
    }
    choices = []
    for row in match.choices:
        choice = {"title": json_excerpt(row["title"], 130), "status": row["status"]}
        if "id" in row:
            choice["id"] = row["id"]
        if row.get("summary"):
            choice["summary"] = json_excerpt(row["summary"], 120)
        if row.get("next"):
            choice["next"] = json_excerpt(row["next"], 85)
        choices.append(choice)
    context = instructions[match.reason]
    if choices:
        context += "\nTask candidates " + json_text(choices)
    return {
        "context": context, "task_resolution": match.reason, "task_candidates": choices,
    }


class Workspace:
    def __init__(self, root):
        self.root = root.resolve(strict=True)
        self.agent = state_directory(self.root)
        self.workspace_id = self._registration_id()

    def _registration_id(self):
        if self.agent.is_symlink():
            raise ValueError("Workspace records must be in a real directory")
        manifest = read_json(self.file("workspace.json"))
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1 or not manifest.get("workspace_id"):
            raise ValueError("Unsupported workspace manifest")
        return manifest["workspace_id"]

    def file(self, *parts):
        path = self.agent.joinpath(*parts)
        if not path.resolve().is_relative_to(self.agent):
            raise ValueError("Record path leaves the workspace data directory")
        return path

    @contextmanager
    def lock(self):
        import fcntl

        # Lifecycle commands can move the data directory and its runtime lock.
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            if self._registration_id() != self.workspace_id:
                raise ValueError("Workspace registration changed")
            path = self.file("_runtime", "lock")
            path.parent.mkdir(exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.reconcile()
                yield
        finally:
            os.close(fd)

    def owns_cwd(self, cwd):
        for directory in (cwd, *cwd.parents):
            if directory == self.root:
                return True
            if has_registration(directory):
                return False
        return False

    def task_file(self, task_id):
        return self.file("task", task_id, "state.json")

    def find_task(self, query, previous=None):
        return self.match_task(query, previous).task

    def read_context_json(self, path, expected):
        value = read_json(path)
        if not isinstance(value, expected):
            raise ValueError(f"Expected a JSON {expected.__name__} in {path}")
        return value

    def memory_index(self):
        return self.read_context_json(self.file("memory_index", "index.json"), list)

    def match_task(self, query, previous=None, *, memories=None):
        query = prompt_text(query)
        if PAUSE_CONTINUATION.match(query) or CREATE_TASK.match(query):
            return TaskMatch()
        continuation = CONTINUE.match(query)
        requested_task = query[continuation.end():] if continuation else query
        target = task_phrase(requested_task)
        index = self.read_context_json(self.file("task_abstract", "tasks.json"), list)
        query_terms = terms(query)
        explicit = [record for record in index if record["id"].casefold() in query_terms]
        mentioned_ids = {term for term in query_terms if TASK_REFERENCE.fullmatch(term)}
        mentioned_ids.update(record["id"].casefold() for record in explicit)
        if mentioned_ids:
            if len(mentioned_ids) == 1 and len(explicit) == 1:
                return TaskMatch(task=explicit[0])
            return TaskMatch(reason="needs_choice" if len(mentioned_ids) > 1 else "unknown_id",
                             choices=tuple(explicit[:MAX_TASK_CHOICES]))
        if continuation and target in BARE_CONTINUATION:
            prior = next((row for row in index if row["id"] == previous), None)
            if prior:
                return TaskMatch(task=prior)
            active = [row for row in index if row["status"] in {"in_progress", "waiting", "blocked"}]
            if len(active) == 1:
                return TaskMatch(task=active[0])
            return TaskMatch(reason="needs_choice", choices=tuple(active[:MAX_TASK_CHOICES]))
        pending = self.file("history-todo", "to-verify.json")
        if pending.is_file():
            index.extend(self.read_context_json(pending, list))
        if target:
            exact = [row for row in index if target in topic_names(row)]
            if exact:
                if len(exact) == 1:
                    return selected_task(exact[0])
                return TaskMatch(reason="needs_choice", choices=tuple(exact[:MAX_TASK_CHOICES]))

        status_change = STATUS_CHANGE.search(requested_task)
        if status_change:
            subject = re.split(r"[。！？!?\r\n]|\.\s+", requested_task[:status_change.start()])[-1]
            query_terms = terms(subject)
        scores = []
        for row in index:
            title = " ".join([row["title"], *row.get("aliases", [])])
            hits = len(query_terms & terms(title))
            if hits:
                scores.append((hits, len(query_terms & terms(row.get("summary", ""))), row))
        ranked = nlargest(MAX_TASK_CHOICES, scores, key=lambda match: match[:2])
        if ranked and target and not continuation and not status_change:
            if memories is None:
                memories = self.memory_index()
            if any(row["state"] == "active" and row["task_id"] is None and target in topic_names(row)
                   for row in memories):
                return TaskMatch(project_topic=True)
        if ranked and ranked[0][0] >= 2 and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
            return selected_task(ranked[0][2])
        if len(ranked) > 1 or status_change or continuation:
            return TaskMatch(reason="needs_choice", choices=tuple(row for _, _, row in ranked))
        return TaskMatch()

    def shortlist(self, query, task_id=None, *, project_only=False, memories=None):
        query = prompt_text(query)
        if PAUSE_CONTINUATION.match(query):
            return []
        if memories is None:
            memories = self.memory_index()
        query_terms = terms(query)
        phrase = task_phrase(query)
        scoped = task_id is not None or project_only
        scored = []
        for row in memories:
            if row["state"] != "active":
                continue
            owner = row["task_id"]
            linked = owner is not None and owner == task_id
            if scoped and not linked:
                if owner is not None:
                    continue
                if row["id"].casefold() not in query_terms and not any(
                    name and name in phrase for name in topic_names(row)
                ):
                    continue
            score = overlap(query_terms, row)
            if linked or score >= 3:
                scored.append((score + (4 if linked else 0), row))
        return [
            {
                "id": row["id"], "title": clip(row["title"], 100),
                "summary": clip(row["summary"], 180), "task_id": row["task_id"],
            }
            for _, row in sorted(scored, key=lambda pair: (-pair[0], pair[1]["id"]))[:MAX_CANDIDATES]
        ]

    def lookup(self, query, previous=None):
        query = prompt_text(query)
        if PAUSE_CONTINUATION.match(query):
            return TaskMatch(), []
        memories = self.memory_index()
        match = self.match_task(query, previous, memories=memories)
        return match, self.shortlist(query, match.task_id, project_only=match.project_only, memories=memories)

    def context(self, query, previous=None, picks=None):
        match, candidates = self.lookup(query, previous)
        return self.render_context(match, candidates, picks)

    def selection_file(self, query, task_id, session_key):
        if session_key is not None:
            scope = ("session", session_key)
        elif task_id is not None:
            scope = ("task", task_id)
        else:
            return None
        return self.file("_runtime", "selections", f"{digest(*scope, query)}.json")

    def prompt_context(self, query, last_task, session_key, turn_id):
        match, candidates = self.lookup(query, last_task)
        task_id = match.task_id
        guidance = WRITE_GUIDANCE.format(turn=turn_id)
        if match.reason:
            return {**self.render_context(match, candidates, None, guidance), "selection": "local"}, []
        signature = selection_signature(task_id, candidates)
        considered = []
        picks = None
        source = "local"
        for scope in (session_key, None):
            path = self.selection_file(query, task_id, scope)
            if path is None or not path.is_file():
                continue
            considered.append(path)
            try:
                prepared = read_json(path)
                if not isinstance(prepared, dict) or prepared.get("signature") != signature:
                    continue
                validate_picks(prepared.get("picks"), [row["id"] for row in candidates])
            except ValueError:
                continue
            picks = prepared["picks"]
            source = "prepared"
            break
        if picks is None:
            picks = rerank(query, candidates)
            if picks is not None:
                source = "ranker"
            elif considered:
                source = "reselected"
        matched = self.render_context(match, candidates, picks, guidance)
        return {**matched, "selection": source}, considered

    def read_memory_preview(self, path):
        with path.open("rb") as handle:
            return handle.read(MAX_MEMORY_CONTENT_BYTES)

    def render_context(self, match, candidates, picks, guidance=""):
        task_id = match.task_id
        candidate_ids = [row["id"] for row in candidates]
        if picks is None:
            linked = [row["id"] for row in candidates if row["task_id"] == task_id and task_id]
            project = [row["id"] for row in candidates if row["task_id"] is None]
            if linked and project:
                linked = [linked[0], project[0]]
            picks = (linked or candidate_ids)[:MAX_MEMORIES]
        validate_picks(picks, candidate_ids)

        memories = []
        for memory_id in picks:
            record = self.read_context_json(self.file("memory_index", f"{memory_id}.json"), dict)
            source = ", ".join(clip(path, 60) for path in record["evidence"][:2])
            scope = "Project note" if record["task_id"] is None else "Memory"
            label = f"{scope} {memory_id} ({record['source_event']}, {source or 'journal'}): "
            content = self.read_memory_preview(self.file("memory", f"{memory_id}.md")).decode("utf-8", errors="ignore").strip()
            capacity = min(len(content.encode("utf-8")), MAX_MEMORY_PREVIEW_BYTES)
            memories.append((memory_id, label, content, capacity))

        choice = task_choice_context(match) if match.reason else {}
        parts = [part for part in (REPLY_GUIDANCE if guidance or choice else "", guidance, choice.pop("context", "")) if part]
        # Count one newline per section and give back the last newline, which join omits.
        remaining = MAX_CONTEXT_BYTES + 1 - sum(len(part.encode("utf-8")) + 1 for part in parts)
        memory_labels = sum(len(label.encode("utf-8")) + 1 for _, label, _, _ in memories)
        memory_reserve = sum(min(capacity, PREFERRED_MEMORY_PREVIEW_BYTES) for _, _, _, capacity in memories)
        revision = None
        if task_id:
            detail = self.read_context_json(self.task_file(task_id), dict)
            revision = detail["revision"]
            brief = {
                "id": task_id, "title": clip(detail["title"], 125), "revision": revision,
                "status": detail["status"], "goal": clip(detail["goal"], 170),
                "acceptance": clip(detail["acceptance"], 165), "next": clip(detail["next"], 195),
                "recent": [
                    {"client": row["client"], "summary": excerpt(row["summary"], 400)}
                    for row in detail["recent"]
                ],
                "verification": clip(detail["verification"], 150),
                "evidence": [clip(value, 85) for value in detail["evidence"][-3:]],
            }
            if detail["status"] == "in_progress" and detail.get("run_estimate"):
                estimate = detail["run_estimate"]
                brief["run_estimate"] = {key: estimate[key] for key in ("kind", "unit", "total", "latest", "finish_at")}
            task_segment = "Current task " + json_text(brief)
            task_budget = remaining - memory_labels - memory_reserve - 1
            for optional in ("run_estimate", "goal", "acceptance", "verification", "evidence"):
                if len(task_segment.encode("utf-8")) <= task_budget:
                    break
                brief.pop(optional, None)
                task_segment = "Current task " + json_text(brief)
            if len(task_segment.encode("utf-8")) > task_budget:
                brief["title"] = json_excerpt(brief["title"], 100)
                brief["next"] = json_excerpt(detail["next"], 150)
                for entry in brief["recent"]:
                    entry["summary"] = ""
                text_budget = task_budget - len(("Current task " + json_text(brief)).encode("utf-8"))
                for count, (entry, source) in enumerate(zip(brief["recent"], detail["recent"])):
                    share = text_budget // (len(brief["recent"]) - count)
                    entry["summary"] = json_excerpt(source["summary"], share)
                    text_budget -= len(json_text(entry["summary"]).encode("utf-8")) - 2
                task_segment = "Current task " + json_text(brief)
            parts.append(task_segment)
            remaining -= len(task_segment.encode("utf-8")) + 1

        path_ids = []
        path_segments = []
        remaining -= memory_labels
        if task_id:
            for path_id in detail["path_ids"][-2:]:
                record = self.read_context_json(self.file("path_index", f"{path_id}.json"), dict)
                address = f"{record['host']}:{record['path']}" if record.get("host") else record["path"]
                segment = f"Path {path_id}: {clip(address, 150)} ({clip(record['purpose'], 90)})"
                size = len(segment.encode("utf-8")) + 1
                if size <= remaining - memory_reserve:
                    path_segments.append(segment)
                    path_ids.append(path_id)
                    remaining -= size

        memory_ids = []
        for index, (memory_id, label, content, capacity) in enumerate(memories):
            later_capacity = sum(size for _, _, _, size in memories[index + 1:])
            share = max(remaining // (len(memories) - index), remaining - later_capacity)
            preview = excerpt(content, min(capacity, share), head_percent=75)
            parts.append(label + preview)
            memory_ids.append(memory_id)
            remaining -= len(preview.encode("utf-8"))

        return {
            **choice,
            "task_id": task_id, "revision": revision, "memory_ids": memory_ids, "path_ids": path_ids,
            "context": "\n".join([*parts, *path_segments]),
        }

    def normalize_paths(self, raw, evidence):
        paths = {}
        for value in evidence:
            key = ("local", "", value)
            paths[key] = {"kind": "local", "path": value, "purpose": ""}
        for row in items(raw, "paths", 6):
            fields(row, ("path", "purpose", "host"), "path")
            purpose = text_field(row.get("purpose", ""), "purpose", 250, True)
            host = text_field(row.get("host", ""), "SSH host", 100)
            if host:
                path = text_field(row.get("path"), "remote path", 450, True)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
                    raise ValueError("SSH host must be a host alias")
                if not path.startswith("/") or ".." in PurePosixPath(path).parts:
                    raise ValueError("SSH paths must be absolute")
                path = PurePosixPath(path).as_posix()
                key = ("ssh", host, path)
                paths[key] = {"kind": "ssh", "path": path, "host": host, "purpose": purpose}
            else:
                path = local_path(self.root, row.get("path"))
                key = ("local", "", path)
                paths[key] = {"kind": "local", "path": path, "purpose": purpose}
        return [{"id": "P-" + digest(*key)[:12].upper(), **row} for key, row in paths.items()]

    def normalize_memory(self, raw, turn, task_id, evidence):
        records = []
        replaced = set()
        index = read_json(self.file("memory_index", "index.json"))
        active = {row["id"]: row for row in index if row["state"] == "active"}
        for n, row in enumerate(items(raw, "memory", 3)):
            fields(row, ("title", "content", "aliases", "supersedes", "evidence"), "memory")
            title = text_field(row.get("title"), "memory title", 180, True)
            content = text_field(row.get("content"), "memory content", MAX_MEMORY_CONTENT_BYTES, True)
            source_paths = list(dict.fromkeys(
                local_path(self.root, path) for path in items(row.get("evidence", evidence), "memory evidence", 5)
            ))
            supersedes = row.get("supersedes")
            replacements = memory_replacements(supersedes)
            for target in replacements:
                if not isinstance(target, str) or target not in active or target in replaced:
                    raise ValueError("supersedes must identify distinct active memories")
                replaced.add(target)
            content_hash = digest(content)
            scope = [note for note in active.values() if note["task_id"] == task_id and note["id"] not in replaced]
            scope.extend(records)
            matching_title = [note for note in scope if task_phrase(note["title"]) == task_phrase(title)]
            same_content = any(note["content_hash"] == content_hash for note in scope)
            if any(note["content_hash"] != content_hash for note in matching_title) or (
                replacements and (matching_title or same_content)
            ):
                raise ValueError("Use candidates to find the current memory and include its ID in supersedes")
            if same_content:
                continue
            records.append({
                "id": "M-" + digest(turn["id"], str(n))[:12].upper(), "title": title, "content": content,
                "summary": clip(content, 200), "content_hash": content_hash,
                "aliases": aliases(row.get("aliases", [])), "supersedes": supersedes,
                "source_event": turn["id"], "task_id": task_id, "evidence": source_paths,
                "state": "active",
            })
        return records

    def prepare_update(self, turn, reply):
        delta = parse_reply_update(reply)
        return self.prepare_delta(turn, delta) if delta is not None else None

    def prepare_delta(self, turn, delta):
        fields(delta, UPDATE_FIELDS, "update")
        attribution = {key: turn[key] for key in ("id", "client", "session_id", "session_key")}
        if delta.keys() == {"memory"}:
            memory = self.normalize_memory(delta["memory"], turn, None, [])
            if not memory:
                return None
            return {**attribution, "at": now(), "task_id": None, "paths": [], "memory": memory}

        if (turn.get("prompt_snapshot") or {}).get("task_resolution"):
            raise ValueError("Resolve the task selection before changing task state, or save a project note")
        if ("task_id" in delta) == ("new_task" in delta):
            raise ValueError("Specify task_id or new_task")
        status = delta.get("status")
        if status not in STATES:
            raise ValueError("Unknown task status")
        summary = text_field(delta.get("summary"), "summary", 850, True)
        next_step = text_field(delta.get("next", ""), "next", 550)
        verification = text_field(delta.get("verification", ""), "verification", 450)
        evidence = list(dict.fromkeys(
            local_path(self.root, path) for path in items(delta.get("evidence", []), "evidence", 5)
        ))
        if status == "done" and not (evidence or verification):
            raise ValueError("A completed task needs evidence or a verification result")

        if "new_task" in delta:
            if turn["task_id"]:
                raise ValueError("This turn is bound to an existing task")
            new = fields(delta["new_task"], ("title", "goal", "acceptance", "aliases"), "new_task")
            task_id = "T-" + digest(turn["id"])[:12].upper()
            state = {
                "id": task_id, "title": text_field(new.get("title"), "title", 160, True),
                "goal": text_field(new.get("goal"), "goal", 480, True),
                "acceptance": text_field(new.get("acceptance", ""), "acceptance", 420),
                "aliases": aliases(new.get("aliases", [])), "revision": 0,
                "recent": [], "evidence": [], "path_ids": [],
            }
        else:
            task_id = delta["task_id"]
            if not isinstance(task_id, str) or not NAME.fullmatch(task_id) or task_id != turn["task_id"]:
                raise ValueError("Update must target the task selected for the current turn")
            state = read_json(self.task_file(task_id))
            if state["revision"] != turn["base_revision"]:
                return "conflict"

        if delta.get("run_estimate") is not None:
            if status != "in_progress":
                raise ValueError("run_estimate requires an in-progress task")
            state["run_estimate"] = normalize_run_estimate(delta["run_estimate"])
        elif status != "in_progress" or "run_estimate" in delta:
            state.pop("run_estimate", None)

        paths = self.normalize_paths(delta.get("paths", []), evidence)
        memory = self.normalize_memory(delta.get("memory", []), turn, task_id, evidence)
        revision = state["revision"] + 1
        state.update(
            status=status, next=next_step, revision=revision, verification=verification,
            updated_at=now(),
            recent=[*state["recent"][-1:], {"client": turn["client"], "summary": summary}],
            evidence=recent_items(state["evidence"], evidence, 8),
            path_ids=recent_items(state["path_ids"], (entry["id"] for entry in paths), 12),
        )
        return {
            **attribution,
            "at": now(), "task_id": task_id, "revision": revision, "summary": summary,
            "evidence": evidence, "verification": verification,
            "paths": paths, "memory": memory, "state": state,
        }

    def project_views(self):
        tasks, sessions = [], {}
        status = {value: [] for value in STATES}
        for path in sorted(self.file("task").glob("*/state.json")):
            state = read_json(self.file(*path.relative_to(self.agent).parts))
            brief = {key: state[key] for key in ("id", "title", "status", "aliases", "next", "revision")}
            brief.update(summary=state["recent"][-1]["summary"], path=path.relative_to(self.root).as_posix())
            if state["status"] == "in_progress" and state.get("run_estimate"):
                brief["run_estimate"] = state["run_estimate"]
            tasks.append(brief)
            status[state["status"]].append({key: brief[key] for key in ("id", "title", "next", "revision")})
            for file in sorted(path.parent.glob("sessions/*/*.json")):
                record = read_json(self.file(*file.relative_to(self.agent).parts))
                session = sessions.setdefault(record["session_key"], {
                    "client": record["client"], "session_id": record["session_id"], "entries": [],
                })
                session["entries"].append({
                    "task_id": state["id"], "summary": record["summary"], "revision": record["revision"],
                    "path": file.relative_to(self.root).as_posix(),
                })
        write_json(self.file("task_abstract", "tasks.json"), tasks)
        write_json(self.file("task_abstract", "sessions.json"), sessions)
        write_json(self.file("history-todo", "status.json"), status)

    def project_memory(self):
        memory = [
            read_json(self.file("memory_index", path.name))
            for path in sorted(self.file("memory_index").glob("M-*.json"))
        ]
        write_json(self.file("memory_index", "index.json"), memory)

    def materialize(self, record):
        task_id = record["task_id"]
        for path in record["paths"]:
            target = self.file("path_index", f"{path['id']}.json")
            previous = read_json(target) if target.exists() else {}
            entry = {**previous, **path}
            entry.update(
                purpose=path["purpose"] or previous.get("purpose", "Task evidence"),
                seen_at=record["at"], source_event=record["id"],
                state="declared" if path["kind"] == "ssh" else "observed",
                task_ids=list(dict.fromkeys([*previous.get("task_ids", []), task_id]))[-20:],
            )
            write_json(target, entry)
        for memory in record["memory"]:
            metadata = {key: value for key, value in memory.items() if key != "content"}
            metadata["created_at"] = record["at"]
            for memory_id in memory_replacements(memory["supersedes"]):
                target = self.file("memory_index", f"{memory_id}.json")
                old = read_json(target)
                old.update(state="superseded", replaced_by=memory["id"])
                write_json(target, old)
            atomic_text(self.file("memory", f"{memory['id']}.md"), memory["content"] + "\n")
            write_json(self.file("memory_index", f"{memory['id']}.json"), metadata)
        if task_id is None:
            return
        session_record = {key: value for key, value in record.items() if key != "state"}
        write_json(
            self.file("task", task_id, "sessions", record["session_key"], f"{record['revision']:08d}.json"),
            session_record,
        )
        write_json(self.task_file(task_id), record["state"])

    def checkpoint(self):
        path = self.file("_runtime", "checkpoint.json")
        return read_json(path)["sequence"] if path.exists() else 0

    def reconcile(self):
        last = self.checkpoint()
        for file in sorted(self.file("_journal").glob("*.json")):
            sequence = int(file.name.split("-", 1)[0])
            if sequence <= last:
                continue
            if sequence != last + 1:
                raise ValueError("Workspace journal sequence gap")
            record = read_json(self.file("_journal", file.name))
            self.publish_update(record, sequence)
            last = sequence

    def commit_update(self, record):
        sequence = self.checkpoint() + 1
        write_json(self.file("_journal", f"{sequence:016d}-{record['id']}.json"), record)
        self.publish_update(record, sequence)

    def publish_update(self, record, sequence):
        self.materialize(record)
        if record["task_id"] is not None:
            self.project_views()
        self.project_memory()
        write_json(self.file("_runtime", "checkpoint.json"), {"sequence": sequence})

    def recorded_update(self, turn_id):
        previous = next(self.file("_journal").glob(f"*-{turn_id}.json"), None)
        return read_json(self.file("_journal", previous.name)) if previous else None

    def save_update(self, turn, reply):
        previous = self.recorded_update(turn["id"])
        if previous is not None:
            return "replayed", previous["task_id"]
        record = self.prepare_update(turn, reply)
        if record is None or record == "conflict":
            return (record or "no_change"), turn["task_id"]
        self.commit_update(record)
        return "applied", record["task_id"]

    def finish_turn(self, turn_path, turn, session_path, previous, outcome, task_id):
        turn.update(stage=outcome, task_id=task_id)
        write_json(turn_path, turn)
        if previous.get("id") == turn["id"]:
            last_task = previous.get("last_task_id", previous.get("task_id"))
            write_json(session_path, session_state(turn, last_task))

    def record_update(self, turn_id, delta, cwd):
        if not TURN_REFERENCE.fullmatch(turn_id) or not self.owns_cwd(cwd.resolve()):
            raise ValueError("Use the current project's recording command")
        with self.lock():
            turn_path = self.file("_runtime", "turns", f"{turn_id}.json")
            if not turn_path.is_file():
                raise ValueError("Recording turn was not found in this workspace")
            turn = read_json(turn_path)
            manifest = read_json(self.root / ".workspace-agent/install.json")
            if (turn.get("writeback") != "tool" or manifest["workspace_id"] != self.workspace_id
                    or turn["client"] not in manifest["clients"]):
                raise ValueError("Recording is not enabled for this turn")
            session_path = self.file("_runtime", "sessions", f"{turn['session_key']}.json")
            previous = read_json(session_path) if session_path.is_file() else {}
            written = self.recorded_update(turn_id)
            if written is not None:
                self.finish_turn(turn_path, turn, session_path, previous, "applied", written["task_id"])
                return "replayed"
            if turn["stage"] != "submitted" or previous.get("id") != turn_id:
                raise ValueError("Recording turn is no longer current")
            record = self.prepare_delta(turn, delta)
            if record is None or record == "conflict":
                return record or "no_change"
            self.commit_update(record)
            self.finish_turn(turn_path, turn, session_path, previous, "applied", record["task_id"])
            return "applied"

    def hook(self, client, payload):
        cwd = Path(payload["cwd"]).resolve()
        if not self.owns_cwd(cwd):
            return {}
        event, session_id = payload["hook_event_name"], payload["session_id"]
        session_key = digest(client, session_id)
        session_path = self.file("_runtime", "sessions", f"{session_key}.json")
        native_turn = payload.get("turn_id")
        reference = (
            self.file("_runtime", "turn_refs", f"{digest(session_key, native_turn)}.json")
            if native_turn else session_path
        )
        context, detail = "", {}
        with self.lock():
            previous = read_json(session_path) if session_path.exists() else {}
            last_task = previous.get("last_task_id", previous.get("task_id"))
            turn = {}
            if event == "SessionStart":
                context = "Workspace Agent loads the relevant project records when you submit a request."
                if self.file("OVERVIEW.md").is_file():
                    context += f" The sourced project overview is available at {self.agent.name}/OVERVIEW.md."
            elif event == "UserPromptSubmit":
                raw_query = payload.get("prompt") or ""
                prompt_id = payload.get("message_id")
                turn_id = (
                    digest(session_key, native_turn or "", prompt_id or digest(raw_query))
                    if native_turn or prompt_id else uuid.uuid4().hex
                )
                turn_path = self.file("_runtime", "turns", f"{turn_id}.json")
                considered = []
                if turn_path.exists():
                    turn = read_json(turn_path)
                    snapshot = turn.get("prompt_snapshot")
                    detail["duplicate"] = True
                    # Only repair publication if the saved predecessor is still current.
                    publish = (snapshot is not None and turn["stage"] == "submitted"
                               and previous.get("id") == turn["previous_turn_id"])
                else:
                    snapshot, considered = self.prompt_context(prompt_text(raw_query), last_task, session_key, turn_id)
                    turn = {
                        "id": turn_id, "client": client, "session_key": session_key, "session_id": session_id,
                        "task_id": snapshot["task_id"], "base_revision": snapshot["revision"],
                        "stage": "submitted", "writeback": "tool", "at": now(), "previous_turn_id": previous.get("id"),
                        "prompt_snapshot": snapshot,
                    }
                    write_json(turn_path, turn)
                    publish = True
                if publish:
                    active = session_state(turn, last_task)
                    if native_turn:
                        write_json(reference, active)
                    write_json(session_path, active)
                for path in considered:
                    path.unlink(missing_ok=True)
                if snapshot is not None:
                    context = snapshot["context"]
                    detail.update(task_id=snapshot["task_id"], base_revision=snapshot["revision"],
                                  memory_ids=snapshot["memory_ids"], path_ids=snapshot["path_ids"],
                                  selection=snapshot["selection"])
                    if snapshot.get("task_resolution"):
                        detail["task_resolution"] = snapshot["task_resolution"]
            elif event in {"Stop", "StopFailure", "Interrupt"}:
                active = read_json(reference) if reference.exists() else {}
                if active:
                    turn_path = self.file("_runtime", "turns", f"{active['id']}.json")
                    turn = read_json(turn_path)
                    outcome = turn["stage"]
                    if outcome == "submitted":
                        outcome = "no_change" if event == "Stop" else "interrupted"
                        task_id = turn["task_id"]
                        private = turn.get("writeback") == "tool"
                        if private and native_turn:
                            written = self.recorded_update(turn["id"])
                            if written is not None:
                                outcome, task_id = "applied", written["task_id"]
                        elif not private and event == "Stop":
                            try:
                                outcome, task_id = self.save_update(turn, payload.get("last_assistant_message") or "")
                            except ValueError as exc:
                                outcome = "rejected"
                                detail["error"] = str(exc)
                        # A delayed Stop without a native ID can point at a later tool-recording turn.
                        if native_turn or not private:
                            self.finish_turn(turn_path, turn, session_path, previous, outcome, task_id)
                    elif turn.get("writeback") != "tool":
                        detail["duplicate"] = True
                    detail["outcome"] = outcome
                else:
                    detail["outcome"] = "missing_submit"
            else:
                return {}

            record = {
                "at": now(), "client": client, "event": event, "session_id": session_id,
                "native_turn": native_turn, "event_id": turn.get("id"), "task_id": turn.get("task_id"),
                "context_bytes": len(context.encode("utf-8")), **detail,
            }
            with self.file("_runtime", "hooks.jsonl").open("a", encoding="utf-8") as log:
                log.write(json_text(record) + "\n")
        if context:
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
        if detail.get("outcome") in {"rejected", "conflict"}:
            reason = detail.get("error") or "Task changed in another session"
            return {"systemMessage": f"Workspace Agent: {reason}. Progress was not applied."}
        return {}


def selection_signature(task_id, candidates):
    return digest(task_id or "", json_text(candidates))


def validate_picks(picks, candidate_ids):
    if not isinstance(picks, list) or len(picks) > MAX_MEMORIES or any(
        not isinstance(value, str) or value not in candidate_ids for value in picks
    ) or len(set(picks)) != len(picks):
        raise ValueError("Selection must contain up to two distinct candidate IDs")


def rerank(query, candidates):
    executable = os.environ.get("WORKSPACE_AGENT_RERANKER")
    if not executable or len(candidates) < 3:
        return None
    request = {"query": clip(query, 1200), "candidates": candidates, "limit": MAX_MEMORIES}
    try:
        result = subprocess.run(
            [executable], input=json_text(request), text=True, capture_output=True,
            timeout=3, check=True,
        )
        picks = json.loads(result.stdout)
        validate_picks(picks, [row["id"] for row in candidates])
        return picks
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def locate_workspace(cwd):
    for directory in (cwd, *cwd.parents):
        if has_registration(directory):
            return directory
    installed = Path(__file__).resolve().parent
    if installed.name == ".workspace-agent":
        return installed.parent
    raise ValueError("Pass --workspace or run inside an initialized workspace")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    event = commands.add_parser("hook")
    event.add_argument("client", choices=("codex", "claude"))
    record = commands.add_parser("record", help="Save a structured update for a submitted turn from stdin")
    record.add_argument("turn_id")
    for name in ("candidates", "context", "prepare-selection"):
        query = commands.add_parser(name)
        query.add_argument("query")
        query.add_argument("--client", choices=("codex", "claude"))
        query.add_argument("--session-id")
        if name != "candidates":
            query.add_argument("--picks", nargs="*", required=name == "prepare-selection")
    args = parser.parse_args()
    try:
        workspace = Workspace(args.workspace or locate_workspace(Path.cwd()))
        if args.command == "hook":
            response = workspace.hook(args.client, json.load(sys.stdin))
        elif args.command == "record":
            raw = sys.stdin.buffer.read(MAX_UPDATE_BYTES + 1)
            if len(raw) > MAX_UPDATE_BYTES:
                raise ValueError(f"Update must fit in {MAX_UPDATE_BYTES} UTF-8 bytes")
            delta = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
            response = {"outcome": workspace.record_update(args.turn_id, delta, Path.cwd())}
        else:
            if bool(args.client) != bool(args.session_id):
                parser.error("--client and --session-id must be provided together")
            query = prompt_text(args.query)
            session_key = digest(args.client, args.session_id) if args.client else None
            with workspace.lock():
                last_task = None
                if session_key is not None:
                    path = workspace.file("_runtime", "sessions", f"{session_key}.json")
                    session = read_json(path) if path.is_file() else {}
                    last_task = session.get("last_task_id", session.get("task_id"))
                match, candidates = workspace.lookup(query, last_task)
                task_id = match.task_id
                if args.command == "candidates":
                    response = candidates
                else:
                    if args.command == "prepare-selection":
                        if match.reason:
                            raise ValueError("Resolve the task selection before preparing memories")
                        path = workspace.selection_file(query, task_id, session_key)
                        if path is None:
                            raise ValueError("Select a specific task or provide --client and --session-id")
                    response = workspace.render_context(match, candidates, args.picks)
                    if args.command == "prepare-selection":
                        write_json(path, {"signature": selection_signature(task_id, candidates), "picks": args.picks})
        print(json.dumps(response, ensure_ascii=False))
    except (InstallError, OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        if args.command != "hook":
            parser.exit(1, f"Workspace Agent: {exc}\n")
        print(json.dumps({"systemMessage": f"Workspace Agent could not process the hook: {type(exc).__name__}"}))


if __name__ == "__main__":
    main()
