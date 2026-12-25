"""Import sourced history through the same task journal as client updates."""

import re

from install_workspace import InstallError, read_file, read_json as read_managed_json
from workspace_agent import STATES, Workspace, digest, local_path, read_json, task_phrase, write_json
from workspace_overview import as_list, clean, fields, source_ids


TO_VERIFY = "to_verify"
PENDING = "history-todo/to-verify.json"
KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def prepare(root, report):
    tasks = []
    keys, titles = set(), set()
    for row in report.tasks:
        fields(row, ("key", "title", "status", "summary", "next", "verification", "evidence", "sources"),
               "historical task")
        key = row.get("key")
        if not isinstance(key, str) or not KEY.fullmatch(key) or key in keys:
            raise InstallError("Use a unique, stable lowercase key for each historical task")
        title = clean(row.get("title"), "historical task title", 160)
        phrase = task_phrase(title)
        if not phrase or phrase in titles:
            raise InstallError("Give each historical task a distinct title")
        status = row.get("status")
        if status not in (*STATES, TO_VERIFY):
            raise InstallError("Use a task status or to_verify for historical work")
        refs = source_ids(row.get("sources", []), report.sources, "A historical task")
        sources = [
            {field: report.sources[ref][field] for field in ("kind", "label", "locator")}
            for ref in refs
        ]
        if not any(source["kind"] in {"codex", "t3"} for source in sources):
            raise InstallError("A historical task needs a matched conversation source")
        tasks.append({
            "key": key, "title": title, "status": status,
            "summary": clean(row.get("summary"), "historical task summary", 850),
            "next": clean(row.get("next", ""), "historical task next action", 550, optional=True),
            "verification": clean(row.get("verification", ""), "historical task verification", 450,
                                  optional=status == TO_VERIFY),
            "evidence": list(dict.fromkeys(
                local_path(root, value) for value in as_list(row.get("evidence", []), "evidence", 5)
            )),
            "sources": sources,
        })
        keys.add(key)
        titles.add(phrase)
    return tasks


def pending_items(path):
    file = read_file(path)
    if file is None:
        return []
    rows = read_managed_json(path, file, list)
    if any(
        not isinstance(row, dict) or row.get("status") != TO_VERIFY
        or not isinstance(row.get("key"), str) or not KEY.fullmatch(row["key"])
        or not isinstance(row.get("title"), str)
        for row in rows
    ) or len({row["key"] for row in rows}) != len(rows):
        raise InstallError(f"Invalid historical verification list: {path}")
    return rows


def apply(root, tasks):
    # The control command already holds the exclusive project lock.
    store = Workspace(root)
    store.reconcile()
    index = read_json(store.file("task_abstract", "tasks.json"))
    names = {task_phrase(name) for row in index for name in (row["title"], *row["aliases"])}
    pending_path = store.file(PENDING)
    previous = pending_items(pending_path)
    pending = {row["key"]: row for row in previous if task_phrase(row["title"]) not in names}
    records = []
    skipped = []
    for task in tasks:
        key, title = task["key"], task["title"]
        name = task_phrase(title)
        event_id = digest("history-import", store.workspace_id, key)
        task_id = "T-" + digest(event_id)[:12].upper()
        tracked = name in names or store.task_file(task_id).exists()
        matching_pending = [
            other for other, row in pending.items() if other == key or task_phrase(row["title"]) == name
        ]
        if not tracked and task["status"] == TO_VERIFY:
            if not matching_pending:
                pending[key] = task
            continue
        for other in matching_pending:
            del pending[other]
        if tracked:
            skipped.append(key)
            continue

        session_id = f"history:{key}"
        turn = {
            "id": event_id, "client": "history", "session_id": session_id,
            "session_key": digest("history", store.workspace_id, session_id), "task_id": None,
        }
        delta = {field: task[field] for field in ("status", "summary", "next", "verification", "evidence")}
        delta["new_task"] = {"title": title, "goal": title}
        record = store.prepare_delta(turn, delta)
        record["sources"] = task["sources"]
        records.append(record)
        names.add(name)

    for record in records:
        store.commit_update(record)
    remaining = [pending[key] for key in sorted(pending)]
    if remaining != previous:
        write_json(pending_path, remaining)
    return {"created_task_ids": [record["task_id"] for record in records], "skipped_keys": skipped,
            "to_verify": len(remaining)}
