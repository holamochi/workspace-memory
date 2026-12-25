"""Read-only checks of the installed files and observed hook activity."""

from contextlib import redirect_stdout
from io import StringIO
import json
import re

import install_workspace as installer
import workspace_history as history
import workspace_overview as overview


ARCHIVE_NAME = re.compile(r"\d{8}T\d{6}Z-[a-z0-9_]+")


def read(root, relative, expected):
    path = root / relative
    file = installer.Plan(root).read(path)
    return installer.read_json(path, file, expected) if file else None


def archives(root):
    parent = root / ".workspace-agent-archives"
    if not installer.directory_exists(parent):
        return []
    result = []
    for item in sorted(parent.iterdir(), reverse=True)[:30]:
        if not ARCHIVE_NAME.fullmatch(item.name) or item.is_symlink() or not item.is_dir():
            continue
        plan = installer.Plan(item)
        directory = item / ".workspace-agent"
        try:
            registration = installer.state_directory(item) / "workspace.json"
            before, manifest = installer.load_manifest(plan, directory / "install.json", registration)
            if before is None or manifest["clients"]:
                raise installer.InstallError("Expected a detached workspace with an archive manifest")
            installer.check_workspace(plan, registration, manifest, fresh=False, doctor=True)
            installer.check_bundle(plan, directory, manifest["bundle"], fresh=False, doctor=True)
        except (installer.InstallError, OSError, ValueError) as exc:
            result.append({"name": item.name, "state": "incomplete", "detail": str(exc)})
        else:
            result.append({"name": item.name, "state": "present"})
    return result


def hook_sample(root, agent, clients):
    path = agent / "_runtime/hooks.jsonl"
    if not installer.Plan(root).check_dir(path.parent):
        return {client: {"state": "not_observed"} for client in clients}, 0
    if path.is_symlink():
        raise installer.InstallError("Hook audit is a symlink")
    if not path.is_file():
        return {client: {"state": "not_observed"} for client in clients}, 0
    with path.open("rb") as file:
        size = path.stat().st_size
        offset = max(size - 131072, 0)
        file.seek(offset)
        if offset:
            file.readline()
        lines = file.read(131072).splitlines()[-200:]
    sample, malformed = [], 0
    for line in lines:
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                sample.append(row)
            else:
                malformed += 1
        except (ValueError, UnicodeError):
            malformed += 1
    result = {}
    for client in clients:
        rows = [row for row in sample if row.get("client") == client]
        latest = rows[-1] if rows else {}
        recent_stop = next(
            (row for row in reversed(rows) if row.get("event") in ("Stop", "StopFailure", "Interrupt")), {}
        )
        result[client] = {
            "state": "observed" if rows else "not_observed",
            "last_event": latest.get("event"),
            "last_activity": latest.get("at"),
            "last_outcome": recent_stop.get("outcome"),
            "recent_rejections": sum(row.get("outcome") in ("rejected", "conflict") for row in rows),
        }
    return result, malformed


def journal(root, agent):
    folder = agent / "_journal"
    entries = sorted(folder.glob("*.json")) if installer.Plan(root).check_dir(folder) else []
    marker = read(root, agent / "_runtime/checkpoint.json", dict)
    sequence = marker.get("sequence") if marker is not None else 0
    if type(sequence) is not int or sequence < 0:
        raise installer.InstallError("Invalid journal checkpoint sequence")
    latest = 0
    if entries:
        prefix = entries[-1].name.split("-", 1)[0]
        if not re.fullmatch(r"\d{16}", prefix):
            raise installer.InstallError("Unexpected journal filename")
        latest = int(prefix)
    status = "empty" if not latest and not sequence else "current"
    if sequence < latest:
        status = "pending_replay"
    if sequence > latest or any(
        not entry.name.startswith(f"{index:016d}-") for index, entry in enumerate(entries, 1)
    ):
        status = "inconsistent"
    return {"checkpoint": sequence, "latest": latest, "state": status}


def diagnose(root):
    result = {"workspace": str(root), "status": "not_initialized", "checks": {}, "issues": []}
    checks, issues = result["checks"], result["issues"]
    try:
        checks["archives"] = archives(root)
        for entry in checks["archives"]:
            if entry["state"] == "incomplete":
                issues.append({"area": "archive", "detail": f"{entry['name']}: {entry['detail']}"})
        plan = installer.Plan(root)
        agent = installer.state_directory(root)
        marker, manifest = installer.load_manifest(
            plan, root / ".workspace-agent/install.json", agent / "workspace.json"
        )
        if marker is None:
            if issues:
                result["status"] = "needs_attention"
            elif checks["archives"]:
                result["status"] = "archives_only"
            parent = next((p for p in root.parents if (p / ".workspace-agent/install.json").is_file()), None)
            if parent is not None:
                checks["parent_workspace"] = str(parent)
            return result
        result["workspace_id"] = manifest["workspace_id"]
        checks["data_directory"] = agent.name
        clients = list(manifest["clients"])
        result["status"] = "installed" if clients else "detached"
        if issues:
            result["status"] = "needs_attention"
        checks["registered_clients"] = clients
    except (installer.InstallError, ValueError, OSError, UnicodeError) as exc:
        result["status"] = "needs_attention"
        issues.append({"area": "ownership", "detail": str(exc), "action": "Check the workspace path and existing metadata."})
        return result

    def record(area, check):
        try:
            return check()
        except (installer.InstallError, ValueError, OSError, UnicodeError) as exc:
            issues.append({"area": area, "detail": str(exc)})
            result["status"] = "needs_attention"
            return None

    def verify_install():
        with redirect_stdout(StringIO()):
            installer.manage(root, "doctor", [])
        return "verified"

    def verify_overview():
        target = agent / overview.OVERVIEW
        file = plan.read(target)
        if file is None:
            return "missing"
        overview.split_overview(file.data.decode("utf-8"))
        return "generated" if overview.owned(target, manifest["workspace_id"]) else "edited_or_unowned"

    checks["files"] = record("registration", verify_install)
    checks["overview"] = record("overview", verify_overview)
    checks["ledger"] = record("journal", lambda: journal(root, agent))
    pending = agent / history.PENDING
    checks["history_to_verify"] = record(
        "history", lambda: len(history.pending_items(pending)) if plan.check_dir(pending.parent) else 0,
    )
    hook_rows = record("hooks", lambda: hook_sample(root, agent, clients))
    if hook_rows is not None:
        checks["runtime"], checks["malformed_recent_audit_rows"] = hook_rows
        checks["runtime_scope"] = "recent persisted events; live trust and future sessions require an actual hook run"
    if checks["ledger"] and checks["ledger"]["state"] == "inconsistent":
        result["status"] = "needs_attention"
        issues.append({"area": "journal", "detail": "Checkpoint and journal entries disagree"})
    if checks["ledger"] and checks["ledger"]["state"] == "pending_replay":
        issues.append({"area": "journal", "detail": "Committed entries are waiting to be replayed"})
    return result
