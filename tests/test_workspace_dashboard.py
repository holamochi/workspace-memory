from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "workspace-memory" / "scripts"
ASSETS = Path(__file__).resolve().parents[1] / "skills" / "workspace-memory" / "assets"
sys.path.insert(0, str(SCRIPTS))

from workspace_agent import Workspace, write_json
import workspace_dashboard as dashboard
from workspace_start import probe

INSTALLER = SCRIPTS / "install_workspace.py"
CONTROL = SCRIPTS / "workspace_control.py"
DASHBOARD_SCRIPT = SCRIPTS / "workspace_dashboard.py"
DASHBOARD_HTML = ASSETS / "workspace_dashboard.html"


def snapshot_tree(root: Path) -> dict[str, bytes | str]:
    result = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[rel] = f"SYMLINK:{os.readlink(path)}"
        elif path.is_dir():
            result[rel] = "DIR"
        else:
            result[rel] = path.read_bytes()
    return result


class DashboardTestBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workspace-dashboard-tests-")
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.root = self.tmp / "demo project"
        self.root.mkdir()
        self.docs = self.root / "docs"
        self.docs.mkdir()
        (self.docs / "proof.txt").write_text("verified output\n", encoding="utf-8")
        self.secret = self.tmp / "outside-secret.txt"
        self.secret.write_text("TOP-SECRET-OUTSIDE-CONTENT\n", encoding="utf-8")

    def install_workspace(self) -> Workspace:
        subprocess.run([sys.executable, str(INSTALLER), "init", str(self.root)], check=True, capture_output=True)
        return Workspace(self.root)

    def control(self, *args, check=True):
        return subprocess.run(
            [sys.executable, str(CONTROL), *args, "--workspace", str(self.root)],
            text=True,
            capture_output=True,
            check=check,
            env={**os.environ, "CODEX_HOME": str(self.tmp / "empty-codex-home")},
        )

    def create_task(self, store: Workspace, *, session: str, title: str, status: str = "in_progress",
                    summary: str = "Initial progress.", next_step: str = "Next step.",
                    aliases: list[str] | None = None, verification: str = "",
                    evidence: list[str] | None = None, paths: list[dict] | None = None) -> str:
        res = store.hook("codex", {
            "cwd": str(self.docs),
            "session_id": session,
            "hook_event_name": "UserPromptSubmit",
            "turn_id": f"turn-{session}",
            "prompt": f"Create task {title}",
        })
        ctx = res["hookSpecificOutput"]["additionalContext"]
        turn_id = re.search(r"workspace_agent\.py record ([0-9a-f]+)", ctx).group(1)
        delta = {
            "new_task": {
                "title": title,
                "goal": f"Goal for {title}",
                "acceptance": f"Acceptance for {title}",
                "aliases": aliases or [],
            },
            "status": status,
            "summary": summary,
            "next": next_step,
            "verification": verification,
            "evidence": evidence if evidence is not None else ["docs/proof.txt"],
            "paths": paths or [],
        }
        outcome = store.record_update(turn_id, delta, self.root)
        self.assertEqual(outcome, "applied")
        rows = json.loads(store.file("task_abstract", "tasks.json").read_text(encoding="utf-8"))
        return next(row["id"] for row in rows if row["title"] == title)

    def start_server(self, *, read_only: bool = False):
        server = dashboard.create_server(self.root, port=0, read_only=read_only)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.addCleanup(stop)
        return server

    def request(self, server, method: str, path: str, *, body: bytes | None = None,
                headers: dict[str, str] | None = None, use_default_host: bool = True):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        req_headers = dict(headers or {})
        if not use_default_host:
            conn.putrequest(method, path, skip_host=True)
        else:
            conn.putrequest(method, path)
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body is not None and "Content-Length" not in req_headers:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, resp_headers, raw

    def get_token(self, server) -> str:
        status, headers, raw = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Content-Security-Policy", headers)
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        match = re.search(r'<meta name="workspace-token" content="([^"]+)">', raw.decode("utf-8"))
        self.assertIsNotNone(match)
        return match.group(1)

    def patch_task(self, server, task_id: str, payload: dict, *, token: str | None = None,
                   origin: str | None = None, content_type: str = "application/json",
                   extra_headers: dict[str, str] | None = None):
        hdrs = {
            "Origin": server.expected_origin if origin is None else origin,
            "Content-Type": content_type,
            "X-Workspace-Token": server.csrf_token if token is None else token,
            **(extra_headers or {}),
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, resp_headers, raw = self.request(server, "PATCH", f"/api/tasks/{task_id}", body=body, headers=hdrs)
        return status, resp_headers, json.loads(raw.decode("utf-8"))


class WorkspaceDashboardTests(DashboardTestBase):
    def test_pure_get_does_not_create_lock_or_modify_workspace(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="s1", title="Active build", status="in_progress")
        lock_file = store.file("_runtime", "lock")
        lock_file.unlink(missing_ok=True)
        before = snapshot_tree(self.root)

        server = self.start_server()
        with patch.object(Workspace, "lock", side_effect=AssertionError("Read took a workspace lock")):
            self.assertEqual(probe(self.docs, task_id)["task_id"], task_id)
            for url in ("/", "/api/overview", "/api/tasks", f"/api/tasks/{task_id}", "/api/archives"):
                status, _, _ = self.request(server, "GET", url)
                self.assertEqual(status, 200, url)

        self.assertFalse(lock_file.exists())
        self.assertEqual(before, snapshot_tree(self.root))

    def test_startup_and_dashboard_preserve_client_order_and_read_scope(self):
        store = self.install_workspace()
        manifest_path = self.root / ".workspace-agent/install.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["clients"] = {name: manifest["clients"][name] for name in ("codex", "claude")}
        write_json(manifest_path, manifest)
        service = dashboard.DashboardService(self.root)

        self.assertEqual(probe(self.docs, None)["clients"], ["codex", "claude"])
        self.assertEqual(service.get_overview()["clients"], ["claude", "codex"])

        store.file("path_index").rmdir()
        self.assertEqual(probe(self.docs, "inventory")["status"], "available")
        self.assertEqual(service.get_overview()["workspace_state"], "damaged")

        store.file("path_index").mkdir()
        store.file("task_abstract/tasks.json").write_text("invalid JSON\n", encoding="utf-8")
        self.assertEqual(probe(self.docs, None)["status"], "available")
        self.assertEqual(probe(self.docs, "inventory")["status"], "damaged")
        self.assertEqual(service.get_overview()["workspace_state"], "damaged")

    def test_damaged_nested_legacy_entries_stop_startup_and_dashboard(self):
        store = self.install_workspace()
        linked = self.docs / "linked"
        linked.mkdir()
        (linked / "AGENT").symlink_to(store.agent, target_is_directory=True)
        partial = self.docs / "partial"
        (partial / "AGENT/task_abstract").mkdir(parents=True)
        (partial / "AGENT/memory_index").symlink_to(self.tmp / "missing", target_is_directory=True)

        for root in (linked, partial):
            with self.subTest(project=root.name):
                source = root / "src"
                source.mkdir()
                result = probe(source, None)
                self.assertEqual(result["workspace"], str(root.resolve()))
                self.assertEqual(result["status"], "damaged")
                self.assertEqual(dashboard.DashboardService(root).get_overview()["workspace_state"], "damaged")
        self.assertIn("real directory", probe(linked, None)["detail"])

    def test_legacy_reparse_point_is_detected_without_reading_children(self):
        self.install_workspace()
        root = self.docs / "junction"
        source = root / "src"
        source.mkdir(parents=True)
        legacy = root.resolve() / "AGENT"
        original_lstat = Path.lstat

        def lstat(path):
            if path == legacy:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            if legacy in path.parents:
                self.fail(f"Inspected a record under the reparse point: {path}")
            return original_lstat(path)

        with patch.object(Path, "lstat", lstat):
            result = probe(source, None)
            self.assertEqual(result["workspace"], str(root.resolve()))
            self.assertEqual(result["status"], "damaged")
            self.assertIn("reparse point", result["detail"])
            self.assertEqual(dashboard.DashboardService(root.resolve()).get_overview()["workspace_state"], "damaged")

    def test_registration_size_is_bounded_and_api_redacts_record_path(self):
        self.install_workspace()
        manifest = self.root / ".workspace-agent/install.json"
        manifest.write_bytes(manifest.read_bytes().ljust(dashboard.MAX_METADATA_BYTES + 1))
        result = probe(self.docs, None)
        self.assertEqual(result["status"], "damaged")
        self.assertIn("read limit", result["detail"])
        self.assertIn(str(manifest.resolve()), result["detail"])

        server = self.start_server()
        status, _, raw = self.request(server, "GET", "/api/tasks")
        self.assertEqual(status, 422)
        self.assertEqual(json.loads(raw)["error"], "workspace_damaged")
        self.assertNotIn(str(manifest.resolve()), raw.decode("utf-8"))

    def test_overview_denominator_excludes_to_verify_and_archives(self):
        store = self.install_workspace()
        self.create_task(store, session="a1", title="Archived only item", status="done", verification="Archive proof")
        self.control("uninstall", "--archive-data")
        store = self.install_workspace()

        self.create_task(store, session="t1", title="Task Todo", status="todo", next_step="Plan")
        self.create_task(store, session="t2", title="Task Running", status="in_progress", next_step="Run benchmark")
        self.create_task(store, session="t3", title="Task Waiting", status="waiting", next_step="Wait review")
        self.create_task(store, session="t4", title="Task Blocked", status="blocked", next_step="Fix API")
        self.create_task(store, session="t5", title="Task Done", status="done", verification="All tests passed")
        write_json(store.file("history-todo", "to-verify.json"), [
            {"key": "pending-1", "title": "Pending check 1", "status": "to_verify"},
            {"key": "pending-2", "title": "Pending check 2", "status": "to_verify"},
        ])

        server = self.start_server()
        status, _, raw = self.request(server, "GET", "/api/overview")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["workspace_state"], "active")
        self.assertEqual(data["project_name"], "demo project")
        self.assertNotIn(str(self.root), raw.decode("utf-8"))
        summary = data["summary"]
        self.assertEqual(summary["total"], 5)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["incomplete"], 4)
        self.assertEqual(summary["completion_rate"], 20.0)
        self.assertEqual(summary["counts"], {"todo": 1, "in_progress": 1, "waiting": 1, "blocked": 1, "done": 1})
        self.assertEqual(summary["to_verify_count"], 2)
        self.assertEqual(data["archive_summary"]["valid_count"], 1)

    def test_list_default_incomplete_search_filter_pagination_and_large_index(self):
        store = self.install_workspace()
        real_id = self.create_task(
            store,
            session="real",
            title="Alpha pipeline",
            status="blocked",
            aliases=["beta-alias"],
            next_step="Repair token parser",
        )
        self.create_task(store, session="done1", title="Finished job", status="done", verification="Verified")

        tasks_file = store.file("task_abstract", "tasks.json")
        existing = json.loads(tasks_file.read_text(encoding="utf-8"))
        synthetic = [
            {
                "id": f"T-{i:012X}",
                "title": f"Synthetic item {i}",
                "aliases": [],
                "status": "done" if i % 2 == 0 else "todo",
                "summary": "Summary text",
                "next": f"Step {i}",
                "path": f".workspace-memory/task/T-{i:012X}/state.json",
            }
            for i in range(3000)
        ]
        write_json(tasks_file, [*synthetic, *existing])

        server = self.start_server()
        real_open = os.open
        opened_task_states = []

        def tracking_open(path, *args, **kwargs):
            text = os.fspath(path)
            if "/task/" in text and text.endswith("/state.json"):
                opened_task_states.append(text)
            return real_open(path, *args, **kwargs)

        with patch.object(os, "open", side_effect=tracking_open):
            st, _, raw = self.request(server, "GET", "/api/overview")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["summary"]["total"], 3002)

            st, _, raw = self.request(server, "GET", "/api/tasks?page=1&page_size=25")
            self.assertEqual(st, 200)
            page = json.loads(raw)
            self.assertEqual(len(page["items"]), 25)
            self.assertEqual(page["total_filtered"], 1501)
            self.assertTrue(all(item["status"] != "done" for item in page["items"]))
            self.assertEqual(page["items"][0]["id"], real_id)

            # Search by alias
            st, _, raw = self.request(server, "GET", "/api/tasks?q=beta-alias")
            self.assertEqual(st, 200)
            self.assertEqual([row["id"] for row in json.loads(raw)["items"]], [real_id])

            # Search by next step
            st, _, raw = self.request(server, "GET", "/api/tasks?q=token+parser")
            self.assertEqual(st, 200)
            self.assertEqual([row["id"] for row in json.loads(raw)["items"]], [real_id])

            # Filter done
            st, _, raw = self.request(server, "GET", "/api/tasks?status=done&q=Finished")
            self.assertEqual(st, 200)
            self.assertEqual(len(json.loads(raw)["items"]), 1)

            self.assertEqual(opened_task_states, [])

            # Detail opens only that task's state.json
            st, _, raw = self.request(server, "GET", f"/api/tasks/{real_id}")
            self.assertEqual(st, 200)
            self.assertEqual(len(opened_task_states), 1)
            self.assertTrue(opened_task_states[0].endswith(f"/task/{real_id}/state.json"))

    def test_update_status_next_done_guard_reopen_preserves_fields_and_hook_visibility(self):
        store = self.install_workspace()
        task_id = self.create_task(
            store,
            session="work-1",
            title="Storage calibration",
            status="in_progress",
            summary="Measured baseline throughput.",
            next_step="Check write latency",
            aliases=["calib"],
            evidence=["docs/proof.txt"],
            paths=[{"host": "gpu-box", "path": "/data/calib", "purpose": "Calibration dataset"}],
        )
        server = self.start_server()
        token = self.get_token(server)

        st, _, raw = self.request(server, "GET", f"/api/tasks/{task_id}")
        self.assertEqual(st, 200)
        detail = json.loads(raw)
        self.assertEqual(detail["revision"], 1)
        self.assertEqual(detail["evidence"], ["docs/proof.txt"])

        # Marking done without verification is rejected
        st, _, err = self.patch_task(server, task_id, {
            "revision": 1,
            "status": "done",
            "next": "",
            "verification": "   ",
        }, token=token)
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "verification_required")
        self.assertEqual(json.loads(store.task_file(task_id).read_text())["revision"], 1)

        # Update status to blocked and edit next; existing evidence/summary/goal/aliases stay intact
        st, _, updated = self.patch_task(server, task_id, {
            "revision": 1,
            "status": "blocked",
            "next": "Waiting for SSD replacement",
        }, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(updated["task"]["status"], "blocked")
        self.assertEqual(updated["task"]["revision"], 2)
        self.assertEqual(updated["task"]["next"], "Waiting for SSD replacement")
        self.assertEqual(updated["task"]["evidence"], ["docs/proof.txt"])
        self.assertEqual(updated["task"]["summary"], "Measured baseline throughput.")
        self.assertEqual(updated["task"]["goal"], "Goal for Storage calibration")
        self.assertEqual(updated["task"]["aliases"], ["calib"])
        self.assertEqual(updated["overview"]["summary"]["counts"]["blocked"], 1)

        # Mark done with verification
        st, _, done_res = self.patch_task(server, task_id, {
            "revision": 2,
            "status": "done",
            "next": "",
            "verification": "Verified p99 latency under 4ms in docs/proof.txt",
        }, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(done_res["task"]["status"], "done")
        self.assertEqual(done_res["task"]["revision"], 3)
        self.assertEqual(done_res["overview"]["summary"]["done"], 1)
        self.assertEqual(done_res["overview"]["summary"]["completion_rate"], 100.0)

        # Reopen completed task
        st, _, reopened = self.patch_task(server, task_id, {
            "revision": 3,
            "status": "in_progress",
            "next": "Recheck after firmware upgrade",
        }, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(reopened["task"]["status"], "in_progress")
        self.assertEqual(reopened["task"]["revision"], 4)
        self.assertEqual(reopened["task"]["verification"], "Verified p99 latency under 4ms in docs/proof.txt")
        self.assertEqual(reopened["task"]["evidence"], ["docs/proof.txt"])
        self.assertEqual(reopened["overview"]["summary"]["done"], 0)

        # Verify journal provenance and hook visibility
        journals = sorted(store.file("_journal").glob("*.json"))
        last_journal = json.loads(journals[-1].read_text(encoding="utf-8"))
        self.assertEqual(last_journal["client"], "dashboard")
        self.assertEqual(last_journal["revision"], 4)

        hook_resp = store.hook("claude", {
            "cwd": str(self.docs),
            "session_id": "verify-hook",
            "hook_event_name": "UserPromptSubmit",
            "prompt": f"Continue {task_id}",
        })
        ctx = hook_resp["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Recheck after firmware upgrade", ctx)
        self.assertIn('"revision":4', ctx)
        self.assertIn('"client":"codex","summary":"Measured baseline throughput."', ctx)

        # Doctor remains healthy after dashboard commits
        doctor = json.loads(self.control("doctor").stdout)
        self.assertEqual(doctor["status"], "installed")
        self.assertEqual(doctor["checks"]["ledger"]["state"], "current")

    def test_update_next_on_completed_task_keeps_file_evidence_and_progress_source(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="file-proof", title="Evidence-only completion", status="done")
        before = json.loads(store.task_file(task_id).read_bytes())
        server = self.start_server()
        st, _, response = self.patch_task(server, task_id, {"revision": 1, "next": "Revisit at next release"})
        self.assertEqual(st, 200)
        self.assertEqual(response["task"]["status"], "done")
        after = json.loads(store.task_file(task_id).read_bytes())
        self.assertEqual(after["revision"], 2)
        for field in ("recent", "evidence", "path_ids", "verification"):
            self.assertEqual(before[field], after[field])

    def test_patch_rechecks_registration_after_acquiring_workspace_lock(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="detach-race", title="Stop before save")
        server = self.start_server()
        original_lock = Workspace.lock

        @contextmanager
        def detach_then_lock(workspace):
            self.control("uninstall")
            with original_lock(workspace):
                yield

        with patch.object(Workspace, "lock", detach_then_lock):
            st, _, err = self.patch_task(server, task_id, {"revision": 1, "status": "waiting"})
        self.assertEqual(st, 403)
        self.assertEqual(err["error"], "workspace_detached")
        self.assertEqual(json.loads(store.task_file(task_id).read_bytes())["revision"], 1)

    def test_concurrent_conflict_returns_409_both_directions(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="c1", title="Shared task", status="in_progress")
        server = self.start_server()
        token = self.get_token(server)

        # Another client (Codex) updates revision 1 -> 2
        ctx = store.hook("codex", {
            "cwd": str(self.docs),
            "session_id": "other-client",
            "hook_event_name": "UserPromptSubmit",
            "turn_id": "turn-2",
            "prompt": f"Continue {task_id}",
        })["hookSpecificOutput"]["additionalContext"]
        turn_id = re.search(r"workspace_agent\.py record ([0-9a-f]+)", ctx).group(1)
        self.assertEqual(store.record_update(turn_id, {
            "task_id": task_id,
            "status": "waiting",
            "summary": "Codex updated first.",
            "next": "Codex next step",
        }, self.root), "applied")

        # Stale dashboard PATCH with revision=1 must return 409 and NOT overwrite
        st, _, conflict = self.patch_task(server, task_id, {
            "revision": 1,
            "status": "blocked",
            "next": "Stale dashboard draft",
        }, token=token)
        self.assertEqual(st, 409)
        self.assertEqual(conflict["error"], "conflict")
        self.assertEqual(conflict["latest_revision"], 2)
        disk_state = json.loads(store.task_file(task_id).read_text(encoding="utf-8"))
        self.assertEqual(disk_state["status"], "waiting")
        self.assertEqual(disk_state["next"], "Codex next step")

        # Reverse: Codex starts a turn at rev 2, Dashboard updates rev 2 -> 3, then Codex tries to record
        ctx2 = store.hook("codex", {
            "cwd": str(self.docs),
            "session_id": "stale-codex",
            "hook_event_name": "UserPromptSubmit",
            "turn_id": "turn-3",
            "prompt": f"Continue {task_id}",
        })["hookSpecificOutput"]["additionalContext"]
        stale_turn = re.search(r"workspace_agent\.py record ([0-9a-f]+)", ctx2).group(1)

        st, _, ok = self.patch_task(server, task_id, {
            "revision": 2,
            "status": "blocked",
            "next": "Dashboard won cleanly",
        }, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(ok["task"]["revision"], 3)

        self.assertEqual(store.record_update(stale_turn, {
            "task_id": task_id,
            "status": "todo",
            "summary": "Stale codex write",
            "next": "Should not overwrite",
        }, self.root), "conflict")
        self.assertEqual(json.loads(store.task_file(task_id).read_text())["next"], "Dashboard won cleanly")

    def test_read_only_mode_and_detached_workspace_block_writes(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="ro1", title="Read only check", status="todo")

        ro_server = self.start_server(read_only=True)
        token = self.get_token(ro_server)
        st, _, raw = self.request(ro_server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertTrue(ov["read_only"])
        self.assertFalse(ov["writable"])

        st, _, raw = self.request(ro_server, "GET", f"/api/tasks/{task_id}")
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)["editable"])

        st, _, err = self.patch_task(ro_server, task_id, {"revision": 1, "status": "in_progress"}, token=token)
        self.assertEqual(st, 403)
        self.assertEqual(err["error"], "read_only")

        # Detached workspace (after uninstall without archiving)
        self.control("uninstall")
        rw_server = self.start_server(read_only=False)
        rw_token = self.get_token(rw_server)
        st, _, raw = self.request(rw_server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["workspace_state"], "detached")
        self.assertFalse(ov["writable"])
        st, _, err = self.patch_task(rw_server, task_id, {"revision": 1, "status": "in_progress"}, token=rw_token)
        self.assertEqual(st, 403)
        self.assertEqual(err["error"], "workspace_detached")

    def test_archives_only_browsing_and_invalid_archive_isolation(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="ar1", title="Historic milestone", status="done", verification="Signed off")
        self.control("uninstall", "--archive-data")
        archive_dir = next((self.root / ".workspace-agent-archives").iterdir())

        # Create an invalid archive sibling (corrupted install.json) and a symlink archive
        bad_dir = self.root / ".workspace-agent-archives" / "20260101T000000Z-broken"
        (bad_dir / ".workspace-agent").mkdir(parents=True)
        (bad_dir / ".workspace-agent" / "install.json").write_text("{}\n", encoding="utf-8")
        sym_dir = self.root / ".workspace-agent-archives" / "20260102T000000Z-linked"
        sym_dir.symlink_to(self.tmp)

        before = snapshot_tree(self.root)
        server = self.start_server()

        st, _, raw = self.request(server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["workspace_state"], "archives_only")
        self.assertEqual(ov["summary"]["total"], 0)
        self.assertEqual(ov["archive_summary"]["valid_count"], 1)
        self.assertEqual(ov["archive_summary"]["invalid_count"], 2)

        st, _, raw = self.request(server, "GET", "/api/archives")
        self.assertEqual(st, 200)
        catalog = json.loads(raw)
        self.assertEqual([item["name"] for item in catalog["valid"]], [archive_dir.name])
        self.assertEqual(len(catalog["invalid"]), 2)

        st, _, raw = self.request(server, "GET", f"/api/archives/{archive_dir.name}/tasks")
        self.assertEqual(st, 200)
        ar_tasks = json.loads(raw)
        self.assertTrue(ar_tasks["archive"]["read_only"])
        self.assertEqual([item["id"] for item in ar_tasks["items"]], [task_id])

        st, _, raw = self.request(server, "GET", f"/api/archives/{archive_dir.name}/tasks/{task_id}")
        self.assertEqual(st, 200)
        ar_detail = json.loads(raw)
        self.assertFalse(ar_detail["editable"])
        self.assertTrue(ar_detail["read_only_snapshot"])
        self.assertEqual(ar_detail["title"], "Historic milestone")

        # Invalid or symlinked archive cannot be opened
        for bad_name in (bad_dir.name, sym_dir.name, "../outside"):
            st, _, _ = self.request(server, "GET", f"/api/archives/{bad_name}/tasks")
            self.assertIn(st, (400, 404, 422))

        # No auto-init or auto-restore occurred
        self.assertFalse((self.root / ".workspace-memory").exists())
        self.assertEqual(before, snapshot_tree(self.root))

        (archive_dir / ".workspace-memory/history-todo/status.json").unlink()
        st, _, raw = self.request(server, "GET", "/api/archives")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["valid"], [])
        st, _, _ = self.request(server, "GET", f"/api/archives/{archive_dir.name}/tasks/{task_id}")
        self.assertEqual(st, 422)

    def test_legacy_managed_agent_layout_and_unmanaged_agent_folder(self):
        # Unmanaged plain AGENT/ folder must be reported as missing
        (self.root / "AGENT").mkdir()
        (self.root / "AGENT" / "notes.txt").write_text("unrelated\n", encoding="utf-8")
        server = self.start_server()
        st, _, raw = self.request(server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["workspace_state"], "missing")
        (self.root / "AGENT" / "notes.txt").unlink()
        (self.root / "AGENT").rmdir()

        # Managed legacy AGENT/ layout supports full read + writeback
        self.install_workspace()
        self.control("migrate", "--rollback")
        store = Workspace(self.root)
        self.assertEqual(store.agent.name, "AGENT")
        task_id = self.create_task(store, session="leg1", title="Legacy layout task", status="todo")

        token = self.get_token(server)
        st, _, raw = self.request(server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["layout"], "AGENT")
        self.assertTrue(ov["writable"])

        st, _, updated = self.patch_task(server, task_id, {
            "revision": 1,
            "status": "in_progress",
            "next": "Updated in legacy AGENT layout",
        }, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(updated["task"]["next"], "Updated in legacy AGENT layout")
        doctor = json.loads(self.control("doctor").stdout)
        self.assertEqual(doctor["status"], "installed")
        self.assertEqual(doctor["checks"]["data_directory"], "AGENT")

    def test_security_boundaries_host_origin_token_traversal_and_symlinks(self):
        store = self.install_workspace()
        task_id = self.create_task(store, session="sec1", title="Security check", status="in_progress")
        server = self.start_server()
        token = self.get_token(server)

        # Static HTML asset has no external CDN / URLs
        html_src = DASHBOARD_HTML.read_text(encoding="utf-8")
        self.assertNotRegex(html_src, r"https?://")
        self.assertNotIn("innerHTML", html_src)

        # Host header restriction
        for bad_host in (f"evil.example:{server.server_port}", f"localhost:{server.server_port}", "127.0.0.1:9999"):
            st, _, _ = self.request(server, "GET", "/api/overview", headers={"Host": bad_host}, use_default_host=False)
            self.assertEqual(st, 403, bad_host)

        # Origin, token, Sec-Fetch-Site, Content-Type guards on PATCH
        st, _, _ = self.patch_task(server, task_id, {"revision": 1, "status": "waiting"}, token=token, origin="http://evil.example")
        self.assertEqual(st, 403)
        st, _, _ = self.patch_task(server, task_id, {"revision": 1, "status": "waiting"}, token="wrong-token")
        self.assertEqual(st, 403)
        st, _, _ = self.patch_task(server, task_id, {"revision": 1, "status": "waiting"}, token="invalid-é")
        self.assertEqual(st, 403)
        st, _, _ = self.patch_task(
            server, task_id, {"revision": 1, "status": "waiting"}, token=token,
            extra_headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st, 403)
        st, _, _ = self.patch_task(server, task_id, {"revision": 1, "status": "waiting"}, token=token, content_type="text/plain")
        self.assertEqual(st, 415)

        # Traversal IDs rejected
        for bad_id in ("..%2F..%2Fetc%2Fpasswd", "T-NOTVALID", "T-000000000000"):
            st, _, _ = self.request(server, "GET", f"/api/tasks/{bad_id}")
            self.assertIn(st, (400, 404))

        # Malicious path in tasks.json is never trusted
        tasks_path = store.file("task_abstract", "tasks.json")
        rows = json.loads(tasks_path.read_text(encoding="utf-8"))
        rows[0]["path"] = "../../../outside-secret.txt"
        write_json(tasks_path, rows)
        st, _, raw = self.request(server, "GET", f"/api/tasks/{task_id}")
        self.assertEqual(st, 200)
        self.assertNotIn("TOP-SECRET-OUTSIDE-CONTENT", raw.decode("utf-8"))

        # Symlink replacing task state.json is rejected and never leaks content or absolute path
        state_file = store.task_file(task_id)
        state_file.unlink()
        state_file.symlink_to(self.secret)
        st, _, raw = self.request(server, "GET", f"/api/tasks/{task_id}")
        self.assertEqual(st, 500)
        text = raw.decode("utf-8")
        self.assertNotIn("TOP-SECRET-OUTSIDE-CONTENT", text)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.secret), text)

    def test_cli_ephemeral_port_and_clean_shutdown(self):
        store = self.install_workspace()
        self.create_task(store, session="cli1", title="CLI smoke", status="in_progress")
        proc = subprocess.Popen(
            [sys.executable, str(DASHBOARD_SCRIPT), "--workspace", str(self.root), "--port", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = proc.stdout.readline()
            match = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
            self.assertIsNotNone(match, f"Unexpected startup line: {line!r}")
            port = int(match.group(1))
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/overview")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body["summary"]["total"], 1)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def _make_run_estimate(
        self,
        *,
        kind: str = "training",
        unit: str = "step",
        total: int = 4000,
        start_at: str = "2026-12-02T04:00:00Z",
        start_completed: int = 800,
        latest_at: str = "2026-12-02T04:10:00Z",
        latest_completed: int = 2000,
        rate: float = 2.0,
        finish_at: str = "2026-12-02T04:26:40Z",
        source: str = "logs/train.log",
    ) -> dict:
        return {
            "kind": kind,
            "unit": unit,
            "total": total,
            "start": {"at": start_at, "completed": start_completed},
            "latest": {"at": latest_at, "completed": latest_completed},
            "rate": rate,
            "finish_at": finish_at,
            "source": source,
        }

    def _inject_estimate(self, store: Workspace, task_id: str, estimate: object) -> None:
        state_file = store.task_file(task_id)
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["run_estimate"] = estimate
        write_json(state_file, state)

        tasks_file = store.file("task_abstract", "tasks.json")
        rows = json.loads(tasks_file.read_text(encoding="utf-8"))
        for row in rows:
            if row["id"] == task_id:
                row["run_estimate"] = estimate
        write_json(tasks_file, rows)

    def test_run_estimate_projection_validation_bounds_patch_guard_and_archive_isolation(self):
        store = self.install_workspace()
        train_id = self.create_task(store, session="tr1", title="SFT Qwen3-8B", status="in_progress", next_step="Monitor loss")
        eval_id = self.create_task(store, session="ev1", title="MMLU-Pro Eval", status="in_progress", next_step="Collect score")
        dev_id = self.create_task(store, session="dv1", title="Refactor CLI parser", status="in_progress", next_step="Add tests")
        blocked_id = self.create_task(store, session="bl1", title="Paused training", status="blocked", next_step="Fix OOM")
        bad_id = self.create_task(store, session="bd1", title="Single point run", status="in_progress", next_step="Wait next log")

        train_est = self._make_run_estimate(
            kind="training",
            unit="step",
            total=4000,
            start_at="2026-12-02T04:00:00+00:00",
            start_completed=1000,
            latest_at="2026-12-02T04:10:00+00:00",
            latest_completed=2200,
            rate=2.0,
            finish_at="2026-12-02T04:25:00+00:00",
            source="node-test:/private/runs/sft/train.log",
        )
        eval_est = self._make_run_estimate(
            kind="evaluation",
            unit="sample",
            total=1200,
            start_at="2026-12-02T04:05:00+00:00",
            start_completed=200,
            latest_at="2026-12-02T04:10:00+00:00",
            latest_completed=800,
            rate=2.0,
            finish_at="2026-12-02T04:13:20+00:00",
            source="eval/mmlu.jsonl",
        )
        train_view = {key: value for key, value in train_est.items() if key != "source"}
        eval_view = {key: value for key, value in eval_est.items() if key != "source"}
        invalid_est = {**train_est, "kind": ["training"]}

        self._inject_estimate(store, train_id, train_est)
        self._inject_estimate(store, eval_id, eval_est)
        self._inject_estimate(store, blocked_id, train_est)
        self._inject_estimate(store, bad_id, invalid_est)

        server = self.start_server()
        token = self.get_token(server)

        # Overview active_runs includes only valid in_progress estimates sorted by finish_at ascending
        st, _, raw = self.request(server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["active_runs"]["total"], 2)
        self.assertFalse(ov["active_runs"]["truncated"])
        self.assertEqual([item["id"] for item in ov["active_runs"]["items"]], [eval_id, train_id])
        self.assertEqual(ov["active_runs"]["items"][0]["run_estimate"], eval_view)
        self.assertEqual(ov["active_runs"]["items"][1]["run_estimate"], train_view)

        # List projection keeps valid estimates only on in_progress rows; omits on ordinary/blocked/invalid rows
        st, _, raw = self.request(server, "GET", "/api/tasks?status=all")
        self.assertEqual(st, 200)
        by_id = {row["id"]: row for row in json.loads(raw)["items"]}
        self.assertEqual(by_id[train_id]["run_estimate"], train_view)
        self.assertEqual(by_id[eval_id]["run_estimate"], eval_view)
        self.assertNotIn("run_estimate", by_id[dev_id])
        self.assertNotIn("run_estimate", by_id[blocked_id])
        self.assertNotIn("run_estimate", by_id[bad_id])

        # Detail projection matches the same contract
        for tid, expected in ((train_id, train_view), (eval_id, eval_view)):
            st, _, raw = self.request(server, "GET", f"/api/tasks/{tid}")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["run_estimate"], expected)
        for tid in (dev_id, blocked_id, bad_id):
            st, _, raw = self.request(server, "GET", f"/api/tasks/{tid}")
            self.assertEqual(st, 200)
            self.assertNotIn("run_estimate", json.loads(raw))

        # Browser PATCH must reject run_estimate edits
        st, _, err = self.patch_task(server, train_id, {
            "revision": 1,
            "run_estimate": eval_est,
        }, token=token)
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "invalid_payload")

        # Additional invalid shapes are rejected cleanly by validator
        for broken in (
            {**train_est, "kind": "unknown"},
            {**train_est, "unit": "epoch"},
            {**train_est, "unit": {}},
            {**train_est, "total": True},
            {**train_est, "total": 2**53},
            {**train_est, "latest": {"at": "2026-12-02T04:10:00Z", "completed": 4000}},
            {**train_est, "rate": 0},
            {**train_est, "rate": 10**400},
            {**train_est, "latest": {**train_est["latest"], "completed": 1000}},
            {**train_est, "latest": {"at": "2026-12-02T04:00:00Z", "completed": 2200}},
            {**train_est, "finish_at": "2026-12-02T04:10:00Z"},
            {**train_est, "start": {"at": "2026-12-02T04:00:00", "completed": 1000}},
            {**train_est, "start": {"at": "2026-12-02T04:00:00+08:00", "completed": 1000}},
            {**train_est, "extra": 1},
            {**train_est, "source": "   "},
            {**train_est, "source": "\ud800"},
        ):
            self.assertIsNone(dashboard._validate_run_estimate(broken), repr(broken))

        # End-to-end with Workspace.record_update writing run_estimate + dashboard PATCH preserving/clearing it
        res = store.hook("codex", {
            "cwd": str(self.docs),
            "session_id": "e2e-est",
            "hook_event_name": "UserPromptSubmit",
            "turn_id": "turn-e2e-est",
            "prompt": "Create live run task",
        })
        turn_id = re.search(r"workspace_agent\.py record ([0-9a-f]+)", res["hookSpecificOutput"]["additionalContext"]).group(1)
        self.assertEqual(store.record_update(turn_id, {
            "new_task": {"title": "Live recorded eval", "goal": "Evaluate checkpoint", "acceptance": "Score saved", "aliases": []},
            "status": "in_progress",
            "summary": "Running eval batches.",
            "next": "Wait for eval completion",
            "evidence": ["docs/proof.txt"],
            "run_estimate": {
                "kind": "evaluation",
                "unit": "batch",
                "total": 100,
                "start": {"at": "2026-12-02T04:00:00Z", "completed": 10},
                "latest": {"at": "2026-12-02T04:05:00Z", "completed": 40},
                "source": "eval/run.log",
            },
        }, self.root), "applied")
        rows_now = json.loads(store.file("task_abstract", "tasks.json").read_text(encoding="utf-8"))
        live_id = next(r["id"] for r in rows_now if r["title"] == "Live recorded eval")
        st, _, raw = self.request(server, "GET", f"/api/tasks/{live_id}")
        self.assertEqual(st, 200)
        live_detail = json.loads(raw)
        self.assertEqual(live_detail["run_estimate"]["kind"], "evaluation")
        self.assertEqual(live_detail["run_estimate"]["unit"], "batch")
        # Editing next on in_progress preserves run_estimate
        st, _, patched = self.patch_task(server, live_id, {"revision": 1, "next": "Check final metrics"}, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(patched["task"]["run_estimate"]["kind"], "evaluation")
        # Changing status away from in_progress clears run_estimate
        st, _, stopped = self.patch_task(server, live_id, {"revision": 2, "status": "blocked", "next": "GPU reset"}, token=token)
        self.assertEqual(st, 200)
        self.assertNotIn("run_estimate", stopped["task"])

        # Bounded active_runs in overview when > MAX_OVERVIEW_ACTIVE_RUNS
        tasks_file = store.file("task_abstract", "tasks.json")
        rows = json.loads(tasks_file.read_text(encoding="utf-8"))
        for idx in range(dashboard.MAX_OVERVIEW_ACTIVE_RUNS + 3):
            rows.append({
                "id": f"T-A0000000{idx:04X}",
                "title": f"Extra run {idx}",
                "aliases": [],
                "status": "in_progress",
                "summary": "Running",
                "next": "Wait",
                "run_estimate": self._make_run_estimate(
                    finish_at=f"2026-12-02T05:{idx:02d}:00Z",
                    source=f"logs/run-{idx}.log",
                ),
            })
        write_json(tasks_file, rows)
        st, _, raw = self.request(server, "GET", "/api/overview")
        self.assertEqual(st, 200)
        ov_many = json.loads(raw)
        self.assertEqual(ov_many["active_runs"]["total"], dashboard.MAX_OVERVIEW_ACTIVE_RUNS + 5)
        self.assertTrue(ov_many["active_runs"]["truncated"])
        self.assertEqual(len(ov_many["active_runs"]["items"]), dashboard.MAX_OVERVIEW_ACTIVE_RUNS)

        # Archive snapshots must never project run_estimate (list or detail)
        self.control("uninstall", "--archive-data")
        archive_dir = next((self.root / ".workspace-agent-archives").iterdir())
        st, _, raw = self.request(server, "GET", f"/api/archives/{archive_dir.name}/tasks")
        self.assertEqual(st, 200)
        ar_items = json.loads(raw)["items"]
        self.assertTrue(all("run_estimate" not in row for row in ar_items))
        st, _, raw = self.request(server, "GET", f"/api/archives/{archive_dir.name}/tasks/{train_id}")
        self.assertEqual(st, 200)
        self.assertNotIn("run_estimate", json.loads(raw))


if __name__ == "__main__":
    unittest.main()
