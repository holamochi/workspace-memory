import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "workspace-memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from workspace_agent import Workspace, MAX_CONTEXT_BYTES, digest, split_overview, write_json, writes_files
from workspace_inspect import survey
from workspace_start import StartupContext, probe

INSTALLER = SCRIPTS / "install_workspace.py"
CONTROL = SCRIPTS / "workspace_control.py"
START = SCRIPTS / "workspace_start.py"


def installed(root):
    subprocess.run([sys.executable, str(INSTALLER), "init", str(root)], check=True, capture_output=True)
    return Workspace(root)


def block(delta, tag="agent-state"):
    return f"```{tag}\n" + json.dumps(delta, ensure_ascii=False) + "\n```"


def current_task(context):
    prefix = "Current task "
    line = next((line for line in context.splitlines() if line.startswith(prefix)), None)
    return json.loads(line[len(prefix):]) if line else None


def evaluation_samples():
    return {
        "kind": "evaluation", "unit": "sample", "total": 180,
        "start": {"at": "2026-12-02T10:00:00+08:00", "completed": 20},
        "latest": {"at": "2026-12-02T02:00:20Z", "completed": 60},
        "source": "reports/evaluation.log counted samples",
    }


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workspace-agent-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project with spaces"
        self.root.mkdir()
        self.docs = self.root / "docs"
        self.docs.mkdir()
        (self.docs / "proof.txt").write_text("verified\n", encoding="utf-8")
        self.store = installed(self.root)

    def hook(self, client, event, session, turn=None, **payload):
        if turn is not None:
            payload["turn_id"] = turn
        return self.store.hook(client, {
            "cwd": str(self.docs), "session_id": session, "hook_event_name": event, **payload,
        })

    def submit(self, client, session, query, turn=None, *, legacy=True):
        context = self.hook(client, "UserPromptSubmit", session, turn, prompt=query)["hookSpecificOutput"]["additionalContext"]
        if legacy:
            # Existing Stop fixtures represent turns submitted before the recording tool was installed.
            reference = re.search(r"workspace_agent\.py record ([0-9a-f]+)", context).group(1)
            path = self.store.file("_runtime", "turns", f"{reference}.json")
            snapshot = json.loads(path.read_bytes())
            snapshot.pop("writeback", None)
            write_json(path, snapshot)
        return context

    def finish(self, client, session, delta, turn=None):
        return self.hook(client, "Stop", session, turn, last_assistant_message=block(delta))

    def recording_command(self, context):
        turn_id = re.search(r"workspace_agent\.py record ([0-9a-f]+)", context).group(1)
        return turn_id, [sys.executable, str(self.root / ".workspace-agent/workspace_agent.py"), "record", turn_id]

    def control(self, *args, check=True):
        return subprocess.run(
            [sys.executable, str(CONTROL), *args, "--workspace", str(self.root)],
            text=True, capture_output=True, check=check,
            env={**os.environ, "CODEX_HOME": str(self.root.parent / "empty-codex-home")},
        )

    def create(self):
        self.submit("codex", "first", "Begin the ridge inventory", "start")
        self.finish("codex", "first", {
            "new_task": {"title": "Ridge inventory", "goal": "Verify the new inventory", "aliases": ["ridgeline"]},
            "status": "waiting", "summary": "Data prepared. RIDGE-FIRST", "next": "Cross-check the count",
            "evidence": ["docs/proof.txt"],
            "paths": [{"host": "lab-node", "path": "/var/data/ridge", "purpose": "Source inventory"}],
            "memory": [{"title": "Ridge inventory rule", "content": "Check the inactive entries too.", "aliases": ["ridge"]}],
        }, "start")
        task = json.loads(self.store.file("task_abstract", "tasks.json").read_text())[0]
        return task["id"]

    def create_second_task(self):
        self.submit("codex", "second-owner", "Start a separate project item", "start")
        self.finish("codex", "second-owner", {
            "new_task": {"title": "Watershed verification", "goal": "Check the second fixture", "aliases": ["BioStitch"]},
            "status": "waiting", "summary": "The second fixture is ready.",
            "memory": [{"title": "Watershed memory", "content": "SECOND-RECALL-MARKER"}],
        }, "start")
        index = json.loads(self.store.file("task_abstract", "tasks.json").read_text())
        return next(row["id"] for row in index if row["title"] == "Watershed verification")

    def test_two_way_capture_path_and_corrected_memory(self):
        task = self.create()
        self.assertEqual(len(list(self.store.file("path_index").glob("P-*.json"))), 2)
        context = self.submit("claude", "second", "Continue " + task)
        old = self.store.shortlist("ridge", task)[0]["id"]
        self.assertIn("RIDGE-FIRST", context)
        self.assertIn(old, context)
        self.finish("claude", "second", {
            "task_id": task, "status": "done",
            "summary": "Check passed. " + ("Matched source proof. " * 29) + "RIDGE-SECOND",
            "verification": "Cross-checked against the observed count",
            "evidence": ["docs/proof.txt"],
            "memory": [{"title": "Ridge inventory rule", "content": "Only count active entries.", "supersedes": old}],
        })
        context = self.submit("codex", "fresh", task, "recall")
        self.assertIn("RIDGE-SECOND", context)
        self.assertIn("Only count active entries", context)
        self.assertNotIn("Check the inactive entries", context)
        self.assertLessEqual(len(context.encode("utf-8")), MAX_CONTEXT_BYTES)
        statuses = json.loads(self.store.file("history-todo", "status.json").read_text())
        self.assertEqual([row["id"] for row in statuses["done"]], [task])
        self.assertEqual(statuses["waiting"], [])

    def test_project_memory_reuses_topics_and_preserves_replaced_notes(self):
        def save(title, content, replacements=None):
            context = self.submit("codex", "memory-maintainer", title, legacy=False)
            turn_id, _ = self.recording_command(context)
            note = {"title": title, "content": content}
            if replacements is not None:
                note["supersedes"] = replacements
            return self.store.record_update(turn_id, {"memory": [note]}, self.root)

        def memory_index():
            return json.loads(self.store.file("memory_index", "index.json").read_bytes())

        self.assertEqual(save("Archive handoff", "Use the original bundle."), "applied")
        self.assertEqual(save("Bundle for handoff", "Use the original bundle."), "no_change")
        with self.assertRaisesRegex(ValueError, "include its ID in supersedes"):
            save("archive handoff。", "Use the verified copy.")
        self.assertEqual(save("Where to find the files", "Check the release directory."), "applied")
        earlier = {row["title"]: row["id"] for row in memory_index()}
        with self.assertRaisesRegex(ValueError, "include its ID in supersedes"):
            save("Archive handoff", "Check the release directory.", earlier["Archive handoff"])
        originals = {
            ref: self.store.file("memory", f"{ref}.md").read_bytes() for ref in earlier.values()
        }
        self.assertEqual(
            save("Archive handoff", "Verify the bundle in the release directory.", list(originals)), "applied"
        )
        with self.store.lock():
            self.assertEqual(self.store.checkpoint(), 3)
            write_json(self.store.file("_runtime", "checkpoint.json"), {"sequence": 2})
            self.store.reconcile()
            self.assertEqual(self.store.checkpoint(), 3)
        rows = {row["id"]: row for row in memory_index()}
        active = [row for row in rows.values() if row["state"] == "active"]
        self.assertEqual([row["title"] for row in active], ["Archive handoff"])
        for ref, body in originals.items():
            self.assertEqual(rows[ref]["state"], "superseded")
            self.assertEqual(rows[ref]["replaced_by"], active[0]["id"])
            self.assertEqual(self.store.file("memory", f"{ref}.md").read_bytes(), body)

    def test_stale_conflict_and_traversal(self):
        task = self.create()
        self.submit("codex", "writer", task, "work")
        self.submit("claude", "observer", task)
        common = {"task_id": task, "status": "waiting", "next": "Verify", "evidence": ["docs/proof.txt"]}
        self.finish("codex", "writer", {**common, "summary": "first changed"}, "work")
        notice = self.finish("claude", "observer", {**common, "summary": "stale reply"})
        self.assertIn("changed in another session", notice["systemMessage"])
        self.submit("claude", "observer", task)
        notice = self.finish("claude", "observer", {**common, "summary": "invalid", "evidence": ["../outside"]})
        self.assertIn("paths must be relative", notice["systemMessage"])
        self.assertEqual(json.loads(self.store.task_file(task).read_text())["revision"], 2)

    def test_final_json_updates_task(self):
        task = self.create()
        self.submit("claude", "final-json", "Continue " + task)
        data = {"task_id": task, "status": "done", "summary": "Verified the inventory.",
                "verification": "Compared the recorded count with the source."}
        reply = "Verification complete.\n\n" + block({"count": 7}, "json") + "\n\n" + block(data, "json")
        for _ in range(2):
            self.hook("claude", "Stop", "final-json", last_assistant_message=reply)
        ledger = json.loads(self.store.task_file(task).read_text())
        self.assertEqual(ledger["status"], "done")
        self.assertEqual(ledger["revision"], 2)
        self.assertEqual(ledger["recent"][-1]["summary"], data["summary"])
        self.assertEqual(self.store.checkpoint(), 2)

    def test_standalone_json_creates_task(self):
        self.submit("codex", "bare-json", "Start a new job", "start")
        data = {"new_task": {"title": "Ridge inventory", "goal": "Verify the inventory"},
                "status": "waiting", "summary": "Ready to compare results."}
        self.hook("codex", "Stop", "bare-json", "start", last_assistant_message=json.dumps(data))
        index = json.loads(self.store.file("task_abstract", "tasks.json").read_text())
        self.assertEqual([(row["title"], row["status"]) for row in index], [("Ridge inventory", "waiting")])
        self.assertEqual(self.store.checkpoint(), 1)

    def test_json_examples_and_competing_updates_do_not_write(self):
        task = self.create()
        data = {"task_id": task, "status": "waiting", "summary": "An example update."}
        candidate = block(data, "json")
        replies = [
            candidate + "\n\nThat is the sample format.",
            "\n".join("> " + line for line in candidate.splitlines()),
            "````markdown\n" + block(data) + "\n````",
            block({**data, "result_count": 6}, "json"),
            block(data, "json") + "\n\n" + block({**data, "status": "blocked"}, "json"),
        ]
        for number, reply in enumerate(replies):
            with self.subTest(reply=reply):
                session = f"example-{number}"
                self.submit("claude", session, task)
                before = self.store.checkpoint()
                self.hook("claude", "Stop", session, last_assistant_message=reply)
                self.assertEqual(self.store.checkpoint(), before)

    def test_final_json_preserves_writeback_guards(self):
        task = self.create()
        data = {"task_id": task, "status": "done", "summary": "Verified the inventory."}
        for number, (update, reason) in enumerate([
            (data, "needs evidence"),
            ({**data, "verification": "Checked", "task_id": "T-000000000000"}, "task selected"),
            ({**data, "evidence": ["../outside"]}, "paths must be relative"),
        ]):
            with self.subTest(reason=reason):
                session = f"invalid-{number}"
                self.submit("claude", session, task)
                response = self.hook("claude", "Stop", session, last_assistant_message=block(update, "json"))
                self.assertIn(reason, response["systemMessage"])
                self.assertEqual(self.store.checkpoint(), 1)

    def test_tool_recording_keeps_ordinary_json_out_of_automatic_writeback(self):
        task = self.create()
        data = {"task_id": task, "status": "done", "summary": "Inventory verified with the tool.",
                "evidence": ["docs/proof.txt"]}
        self.submit("codex", "example", task, "example", legacy=False)
        self.hook("codex", "Stop", "example", "example", last_assistant_message=block(data, "json"))
        self.assertEqual(self.store.checkpoint(), 1)

        context = self.submit("claude", "actual", task, legacy=False)
        _, command = self.recording_command(context)
        for outcome in ("applied", "replayed"):
            result = subprocess.check_output(command, input=json.dumps(data), text=True, cwd=self.docs)
            self.assertEqual(json.loads(result), {"outcome": outcome})
        self.hook("claude", "Stop", "actual", last_assistant_message="Inventory verified.")
        self.assertEqual(self.store.checkpoint(), 2)
        result = probe(self.docs, task)
        self.assertIn(data["summary"], result["context"])
        self.assertEqual(current_task(result["context"])["status"], "done")

    def test_recording_tool_checks_current_turn_and_preserves_conflict_protection(self):
        task = self.create()
        old = self.submit("claude", "overlap", task, legacy=False)
        current = self.submit("claude", "overlap", task, legacy=False)
        other = self.submit("codex", "parallel", task, "one", legacy=False)
        old_id, _ = self.recording_command(old)
        current_id, _ = self.recording_command(current)
        other_id, _ = self.recording_command(other)
        data = {"task_id": task, "status": "waiting", "summary": "Current turn update."}
        with self.assertRaisesRegex(ValueError, "no longer current"):
            self.store.record_update(old_id, data, self.root)
        with self.assertRaisesRegex(ValueError, "current project's"):
            self.store.record_update(current_id, data, self.root.parent)
        self.hook("claude", "Stop", "overlap", last_assistant_message="Earlier round completed.")
        self.assertEqual(self.store.record_update(current_id, data, self.root), "applied")
        self.assertEqual(self.store.record_update(other_id, data, self.root), "conflict")
        self.hook("codex", "Interrupt", "parallel", "one")
        with self.assertRaisesRegex(ValueError, "no longer current"):
            self.store.record_update(other_id, {"memory": [{"title": "Late", "content": "Interrupted"}]}, self.root)
        self.assertEqual(self.store.checkpoint(), 2)

    def test_one_turn_records_several_tasks_and_each_distinct_update_once(self):
        task, other = self.create(), self.create_second_task()
        turn, _ = self.recording_command(self.submit("claude", "batch", "Do three things", legacy=False))
        done = {"status": "done", "verification": "Checked."}
        updates = [
            {"task_id": task, "summary": "Inventory verified.", **done,
             "memory": [{"title": "Ridge source", "content": "Ridge entries come from the field log."}]},
            {"task_id": other, "summary": "Second task verified.", **done,
             "memory": [{"title": "Rounding", "content": "Totals keep two decimals."}]},
            {"new_task": {"title": "Pressure table", "goal": "Convert bar to psi"}, "summary": "Table added.", **done},
            {"new_task": {"title": "Volume table", "goal": "Convert litres"}, "summary": "Table added.", **done},
        ]
        start = self.store.checkpoint()
        for update in updates[:3]:
            self.assertEqual(self.store.record_update(turn, update, self.root), "applied")
        with patch.object(self.store, "project_memory", side_effect=OSError("Interruption after journaling")):
            with self.assertRaises(OSError):
                self.store.record_update(turn, updates[3], self.root)
        for update in updates:
            self.assertEqual(self.store.record_update(turn, update, self.root), "replayed")
        self.assertEqual(self.store.record_update(turn, {"task_id": task, "summary": "Added a header.", **done},
                                                  self.root), "applied")
        self.assertEqual(self.store.checkpoint(), start + 5)
        tasks = {row["title"]: row for row in json.loads(self.store.file("task_abstract", "tasks.json").read_text())}
        self.assertEqual(tasks["Pressure table"]["status"], "done")
        self.assertNotEqual(tasks["Pressure table"]["id"], tasks["Volume table"]["id"])
        self.assertEqual(json.loads(self.store.task_file(task).read_text())["revision"], 3)
        titles = [row["title"] for row in json.loads(self.store.file("memory_index", "index.json").read_text())]
        self.assertEqual((len(titles), titles.count("Ridge source"), titles.count("Rounding")), (4, 1, 1))

        self.assertEqual(self.store.record_update(turn, {"memory": [{"title": "Late", "content": "Saved last."}]},
                                                  self.root), "applied")
        session = json.loads(self.store.file("_runtime", "sessions", f"{digest('claude', 'batch')}.json").read_text())
        self.assertEqual(session["last_task_id"], task)
        self.assertEqual(self.hook("claude", "Stop", "batch"), {})
        self.submit("claude", "batch", "Next question", legacy=False)
        with self.assertRaisesRegex(ValueError, "no longer current"):
            self.store.record_update(turn, {"task_id": task, "summary": "Too late.", **done}, self.root)

    def test_conflicting_update_can_be_merged_after_reading_the_latest_revision(self):
        task = self.create()
        first, _ = self.recording_command(self.submit("claude", "first", task, legacy=False))
        _, command = self.recording_command(self.submit("claude", "second", "The totals look wrong", legacy=False))

        def record(update):
            return json.loads(subprocess.check_output(command, input=json.dumps(update), text=True, cwd=self.root))

        update = {"task_id": task, "status": "in_progress", "summary": "Added the reverse table."}
        self.store.record_update(first, {**update, "summary": "Fixed the totals.", "next": "Review"}, self.root)
        response = record(update)
        self.assertEqual(response["outcome"], "conflict")
        self.assertEqual(response["current"]["revision"], 2)
        self.assertEqual(response["current"]["recent"][-1], "Fixed the totals.")
        self.assertIn("base_revision 2", response["action"])
        self.assertEqual(record({**update, "base_revision": 1})["outcome"], "conflict")
        self.assertEqual(record({**update, "base_revision": 2}), {"outcome": "applied"})
        state = json.loads(self.store.task_file(task).read_text())
        self.assertEqual([entry["summary"] for entry in state["recent"]], ["Fixed the totals.", update["summary"]])
        self.assertEqual(self.hook("claude", "Stop", "second"), {})

    def test_recording_tool_accepts_an_explicit_task_when_the_prompt_match_is_wrong_or_missing(self):
        task = self.create()
        other = self.create_second_task()
        update = {"task_id": task, "status": "in_progress", "summary": "Recounted the ridge entries."}
        prompts = {"unmatched": "The totals look wrong", "ambiguous": f"Compare {task} and {other}", "mismatched": other}
        turns = {}
        for revision, (session, prompt) in enumerate(prompts.items(), 2):
            turns[session], _ = self.recording_command(self.submit("claude", session, prompt, legacy=False))
            self.assertEqual(self.store.record_update(turns[session], update, self.root), "applied")
            self.assertEqual(json.loads(self.store.task_file(task).read_text())["revision"], revision)
        self.assertEqual(json.loads(self.store.task_file(other).read_text())["revision"], 1)

        late, _ = self.recording_command(self.submit("claude", "late", "The totals look wrong", legacy=False))
        fresh, _ = self.recording_command(self.submit("codex", "fresh", task, "one", legacy=False))
        with self.assertRaisesRegex(ValueError, "Unknown task_id"):
            self.store.record_update(late, {**update, "task_id": "T-000000000000"}, self.root)
        self.assertEqual(self.store.record_update(fresh, update, self.root), "applied")
        self.assertEqual(self.store.record_update(late, update, self.root), "conflict")
        self.assertEqual(self.store.record_update(late, {**update, "task_id": other}, self.root), "applied")

        # Separate work gets its own task even when the prompt resembles others.
        write_json(self.store.file("history-todo", "to-verify.json"), [{
            "key": "tide", "title": "Tide survey", "status": "to_verify", "summary": "Check", "next": "", "sources": []}])
        for number, prompt in enumerate((task, f"Compare {task} and {other}", "Tide survey")):
            turn, _ = self.recording_command(self.submit("claude", f"separate-{number}", prompt, legacy=False))
            new = {"status": "todo", "summary": "Planned."}
            for title, reason in (("ridge INVENTORY.", task), ("ridgeline", task), ("Tide survey", "needs verification")):
                with self.assertRaisesRegex(ValueError, reason):
                    self.store.record_update(turn, {**new, "new_task": {"title": title, "goal": "Again"}}, self.root)
            title = f"Separate item {number}"
            self.assertEqual(self.store.record_update(turn, {**new, "new_task": {"title": title, "goal": "New"}}, self.root),
                             "applied")
            self.assertIsNotNone(self.store.find_task(title))

        # Turns submitted before an upgrade keep the earlier rule.
        old, _ = self.recording_command(self.submit("claude", "upgraded", "The totals look wrong", legacy=False))
        path = self.store.file("_runtime", "turns", f"{old}.json")
        write_json(path, {key: value for key, value in json.loads(path.read_text()).items() if key != "base_sequence"})
        with self.assertRaisesRegex(ValueError, "task selected"):
            self.store.record_update(old, update, self.root)

    def test_overview_status_follows_records_without_changing_the_prose(self):
        self.control("init", "--history-limit", "0")
        path = self.store.file("OVERVIEW.md")
        marker, prose = split_overview(path.read_text())
        self.assertIn("还没有任务和记忆", path.read_text())
        task = self.create()
        text = path.read_text()
        for expected in ("等待 1", "Ridge inventory", task, "RIDGE-FIRST", "Cross-check the count", "Ridge inventory rule"):
            self.assertIn(expected, text)
        self.assertEqual((split_overview(text)[0][0], split_overview(text)[1]), (marker[0], prose))
        self.assertEqual(json.loads(self.control("doctor").stdout)["checks"]["overview"], "generated")

        self.submit("claude", "finish", task)
        update = {"task_id": task, "status": "done", "summary": "Count matched.", "verification": "Compared the source"}
        path.write_text(text.replace("## 项目概况", "## 项目概况\n\nHand-written note."))
        self.finish("claude", "finish", update)
        text = path.read_text()
        self.assertIn("已完成 1", text)
        self.assertRegex(text, r"Ridge inventory（\d{4}-\d{2}-\d{2}）Count matched\.")
        self.assertIn("Hand-written note.", text)
        self.assertEqual(text.count("workspace-agent-status:start"), 1)
        self.assertEqual(json.loads(self.control("doctor").stdout)["checks"]["overview"], "edited_or_unowned")

        # A damaged section is reported and never blocks the saved record.
        damaged = text.replace("<!-- workspace-agent-status:end -->", "")
        path.write_text(damaged)
        self.submit("claude", "finish", task)
        self.finish("claude", "finish", {**update, "summary": "Count matched again."})
        self.assertEqual(self.store.checkpoint(), 3)
        self.assertEqual(path.read_text(), damaged)
        self.assertEqual(json.loads(self.control("doctor", check=False).stdout)["status"], "needs_attention")

    def test_recorded_overview_edits_are_exact_owned_and_replayed_once(self):
        self.control("init", "--history-limit", "0")
        path = self.store.file("OVERVIEW.md")
        old = "已建立工作区的目录与来源索引，可据此补充项目目的和近期进展。"
        note = {"memory": [{"title": "Release status", "content": "Version 0.3 shipped."}]}

        def record(session, delta):
            turn, _ = self.recording_command(self.submit("claude", session, "Update the summary", legacy=False))
            return turn, self.store.record_update(turn, delta, self.root)

        for session, (edit, reason) in enumerate((
            ({"old": "not present", "new": "text"}, "exactly once"),
            ({"old": "工作区", "new": "text"}, "exactly once"),
            ({"old": old, "new": "<!-- workspace-agent-status:start -->"}, "reserved"),
            ({"old": old}, "exact old text"),
        )):
            with self.subTest(edit=edit), self.assertRaisesRegex(ValueError, reason):
                record(f"invalid-{session}", {**note, "overview": [edit]})
        self.assertEqual(self.store.checkpoint(), 0)

        turn, _ = self.recording_command(self.submit("claude", "interrupted", "Update the summary", legacy=False))
        delta = {**note, "overview": [{"old": old, "new": old + "0.3 已发布。"}]}
        with patch.object(self.store, "project_overview", side_effect=OSError("Interruption after the edit")):
            with self.assertRaises(OSError):
                self.store.record_update(turn, delta, self.root)
        self.assertEqual(self.store.record_update(turn, delta, self.root), "replayed")
        self.assertEqual(path.read_text().count("0.3 已发布。"), 1)
        self.assertIn("Release status", path.read_text())
        self.assertEqual(json.loads(self.control("doctor").stdout)["checks"]["overview"], "generated")

        path.write_text(path.read_text().replace("0.3 已发布。", "0.4 已发布。"))
        edit = {"overview": [{"old": "0.3 已发布。", "new": "0.4 已发布。"}]}
        self.assertEqual(record("direct", edit)[1], "no_change")

    def transcript(self, client, *commands, tool=None):
        path = self.root.parent / f"{client}.jsonl"
        rows = []
        for command in commands:
            if client == "claude":
                call = {"type": "tool_use", "name": tool or "Bash", "input": {"command": command}}
                rows.append({"timestamp": "2099-01-01T00:00:00.000Z", "message": {"content": [call]}})
            else:
                script = f"text(await tools.exec_command({{cmd:{json.dumps(command)}}}))"
                call = {"type": "custom_tool_call", "name": tool or "exec", "input": script}
                rows.append({"timestamp": "2099-01-01T00:00:00.000Z", "payload": call})
        old = {"timestamp": "2000-01-01T00:00:00Z", "message": {"content": [{"type": "tool_use", "name": "Write", "input": {}}]}}
        # Claude also stores untimed copies of earlier requests, which can hold calls from any turn.
        copies = [{"type": "api-request-blob", "message": old["message"]}] if client == "claude" else []
        path.write_text("".join(json.dumps(row) + "\n" for row in [old, *rows, *copies]) + "{broken\n")
        return str(path)

    def test_stop_asks_once_for_a_record_after_unrecorded_changes(self):
        def stop(client, session, transcript, **payload):
            return self.hook(client, "Stop", session, "turn" if client == "codex" else None,
                             transcript_path=transcript, last_assistant_message="Finished.", **payload)

        def submit(client, session):
            context = self.submit(client, session, "Fix the export", "turn" if client == "codex" else None, legacy=False)
            return self.recording_command(context)

        for client in ("claude", "codex"):
            edited = self.transcript(client, "sed -i '' 's/a/b/' docs/proof.txt")
            with self.subTest(client=client):
                turn, command = submit(client, "edited")
                response = stop(client, "edited", edited)
                text = (response["reason"] if client == "codex" else response["hookSpecificOutput"]["additionalContext"])
                self.assertEqual(response.get("decision"), "block" if client == "codex" else None)
                self.assertIn("files changed", text)
                self.assertIn(f"record {turn}", text)
                note = {"memory": [{"title": f"Export fix {client}", "content": f"Saved after the reminder by {client}."}]}
                self.assertEqual(self.store.record_update(turn, note, self.root), "applied")
                self.assertEqual(stop(client, "edited", edited, stop_hook_active=True), {})

                submit(client, "ignored")
                self.assertTrue(stop(client, "ignored", edited))
                self.assertEqual(stop(client, "ignored", edited), {})

                submit(client, "read-only")
                self.assertEqual(stop(client, "read-only", self.transcript(client, "cat docs/proof.txt | head")), {})
                submit(client, "missing-transcript")
                self.assertEqual(stop(client, "missing-transcript", str(self.root / "absent.jsonl")), {})
                submit(client, "continued")
                self.assertEqual(stop(client, "continued", edited, stop_hook_active=True), {})

                quiet = self.transcript(client, "ls")
                _, command = submit(client, "failed")
                for payload in ("{not json", json.dumps({"task_id": "T-000000000000", "status": "todo", "summary": "x"})):
                    self.assertEqual(subprocess.run(command, input=payload, text=True, capture_output=True,
                                                    cwd=self.root).returncode, 1)
                response = stop(client, "failed", quiet)
                self.assertIn("Unknown task_id", json.dumps(response))

                turn, _ = submit(client, "nothing-new")
                self.assertEqual(self.store.record_update(turn, {"memory": []}, self.root), "no_change")
                self.assertEqual(stop(client, "nothing-new", self.transcript(client, "echo hi > docs/new.txt")), {})

    def test_changes_made_by_a_claude_subagent_count_for_the_turn(self):
        transcript = Path(self.transcript("claude", "git status"))
        folder = transcript.with_suffix("") / "subagents"
        folder.mkdir(parents=True)
        for name, stamp, expected in (("earlier", "2000-01-01T00:00:00Z", False), ("current", "2099-01-01T00:00:00Z", True)):
            with self.subTest(name=name):
                call = {"type": "tool_use", "name": "Edit", "input": {}}
                (folder / f"agent-{name}.jsonl").write_text(json.dumps({"timestamp": stamp, "message": {"content": [call]}}))
                self.submit("claude", name, "Fix the export with a subagent", legacy=False)
                self.assertEqual(bool(self.hook("claude", "Stop", name, transcript_path=str(transcript))), expected)

    def test_message_sent_mid_work_keeps_earlier_changes_in_the_final_check(self):
        for event, expected in ((None, True), ("Stop", False)):
            with self.subTest(event=event):
                session = f"steered-{event}"
                self.submit("claude", session, "Fix the export", legacy=False)
                path = max(self.store.file("_runtime", "turns").glob("*.json"), key=lambda item: item.stat().st_mtime_ns)
                write_json(path, {**json.loads(path.read_text()), "work_started_at": "2026-01-01T00:00:00+00:00"})
                transcript = self.root.parent / "steered.jsonl"
                call = {"type": "tool_use", "name": "Edit", "input": {}}
                transcript.write_text(json.dumps({"timestamp": "2026-01-01T00:00:05Z", "message": {"content": [call]}}) + "\n")
                if event:
                    self.hook("claude", event, session, stop_hook_active=True)
                self.submit("claude", session, "Also check the header", legacy=False)
                self.assertEqual(bool(self.hook("claude", "Stop", session, transcript_path=str(transcript))), expected)

    def test_shell_changes_are_told_apart_from_reads_and_scratch_work(self):
        changes = (
            "echo done > notes.md", "python3 build.py >> 'build log.txt'", "git -c user.name=x commit -m 'done'",
            "cp /tmp/draft.md docs/draft.md", "cd src && sed -i '' 's/a/b/' app.py",
            "python3 - <<'E'\nopen('app.py','w').write(s)\nE", "ssh node 'cat report > /data/report.txt'",
            "cat > docs/new.md <<'EOF'\ntext\nEOF",
        )
        reads = (
            "rg -n 'a > b.txt' src 2>/dev/null | head", "git status && git log -1", "awk '$3 > 5' data.csv",
            "python3 - <<'E'\nprint(open('app.py').read())\nE", "ls 2>&1", "rm -rf build", "echo done > /dev/null",
            "cd /private/tmp/work && echo x > a.txt", "S=/tmp/work; cp docs/proof.txt $S/copy.txt",
            "python3 -c 'print(1 if 3 > 2 else 0)'",
        )
        for command in changes:
            with self.subTest(command=command):
                self.assertTrue(writes_files(command))
        for command in reads:
            with self.subTest(command=command):
                self.assertFalse(writes_files(command))

    def test_run_estimate_is_computed_and_preserved_during_an_active_run(self):
        estimate = evaluation_samples()
        context = self.submit("codex", "evaluate", "新建任务：分批评测", legacy=False)
        _, command = self.recording_command(context)
        creation = {"new_task": {"title": "分批评测", "goal": "评完全部样本"}, "status": "in_progress",
                    "summary": "稳定推进，已核对日志。", "run_estimate": estimate}
        report = subprocess.check_output(command, input=json.dumps(creation), text=True, cwd=self.docs)
        self.assertEqual(json.loads(report), {"outcome": "applied"})

        def index_row():
            return json.loads(self.store.file("task_abstract", "tasks.json").read_bytes())[0]

        task = index_row()["id"]
        common = {"task_id": task, "status": "in_progress", "summary": "继续核对。"}

        def record(**changes):
            context = self.submit("claude", "handoff", task, legacy=False)
            turn_id, _ = self.recording_command(context)
            self.assertEqual(self.store.record_update(turn_id, {**common, **changes}, self.root), "applied")

        expected = {**estimate, "start": {"at": "2026-12-02T02:00:00+00:00", "completed": 20},
                    "latest": {"at": "2026-12-02T02:00:20+00:00", "completed": 60},
                    "rate": 2, "finish_at": "2026-12-02T02:01:20+00:00"}
        self.assertEqual(index_row()["run_estimate"], expected)
        self.assertEqual(json.loads(self.store.task_file(task).read_bytes())["run_estimate"], expected)
        handoff = self.submit("codex", "other-client", task, legacy=False)
        self.assertLessEqual(len(handoff.encode("utf-8")), MAX_CONTEXT_BYTES)
        self.assertEqual(current_task(handoff)["run_estimate"]["finish_at"], expected["finish_at"])
        self.assertNotIn(estimate["source"], handoff)

        record(summary="继续这一阶段，验收材料准备中。")
        self.assertEqual(index_row()["run_estimate"], expected)
        stale_turn, _ = self.recording_command(handoff)
        self.assertEqual(self.store.record_update(stale_turn, {**common, "run_estimate": None}, self.root), "conflict")
        record(run_estimate={**estimate, "latest": {"at": "2026-12-02T02:00:50Z", "completed": 100}})
        self.assertEqual(index_row()["run_estimate"]["finish_at"], "2026-12-02T02:01:40+00:00")

        record(run_estimate=None, summary="已重启，等待新的读数。")
        self.assertEqual(index_row()["status"], "in_progress")
        self.assertNotIn("run_estimate", index_row())
        record(run_estimate={
            **estimate, "total": 11,
            "start": {"at": "2026-12-02T02:00:20.000001Z", "completed": 0},
            "latest": {"at": "2026-12-02T02:00:20.000002Z", "completed": 10},
        })
        self.assertEqual(index_row()["run_estimate"]["finish_at"], "2026-12-02T02:00:20.000003+00:00")
        record(run_estimate=estimate)
        record(status="done", verification="已核对全部样本。")
        self.assertNotIn("run_estimate", index_row())
        self.assertNotIn("run_estimate", json.loads(self.store.task_file(task).read_bytes()))
        self.control("doctor")

    def test_run_estimate_requires_measured_progress_and_an_active_run(self):
        task = self.create()
        context = self.submit("codex", "samples", task, legacy=False)
        turn_id, _ = self.recording_command(context)
        update = {"task_id": task, "status": "in_progress", "summary": "Attempting a progress update."}
        estimate = evaluation_samples()
        for overrides in (
            {"kind": "code"},
            {"total": True},
            {"latest": {**estimate["latest"], "completed": 20}},
            {"latest": {**estimate["latest"], "completed": 180}},
            {"latest": {**estimate["latest"], "at": "2026-12-02T02:00:00Z"}},
            {"latest": {**estimate["latest"], "at": "2026-12-02T02:00:20"}},
            {"rate": 2},
            {"finish_at": "2026-12-02T02:01:20Z"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.store.record_update(turn_id, {**update, "run_estimate": {**estimate, **overrides}}, self.root)
        with self.assertRaisesRegex(ValueError, "in-progress task"):
            self.store.record_update(turn_id, {**update, "status": "waiting", "run_estimate": estimate}, self.root)
        self.assertEqual(self.store.checkpoint(), 1)
        self.assertEqual(self.store.record_update(turn_id, update, self.root), "applied")
        self.assertNotIn("run_estimate", json.loads(self.store.task_file(task).read_bytes()))

    def test_ambiguous_work_is_remembered_at_project_level_without_touching_candidates(self):
        for i in range(3):
            self.submit("codex", f"create-{i}", "新建任务：比较 27B 模型")
            self.finish("codex", f"create-{i}", {
                "new_task": {"title": f"27B 三模型评测总表 分支{i}", "goal": "对照评测方法"},
                "status": "waiting", "summary": f"已核实分支进展 {i}",
            })
        query = "请处理 27B 三模型评测总表"
        result = self.store.context(query)
        self.assertEqual(result["task_resolution"], "needs_choice")
        self.assertEqual(len(result["task_candidates"]), 3)
        self.assertTrue(all("summary" in choice for choice in result["task_candidates"]))
        self.assertNotIn("choose a single task ID", result["context"])
        last_task = result["task_candidates"][0]["id"]
        self.submit("claude", "report", last_task, legacy=False)
        context = self.submit("claude", "report", query, legacy=False)
        turn_id, _ = self.recording_command(context)
        before = {path: path.read_bytes() for directory in ("task", "task_abstract", "history-todo")
                  for path in self.store.file(directory).rglob("*.json")}
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.store.record_update(turn_id, {"new_task": {"title": "27b 三模型评测总表 分支0。", "goal": "Duplicate"},
                                               "status": "waiting", "summary": "Unclear owner."}, self.root)
        note = {"memory": [{"title": "27B 三模型评测总表",
                           "content": "总表已合并并核对。下次使用合并后的总表。 REPORT-VERIFIED",
                           "evidence": ["docs/proof.txt"]}]}
        with patch.object(self.store, "project_memory", side_effect=OSError("Interruption after journaling")):
            with self.assertRaises(OSError):
                self.store.record_update(turn_id, note, self.root)
        self.assertEqual(self.store.record_update(turn_id, note, self.root), "replayed")
        self.hook("claude", "Stop", "report", last_assistant_message="总表已合并并核对。")
        self.assertEqual(self.store.checkpoint(), 4)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        session = json.loads(self.store.file("_runtime", "sessions", f"{digest('claude', 'report')}.json").read_bytes())
        self.assertEqual(session["last_task_id"], last_task)
        catalog = json.loads(self.store.file("memory_index", "index.json").read_bytes())
        self.assertEqual(len(catalog), 1)
        self.assertIsNone(catalog[0]["task_id"])
        for followup in (probe(self.docs, query)["context"], self.submit("codex", "recall", query, "recall", legacy=False)):
            self.assertIn("REPORT-VERIFIED", followup)
            self.assertIn("docs/proof.txt", followup)
            self.assertLessEqual(len(followup.encode("utf-8")), MAX_CONTEXT_BYTES)

    def test_rechecked_evidence_remains_recent(self):
        task = self.create()
        evidence = [f"docs/evidence-{index}.txt" for index in range(9)]
        for path in evidence:
            (self.root / path).touch()
        for number, subset in enumerate((evidence[:5], evidence[5:8], [evidence[0], evidence[8]])):
            session = f"evidence-{number}"
            self.submit("claude", session, task)
            self.finish("claude", session, {"task_id": task, "status": "waiting",
                                            "summary": "Rechecked the listed evidence.", "evidence": subset})
        state = json.loads(self.store.task_file(task).read_text())
        paths = [json.loads(self.store.file("path_index", f"{item}.json").read_text())["path"]
                 for item in state["path_ids"][-2:]]
        self.assertEqual(state["evidence"][-2:], [evidence[0], evidence[8]])
        self.assertEqual(paths, [evidence[0], evidence[8]])

    def test_uninstall_preserves_edited_managed_instructions(self):
        instructions = self.root / "AGENTS.md"
        original = instructions.read_bytes()
        marker = original.index(b"<!-- workspace-agent:end")
        edited = original[:marker] + b"User instruction added inside the managed section.\n" + original[marker:]
        instructions.write_bytes(edited)
        settings = self.root / ".codex/hooks.json"
        before = settings.read_bytes()
        command = [sys.executable, str(INSTALLER), "uninstall", str(self.root)]
        result = subprocess.run(command, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGENTS.md", result.stderr)
        self.assertEqual(instructions.read_bytes(), edited)
        self.assertEqual(settings.read_bytes(), before)
        instructions.write_bytes(original)
        subprocess.run(command, check=True, capture_output=True)
        self.assertFalse(instructions.exists())

    def test_recovery_and_duplicate_stop(self):
        self.submit("claude", "journal", "Prepare ledger proof")
        update = {
            "new_task": {"title": "Ledger proof", "goal": "Verify a count"},
            "status": "waiting", "summary": "Ready for check", "evidence": ["docs/proof.txt"],
        }
        with patch.object(self.store, "materialize", side_effect=OSError("simulated write failure")):
            with self.assertRaises(OSError):
                self.finish("claude", "journal", update)
        with self.store.lock():
            self.assertEqual(self.store.checkpoint(), 1)
        self.finish("claude", "journal", update)
        self.finish("claude", "journal", update)
        self.assertEqual(self.store.checkpoint(), 1)
        self.assertEqual(len(list(self.store.file("_journal").glob("*.json"))), 1)
        history = [json.loads(line) for line in self.store.file("_runtime", "hooks.jsonl").read_text().splitlines()]
        self.assertEqual(history[-1]["outcome"], "replayed")
        self.assertTrue(history[-1]["duplicate"])

    def test_continuation_preserves_previous_task_without_binding_unrelated_requests(self):
        first = self.create()
        second = self.create_second_task()
        session = "continuation"
        self.assertEqual(current_task(self.submit("claude", session, first))["id"], first)
        for prompt in (f"请先别继续 {first} 的 Ridge 工作，这次只解释加法。", "今天是多少号？", "继续另一个未登记项目"):
            with self.subTest(prompt=prompt):
                context = self.submit("claude", session, prompt)
                self.assertIsNone(current_task(context))
                self.assertNotIn("Memory M-", context)
                self.hook("claude", "Stop", session, last_assistant_message="No durable change.")
        prefix = '[T3 Code: the agent in T3 thread "synthetic-parent" sent this message, not the user.]\n\n'
        self.assertEqual(current_task(self.submit("claude", session, prefix + "继续。"))["id"], first)
        self.assertEqual(current_task(self.submit("claude", session, "继续 BioStitch"))["id"], second)
        self.assertIsNone(current_task(self.submit("claude", "unbound", "继续")))
        self.assertEqual(self.store.checkpoint(), 2)

    def test_task_recall_filters_other_tasks_before_selection(self):
        self.create()
        other_note = self.store.shortlist("Ridge")[0]["id"]
        title = "Ridge inventory export"
        context = self.submit("codex", "export", "Create task " + title, legacy=False)
        turn_id, _ = self.recording_command(context)
        self.store.record_update(turn_id, {
            "new_task": {"title": title, "goal": "Export the counts"},
            "status": "waiting", "summary": "Export queued.",
        }, self.root)

        query = "Continue " + title
        result = probe(self.docs, query)
        self.assertEqual(current_task(result["context"])["title"], title)
        self.assertNotIn(other_note, result["context"])
        self.assertNotIn(other_note, self.submit("claude", "reader", query, legacy=False))
        ambiguous = self.store.context("Continue Ridge")
        self.assertEqual(ambiguous["task_resolution"], "needs_choice")
        self.assertEqual(ambiguous["memory_ids"], [])

        command = [sys.executable, str(self.root / ".workspace-agent/workspace_agent.py"), "--workspace", str(self.root)]
        self.assertEqual(json.loads(subprocess.check_output([*command, "candidates", query])), [])
        self.assertEqual(json.loads(subprocess.check_output([*command, "context", query]))["memory_ids"], [])
        attempt = subprocess.run([*command, "prepare-selection", query, "--picks", other_note], capture_output=True)
        self.assertNotEqual(attempt.returncode, 0)
        self.assertEqual(self.store.context(other_note)["memory_ids"], [other_note])
        self.assertEqual(self.store.context("check inactive entries")["memory_ids"], [other_note])

    def test_project_note_title_and_alias_take_priority_over_a_fuzzy_task_match(self):
        task = self.create()
        note = {"title": "Ridge inventory protocol", "aliases": ["Inventory Ridge policy"],
                "content": "PROJECT-PROTOCOL"}
        context = self.submit("claude", "author", note["title"], legacy=False)
        turn_id, _ = self.recording_command(context)
        self.store.record_update(turn_id, {"memory": [note]}, self.root)

        for query in (note["title"], "Inventory Ridge policy。"):
            with self.subTest(query=query):
                result = probe(self.docs, query)
                self.assertIsNone(result["task_id"])
                self.assertNotIn("source", result)
                self.assertIn("PROJECT-PROTOCOL", result["context"])
                self.assertNotIn("Check the inactive entries", result["context"])
                injected = self.submit("codex", "reader", query, legacy=False)
                self.assertIsNone(current_task(injected))
                self.assertIn("PROJECT-PROTOCOL", injected)

        for query in ("Continue " + note["title"], note["title"] + " 标记完成"):
            self.assertEqual(self.store.context(query)["task_id"], task)
        self.assertNotIn("PROJECT-PROTOCOL", self.store.context("Ridge inventory")["context"])
        shared = self.store.context(task + " Inventory Ridge policy")
        self.assertIn("PROJECT-PROTOCOL", shared["context"])
        self.assertIn("Check the inactive entries", shared["context"])

    def test_unknown_or_multiple_task_ids_keep_writeback_unbound(self):
        first = self.create()
        second = self.create_second_task()
        missing = "T-FFFFFFFFFFFF"
        for index, (query, reason) in enumerate((
            (f"修改 {missing} 的 Ridge inventory", "unknown_id"),
            (f"Compare {first} and {missing}", "needs_choice"),
            (f"Update {first} and {second}", "needs_choice"),
        )):
            with self.subTest(query=query):
                match = self.store.context(query)
                self.assertIsNone(match["task_id"])
                self.assertEqual(match["task_resolution"], reason)
                self.assertEqual(match["memory_ids"], [])
                session = f"ambiguous-{index}"
                self.submit("codex", session, query)
                notice = self.finish("codex", session, {
                    "new_task": {"title": "Accidental duplicate", "goal": "should be rejected"},
                    "status": "todo", "summary": "attempted update from unclear selection",
                })
                self.assertIn("Resolve the task selection", notice["systemMessage"])
        self.assertEqual(self.store.checkpoint(), 2)

    def test_task_choices_include_pending_and_bound_generic_status_updates(self):
        final = {
            "new_task": {"title": "VeriGeo 4B 留出评测与结束标记诊断", "goal": "验收诊断"},
            "status": "done", "summary": "完成重复生成与结束标记评测", "verification": "verified",
        }
        self.submit("codex", "create", "新建任务：VeriGeo 4B 评测")
        self.finish("codex", "create", final)
        for i in range(4):
            session = f"sample-{i}"
            self.submit("codex", session, f"新建任务：第 {i} 批评测")
            self.finish("codex", session, {
                **final, "new_task": {"title": f"第 {i} 批评测成果", "goal": "验收结果"},
            })
        self.submit("codex", "hook-smoke", "新建任务：Workspace Memory 自动钩子验收")
        self.finish("codex", "hook-smoke", {
            **final, "new_task": {"title": "Workspace Memory 自动钩子验收", "goal": "测试钩子"},
        })
        self.assertEqual(self.store.checkpoint(), 6)
        pending = "核对 OmniEdu-Pro 27B 三机七项评测验收"
        write_json(self.store.file("history-todo", "to-verify.json"), [{
            "key": "pro-sevenbench", "title": pending, "status": "to_verify",
            "summary": "核对评测验收", "next": "寻找最后的验收回执", "sources": [],
        }])
        for query in (f"接手 {pending}", "接手 Pro 27B 三机七项验收"):
            with self.subTest(query=query):
                result = self.store.context(query)
                self.assertIsNone(result["task_id"])
                self.assertEqual(result["task_resolution"], "to_verify")
                self.assertEqual(result["task_candidates"][0]["title"], pending)
        for query in (
            "把评测任务标记完成",
            "这是 Workspace Agent 自动注入的 smoke。把评测任务标记完成",
            "这是 Workspace Agent 自动注入的 smoke\n把评测任务标记完成",
        ):
            with self.subTest(query=query):
                result = self.store.context(query)
                self.assertIsNone(result["task_id"])
                self.assertEqual(result["task_resolution"], "needs_choice")
                self.assertEqual(len(result["task_candidates"]), 3)
                self.assertLessEqual(len(result["context"].encode("utf-8")), MAX_CONTEXT_BYTES)

    def test_duplicate_submit_replays_the_original_snapshot_without_rewinding_the_session(self):
        first = self.create()
        second = self.create_second_task()
        query = "Continue " + first
        initial = self.submit("codex", "observer", query, "original")
        self.submit("claude", "writer", first)
        self.finish("claude", "writer", {"task_id": first, "status": "waiting", "summary": "Newer revision."})
        self.assertEqual(current_task(initial)["revision"], 1)
        self.assertEqual(current_task(self.submit("codex", "observer", second, "newer"))["id"], second)
        with patch.object(self.store, "render_context", side_effect=AssertionError("Duplicate rendered new context")):
            self.assertEqual(self.submit("codex", "observer", query, "original"), initial)
        notice = self.finish("codex", "observer", {"task_id": first, "status": "waiting",
                                                   "summary": "Stale revision."}, "original")
        self.assertIn("changed in another session", notice["systemMessage"])
        continued = current_task(self.submit("codex", "observer", "继续", "continue"))
        self.assertEqual(continued["id"], second)
        self.assertEqual(self.store.checkpoint(), 3)

    def test_duplicate_can_finish_publishing_a_saved_snapshot(self):
        task = self.create()
        session = "interrupted-publication"
        session_path = self.store.file("_runtime", "sessions", f"{digest('codex', session)}.json")

        def fail_session_write(path, value):
            if path == session_path:
                raise OSError("Interrupted before updating the session pointer")
            write_json(path, value)

        with patch("workspace_agent.write_json", side_effect=fail_session_write), self.assertRaises(OSError):
            self.submit("codex", session, task, "one")
        self.assertFalse(session_path.exists())
        with patch.object(self.store, "render_context", side_effect=AssertionError("Duplicate rendered new context")):
            self.assertEqual(current_task(self.submit("codex", session, task, "one"))["id"], task)
        self.assertEqual(json.loads(session_path.read_text())["last_task_id"], task)

    def test_preselection_is_bound_to_the_session_and_candidate_snapshot(self):
        first = self.create()
        second = self.create_second_task()
        self.submit("claude", "left", first)
        self.submit("claude", "right", second)
        runtime = self.root / ".workspace-agent/workspace_agent.py"
        command = [sys.executable, str(runtime), "--workspace", str(self.root)]
        scoped = ["--client", "claude", "--session-id", "left"]

        unbound = subprocess.run([*command, "prepare-selection", "继续", "--picks"], capture_output=True, text=True)
        self.assertNotEqual(unbound.returncode, 0)
        candidates = json.loads(subprocess.check_output([*command, "candidates", "继续", *scoped]))
        self.assertEqual([row["task_id"] for row in candidates], [first])
        prepare = [*command, "prepare-selection", "继续", *scoped, "--picks"]
        subprocess.run(prepare, check=True, capture_output=True)
        prepared = self.store.selection_file("继续", first, digest("claude", "left"))
        legacy = self.store.file("_runtime", "selections", f"{digest('继续')}.json")
        write_json(legacy, [])
        right = self.submit("claude", "right", "继续")
        self.assertIn("SECOND-RECALL-MARKER", right)
        self.assertTrue(prepared.is_file())
        self.assertTrue(legacy.is_file())
        left = self.submit("claude", "left", "继续")
        self.assertEqual(current_task(left)["id"], first)
        self.assertNotIn("Check the inactive entries", left)
        self.assertFalse(prepared.exists())

        subprocess.run(prepare, check=True, capture_output=True)
        self.submit("claude", "index-writer", first)
        self.finish("claude", "index-writer", {
            "task_id": first, "status": "waiting", "summary": "A new recall candidate was added.",
            "memory": [{"title": "New recall candidate", "content": "UPDATED-CANDIDATE-MARKER"}],
        })
        context = self.submit("claude", "left", "继续")
        self.assertIn("UPDATED-CANDIDATE-MARKER", context)
        self.assertFalse(prepared.exists())

    def test_handoff_preserves_acceptance_and_verification_with_two_memories(self):
        context = self.submit("codex", "author", "新建任务：离线导出验收", legacy=False)
        turn_id, _ = self.recording_command(context)
        task = {
            "title": "离线导出验收",
            "goal": "确认导出文件能离线打开，并保留目录、图表和中文名称。",
            "acceptance": "用三个固定样本，在两种客户端复核目录跳转、中文文件名和离线图表。",
        }
        update = {
            "new_task": task, "status": "in_progress",
            "summary": (
                "已修复导出目录跳转，前两个样本通过复查。两端都能在断网后重新打开文件，"
                "目录链接会定位到正确的章节，中文文件名也能正常显示。"
                "第三个样本还缺图表数据，需要补齐后复查样式和外部资源。"
            ),
            "next": "补齐第三个样本后，复验离线图表和目录跳转，再决定是否发布。",
            "verification": "两个客户端均通过了前两个样本的离线检查，第三个样本暂时缺少数据。",
            "evidence": ["docs/proof.txt"],
            "memory": [{"title": title, "content": title + "说明" * 60} for title in ("样本选择", "检查环境")],
        }
        self.assertEqual(self.store.record_update(turn_id, update, self.root), "applied")
        context = self.submit("claude", "reviewer", "继续离线导出验收", legacy=False)
        self.assertLessEqual(len(context.encode()), MAX_CONTEXT_BYTES)
        brief = current_task(context)
        expected = task | update
        for key in ("goal", "acceptance", "verification", "evidence", "next"):
            self.assertEqual(brief.get(key), expected[key])
        for note in update["memory"]:
            self.assertIn(note["title"], context)

    def test_context_keeps_valid_task_json_and_both_memories_under_byte_limit(self):
        task = self.create()
        for number in range(2):
            session = f"long-{number}"
            self.submit("claude", session, task)
            self.finish("claude", session, {
                "task_id": task, "status": "waiting",
                "summary": "已核验" + "\u0001" * 780 + f" HANDOFF-END-{number}",
                "next": "\t" * 180 + "NEXT-STEP-END",
                **({"memory": [{"title": "Long recall", "content": "x" * 450 + " MEMORY-END"}]} if number == 0 else {}),
            })
        context = self.submit("codex", "length-check", "Continue " + task, "length")
        self.assertLessEqual(len(context.encode("utf-8")), MAX_CONTEXT_BYTES)
        brief = current_task(context)
        self.assertEqual((brief["id"], brief["status"], brief["revision"]), (task, "waiting", 3))
        self.assertIn("HANDOFF-END-1", brief["recent"][-1]["summary"])
        self.assertIn("NEXT-STEP-END", brief["next"])
        self.assertIn("Check the inactive entries", context)
        self.assertIn("MEMORY-END", context)

    def test_project_lock_prevents_archive_race_with_stale_runtime(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.store.lock(), self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.store.agent.rename(self.root / "archived-agent")
        finally:
            os.close(fd)
        with self.assertRaises(FileNotFoundError), self.store.lock():
            self.fail("Stale runtime entered a workspace after archive")
        self.assertFalse(self.store.agent.exists())

    def test_startup_probe_finds_parent_but_stops_at_nested_worktree(self):
        nested = self.docs / "standalone"
        checkout = nested / "src"
        checkout.mkdir(parents=True)
        (nested / ".git").write_text("gitdir: worktrees/standalone\n")
        plain = self.root.parent / "empty directory"
        plain.mkdir()
        self.assertEqual(probe(self.docs, None)["workspace"], str(self.root.resolve()))
        for directory, expected_root in ((checkout, nested), (plain, plain)):
            before = sorted(directory.iterdir())
            self.assertEqual(probe(directory, "some task"), {
                "workspace": str(expected_root.resolve()), "status": "missing",
            })
            self.assertEqual(sorted(directory.iterdir()), before)
        self.assertEqual(probe(Path.home(), None)["status"], "excluded")

    def test_startup_reads_one_task_without_lock_or_personal_history(self):
        self.assertFalse(self.store.file("_runtime").exists())
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             "import runpy, sys; sys.modules['fcntl'] = None; sys.path.insert(0, sys.argv[1]); "
             "sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name='__main__')",
             str(SCRIPTS), str(START), "--workspace", str(self.docs), "--query", "inventory"],
            capture_output=True, text=True, check=True,
        )
        empty = json.loads(result.stdout)
        self.assertEqual(empty["context"], "")
        self.assertNotIn("source", empty)
        self.assertFalse(self.store.file("_runtime").exists())
        task_id = self.create()
        self.create_second_task()
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch.object(StartupContext, "lock", side_effect=AssertionError("Startup took a runtime lock")):
            result = probe(self.docs, task_id)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["task_id"], task_id)
        self.assertEqual(result["source"], f".workspace-memory/task/{task_id}/state.json")
        self.assertIn("RIDGE-FIRST", result["context"])
        self.assertIn("Check the inactive entries", result["context"])
        self.assertNotIn("SECOND-RECALL-MARKER", result["context"])
        self.assertLessEqual(len(result["context"].encode("utf-8")), MAX_CONTEXT_BYTES)
        self.assertEqual(before, {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def startup_command(self, **session):
        variables = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "", **session}
        with patch.dict(os.environ, variables):
            return shlex.split(re.search(r"run `([^`]+)`", probe(self.docs, None)["record"]).group(1))

    def test_a_session_without_hooks_records_through_the_startup_command(self):
        task = self.create()
        before = sorted(self.store.agent.rglob("*"))
        command = self.startup_command()
        late = self.startup_command(CODEX_THREAD_ID="untrusted")
        self.assertEqual(sorted(self.store.agent.rglob("*")), before)

        def record(argv, update):
            return subprocess.run(argv, input=json.dumps(update), text=True, capture_output=True, cwd=self.docs)

        update = {"task_id": task, "status": "in_progress", "summary": "Recounted without hooks."}
        extra = {"new_task": {"title": "Pressure table", "goal": "Convert bar"}, "status": "todo", "summary": "Planned."}
        for payload, outcome in ((update, "applied"), (extra, "applied"), (update, "replayed")):
            self.assertEqual(json.loads(record(command, payload).stdout), {"outcome": outcome})
        state = json.loads(self.store.task_file(task).read_text())
        self.assertEqual((state["revision"], state["recent"][-1]["client"]), (2, "other"))

        conflict = json.loads(record(late, {**update, "summary": "Added a check."}).stdout)
        self.assertEqual((conflict["outcome"], conflict["current"]["revision"]), ("conflict", 2))
        merged = {**update, "summary": "Added a check.", "base_revision": 2}
        self.assertEqual(json.loads(record(late, merged).stdout), {"outcome": "applied"})
        self.assertEqual(json.loads(self.store.task_file(task).read_text())["recent"][-1]["client"], "codex")
        self.assertEqual(json.loads(self.control("doctor").stdout)["status"], "installed")

        ahead = self.startup_command()
        ahead[ahead.index("--since") + 1] = "999"
        self.assertIn("Read the project records again", record(ahead, update).stderr)
        self.assertFalse(self.store.file("_runtime", "turns", f"{ahead[ahead.index('record') + 1]}.json").exists())
        fresh = self.startup_command()

        installed = [sys.executable, "-B", str(self.root / ".workspace-agent/workspace_agent.py")]
        self.assertIn("run `guide` first", record([*installed, "record", "--help"], None).stdout)
        self.assertIn("run `guide`", record([*installed, "record", "current"], update).stderr)
        self.assertIn("Run `guide`", record([*installed, "record", "0" * 32], update).stderr)
        before = sorted(self.store.agent.rglob("*"))
        guided = json.loads(record([*installed, "guide"], None).stdout)["record"]
        self.assertEqual(sorted(self.store.agent.rglob("*")), before)
        guided = shlex.split(re.search(r"run `([^`]+)`", guided).group(1))
        self.assertEqual(json.loads(record(guided, {**update, "summary": "Guided."}).stdout), {"outcome": "applied"})
        self.control("uninstall")
        self.assertEqual(record([*installed, "guide"], None).returncode, 1)
        self.assertNotIn("record", probe(self.docs, None))
        self.assertEqual(record(fresh, update).returncode, 1)

    def test_startup_reuses_the_turn_of_a_hooked_session(self):
        turn, _ = self.recording_command(self.submit("claude", "hooked", "Fix the export", legacy=False))
        self.assertEqual(self.startup_command(CLAUDE_CODE_SESSION_ID="hooked")[-2:], ["record", turn])
        self.assertNotIn(turn, self.startup_command(CLAUDE_CODE_SESSION_ID="another"))
        turn, _ = self.recording_command(self.submit("codex", "hooked", "Fix the export", "one", legacy=False))
        self.assertEqual(self.startup_command(CODEX_THREAD_ID="hooked")[-1], turn)
        self.hook("codex", "Interrupt", "hooked", "one")
        self.assertIn("--since", self.startup_command(CODEX_THREAD_ID="hooked"))

    def test_startup_distinguishes_legacy_detached_archive_and_damage(self):
        self.control("migrate", "--rollback")
        self.store = Workspace(self.root)
        task_id = self.create()
        result = probe(self.docs, task_id)
        self.assertEqual((result["status"], result["data_directory"]), ("available", "AGENT"))
        self.assertEqual(result["source"], f"AGENT/task/{task_id}/state.json")
        self.control("uninstall")
        result = probe(self.docs, "inventory")
        self.assertEqual((result["status"], result["reason"]), ("disabled", "detached"))
        self.assertNotIn("context", result)
        self.control("uninstall", "--archive-data")
        result = probe(self.docs, "inventory")
        self.assertEqual((result["status"], result["reason"]), ("disabled", "archived"))
        marker = next((self.root / ".workspace-agent-archives").iterdir()) / ".workspace-agent/install.json"
        marker.write_text("{}\n")
        result = probe(self.docs, None)
        self.assertEqual(result["status"], "damaged")
        self.assertIn("metadata", result["detail"])

    def test_startup_searches_large_index_and_rejects_linked_records(self):
        task_id = self.create()
        tasks = self.store.file("task_abstract", "tasks.json")
        found = json.loads(tasks.read_bytes())[0]
        unrelated = [
            {"id": f"T-{index:012X}", "title": f"Fixture task {index}", "aliases": [],
             "status": "done", "summary": "This entry records an unrelated measurement. " * 8,
             "path": f".workspace-memory/task/T-{index:012X}/state.json"}
            for index in range(5000)
        ]
        write_json(tasks, [*unrelated, found])
        self.assertGreater(tasks.stat().st_size, 1024 * 1024)
        for query in (task_id, found["title"]):
            result = probe(self.root, query)
            self.assertEqual((result["status"], result["task_id"]), ("available", task_id))
            self.assertIn("RIDGE-FIRST", result["context"])

        index = self.store.file("memory_index", "index.json")
        index.unlink()
        index.symlink_to(self.docs / "proof.txt")
        result = probe(self.root, None)
        self.assertEqual(result["status"], "damaged")
        self.assertIn("regular file", result["detail"])

    def test_history_scan_accepts_workspace_alias_and_preserves_turn_scope(self):
        alias = self.root.parent / "project alias"
        alias.symlink_to(self.root, target_is_directory=True)
        nested = self.docs / "standalone"
        nested.mkdir()
        (nested / ".git").mkdir()
        (self.docs / "linked").symlink_to(self.root.parent, target_is_directory=True)
        codex = self.root.parent / "test-codex-home"
        sessions = codex / "sessions/2026/12/01"
        sessions.mkdir(parents=True)
        records = [{"type": "session_meta", "payload": {"id": "example", "cwd": str(alias)}}]
        for turn_id, cwd in (
            ("project", alias / "docs"),
            ("nested-repo", alias / "docs" / "standalone"),
            ("outside-link", alias / "docs" / "linked"),
        ):
            records.extend((
                {"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": str(cwd),
                                                     "runtime_workspace_roots": [str(alias)]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                      "content": [{"type": "input_text", "text": turn_id}]}},
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id}},
            ))
        records.append({"type": "compacted", "payload": {"message": "unused summary"}})
        (sessions / "rollout-example.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8",
        )
        found = survey(self.root, codex_home=codex)
        sources = [source for source in found["sources"] if source["kind"] == "codex"]
        self.assertEqual(found["history"]["matched_sessions"], 1)
        self.assertEqual([(s["completed_turns_sampled"], s["excerpt"]) for s in sources], [(1, "用户：project")])

    def test_historical_import_preserves_live_work_and_resolves_pending_items(self):
        live_id = self.create()
        live_before = self.store.task_file(live_id).read_bytes()
        source = {
            "id": "T3-01", "workspace": str(self.root.resolve()), "label": "Recorded work",
            "locator": "[Recorded work](t3-thread://v2/environment/one)",
        }
        confirmed = {
            "key": "bay-inventory", "title": "Bay inventory", "status": "done",
            "summary": "Final measurements published.", "verification": "Compared the published rows.",
            "sources": ["T3-01"], "evidence": ["docs/proof.txt"],
        }
        pending = {
            "key": "harbor-calibration", "title": "Harbor calibration", "status": "to_verify",
            "summary": "Find the completed calibration record.", "sources": ["T3-01"],
        }
        overlap = {**confirmed, "key": "ridge-inventory", "title": "RIDGELINE!"}
        report = self.root.parent / "report.json"
        write_json(report, {"workspace": source["workspace"], "t3_sources": [source],
                            "tasks": [confirmed, pending, overlap]})
        self.control("init", "--report", str(report))
        overview = self.store.file("OVERVIEW.md").read_text()
        status_file = self.store.file("history-todo", "status.json")
        pending_file = self.store.file("history-todo", "to-verify.json")
        statuses = json.loads(status_file.read_text())
        history_id = statuses["done"][0]["id"]
        self.assertEqual(statuses["waiting"][0]["id"], live_id)
        self.assertEqual(self.store.task_file(live_id).read_bytes(), live_before)
        log = next(self.store.file("task", history_id, "sessions").glob("*/*.json"))
        self.assertEqual(json.loads(log.read_text())["sources"][0]["locator"], source["locator"])
        self.assertEqual(json.loads(pending_file.read_text())[0]["key"], pending["key"])
        self.assertIsNone(self.store.find_task(pending["title"]))
        self.assertEqual(self.store.checkpoint(), 2)

        handoff = self.submit("claude", "live-follow-up", history_id)
        self.assertEqual(current_task(handoff)["status"], "done")
        self.finish("claude", "live-follow-up", {
            "task_id": history_id, "status": "waiting", "summary": "A follow-up was requested.", "next": "Review it",
        })
        updated = self.store.task_file(history_id).read_bytes()
        self.control("init", "--report", str(report))
        self.assertEqual(self.store.checkpoint(), 3)
        self.assertEqual(self.store.task_file(history_id).read_bytes(), updated)
        refreshed = self.store.file("OVERVIEW.md").read_text()
        self.assertEqual(split_overview(refreshed)[1], split_overview(overview)[1])
        self.assertIn("等待 2", refreshed)

        resolved = {**pending, "status": "done", "verification": "Located the signed calibration sheet."}
        write_json(report, {"workspace": source["workspace"], "t3_sources": [source], "tasks": [resolved]})
        self.control("init", "--report", str(report))
        self.assertEqual(json.loads(pending_file.read_text()), [])
        self.assertEqual(self.store.checkpoint(), 4)
        self.assertEqual(json.loads(status_file.read_text())["done"][0]["title"], pending["title"])

    def test_invalid_evidence_does_not_partially_import_a_report(self):
        source = {
            "id": "T3-01", "workspace": str(self.root.resolve()), "label": "History",
            "locator": "[History](t3-thread://v2/environment/example)",
        }
        valid = {
            "key": "candidate", "title": "Candidate", "status": "done",
            "summary": "Verified result.", "verification": "Compared charts.", "sources": ["T3-01"],
        }
        report = self.root.parent / "report.json"
        for invalid in (
            {**valid, "sources": ["T3-99"]},
            {**valid, "evidence": ["../outside"]},
            {**valid, "verification": ""},
        ):
            with self.subTest(invalid=invalid):
                write_json(report, {"workspace": source["workspace"], "t3_sources": [source], "tasks": [
                    valid, {**invalid, "key": "invalid", "title": "Another candidate"},
                ]})
                result = self.control("init", "--report", str(report), check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.store.checkpoint(), 0)
                self.assertFalse(self.store.file("OVERVIEW.md").exists())

    def test_migration_rebases_indexes_and_rollback_keeps_intervening_updates(self):
        self.assertEqual(self.store.agent.name, ".workspace-memory")
        self.control("migrate", "--rollback")
        self.store = Workspace(self.root)
        self.assertEqual(self.store.agent.name, "AGENT")
        task_id = self.create()
        self.submit("claude", "across-layout", task_id)
        instructions = self.root / "AGENTS.md"
        instructions.write_bytes(b"Project custom text.\n" + instructions.read_bytes())
        hook_config = (self.root / ".codex/hooks.json").read_bytes()
        original = self.store.task_file(task_id).read_bytes()
        original_instructions = instructions.read_bytes()
        journal = next(self.store.file("_journal").glob("*.json")).read_bytes()
        workspace_id = self.store.workspace_id

        preview = json.loads(self.control("migrate", "--dry-run").stdout)
        self.assertEqual(preview["state"], "preview")
        self.assertEqual(instructions.read_bytes(), original_instructions)
        self.assertTrue(self.store.agent.is_dir())
        self.assertFalse((self.root / ".workspace-memory").exists())
        (self.root / ".workspace-memory").symlink_to(self.docs)
        self.assertNotEqual(self.control("migrate", check=False).returncode, 0)
        (self.root / ".workspace-memory").unlink()

        self.control("migrate")
        self.store = Workspace(self.root)
        self.assertEqual(self.store.workspace_id, workspace_id)
        self.assertEqual((self.root / ".codex/hooks.json").read_bytes(), hook_config)
        self.assertIn(b"Project custom text.\n", instructions.read_bytes())
        self.assertIn(b".workspace-memory/README.md", instructions.read_bytes())
        self.assertEqual(self.store.task_file(task_id).read_bytes(), original)
        self.assertEqual(next(self.store.file("_journal").glob("*.json")).read_bytes(), journal)
        path = json.loads(self.store.file("task_abstract", "tasks.json").read_text())[0]["path"]
        self.assertEqual(Path(path).parts[0], ".workspace-memory")
        self.assertTrue((self.root / path).samefile(self.store.task_file(task_id)))
        self.finish("claude", "across-layout", {
            "task_id": task_id, "status": "done", "summary": "Verified across the migration.",
            "evidence": ["docs/proof.txt"],
        })
        self.control("migrate", "--rollback")
        self.store = Workspace(self.root)
        self.assertEqual(self.store.agent.name, "AGENT")
        self.assertEqual(instructions.read_bytes(), original_instructions)
        self.assertEqual(self.store.checkpoint(), 2)
        self.assertEqual(json.loads(self.store.task_file(task_id).read_text())["status"], "done")

    def test_hook_subprocess_and_archive_round_trip_in_both_layouts(self):
        for layout in (".workspace-memory", "AGENT"):
            with self.subTest(layout=layout):
                if layout == "AGENT":
                    self.control("migrate", "--rollback")
                state = self.root / layout
                result = subprocess.run(
                    [sys.executable, str(self.root / ".workspace-agent/workspace_agent.py"),
                     "--workspace", str(self.root), "hook", "codex"],
                    input=json.dumps({"cwd": str(self.root), "session_id": "test-cli", "hook_event_name": "SessionStart"}),
                    text=True, capture_output=True, check=True,
                    env={key: value for key, value in os.environ.items() if key != "PYTHONDONTWRITEBYTECODE"},
                )
                self.assertIn("hookSpecificOutput", json.loads(result.stdout))
                self.assertTrue((state / "_runtime/hooks.jsonl").is_file())
                self.assertFalse((self.root / ".workspace-agent/__pycache__").exists())
                self.control("uninstall", "--archive-data")
                archive = next((self.root / ".workspace-agent-archives").iterdir())
                self.assertTrue((archive / layout / "workspace.json").is_file())
                self.assertFalse(state.exists())
                self.control("restore", archive.name)
                self.assertEqual(Workspace(self.root).agent.name, layout)
                self.control("init", "--history-limit", "0")

    def test_optional_reranker_only_expands_selected_memory(self):
        self.submit("codex", "rank", "Create lookup procedure", "first")
        self.finish("codex", "rank", {
            "new_task": {"title": "Lookup procedure", "goal": "Confirm rank inputs"},
            "status": "waiting", "summary": "Stored three lookup notes",
            "memory": [{"title": f"Lookup {i}", "content": f"LOOKUP-PROOF-{i}"} for i in range(3)],
        }, "first")
        task = json.loads(self.store.file("task_abstract", "tasks.json").read_text())[0]["id"]
        cards = self.store.shortlist("lookup", task)
        self.assertEqual(len(cards), 3)
        worker = str(self.root / "ranker")
        memory_directory = self.store.file("memory")
        opened = []
        open_path = Path.open

        def track_open(path, *args, **kwargs):
            if path.parent == memory_directory and path.suffix == ".md":
                opened.append(path.stem)
            return open_path(path, *args, **kwargs)

        def ranker(argv, *, input, text, capture_output, timeout, check):
            self.assertEqual(opened, [])
            self.assertEqual(argv, [worker])
            request = json.loads(input)
            self.assertEqual(request["candidates"], cards)
            self.assertEqual(request["limit"], 2)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([cards[-1]["id"]]))

        with patch.dict(os.environ, {"WORKSPACE_AGENT_RERANKER": worker}), patch.object(Path, "open", track_open):
            with patch("workspace_agent.subprocess.run", side_effect=ranker):
                context = self.submit("claude", "rank-recall", task)
        self.assertEqual(opened, [cards[-1]["id"]])
        self.assertIn(cards[-1]["id"], context)
        self.assertNotIn(cards[0]["id"], context)
        event = json.loads(self.store.file("_runtime", "hooks.jsonl").read_text().splitlines()[-1])
        self.assertEqual(event["selection"], "ranker")


if __name__ == "__main__":
    unittest.main()
