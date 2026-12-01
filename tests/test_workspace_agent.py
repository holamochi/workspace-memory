import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "workspace-agent" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from workspace_agent import Workspace, MAX_CONTEXT_BYTES, digest, write_json

INSTALLER = SCRIPTS / "install_workspace.py"


def installed(root):
    subprocess.run([sys.executable, str(INSTALLER), "init", str(root)], check=True, capture_output=True)
    return Workspace(root)


def block(delta, tag="agent-state"):
    return f"```{tag}\n" + json.dumps(delta, ensure_ascii=False) + "\n```"


def current_task(context):
    prefix = "Current task "
    line = next((line for line in context.splitlines() if line.startswith(prefix)), None)
    return json.loads(line[len(prefix):]) if line else None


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

    def submit(self, client, session, query, turn=None):
        return self.hook(client, "UserPromptSubmit", session, turn, prompt=query)["hookSpecificOutput"]["additionalContext"]

    def finish(self, client, session, delta, turn=None):
        return self.hook(client, "Stop", session, turn, last_assistant_message=block(delta))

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
            (self.root / "AGENT").rename(self.root / "archived-agent")
        finally:
            os.close(fd)
        with self.assertRaises(FileNotFoundError), self.store.lock():
            self.fail("Stale runtime entered a workspace after archive")
        self.assertFalse((self.root / "AGENT").exists())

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
