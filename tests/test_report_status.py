import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/report_status.py"


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.events.put(json.loads(body))
        self.send_response_only(204)
        self.end_headers()


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        self.pid = home / "serein-agy-watch-test.pid"
        database = home / ".gemini/antigravity/conversations/test.db"
        database.parent.mkdir(parents=True)
        self.db = sqlite3.connect(database)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE steps (idx INTEGER, status INTEGER)")
        self.db.execute("INSERT INTO steps VALUES (1, 1)")
        self.db.commit()
        server = HTTPServer(("127.0.0.1", 0), Receiver)
        self.events = server.events = queue.Queue()
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env = dict(os.environ, HOME=str(home), TMPDIR=str(home),
                        SEREIN_HOOK_PORT=str(server.server_port),
                        SEREIN_PARENT_AGENT="codex", SEREIN_PARENT_SESSION="parent")

    def hook(self, name, tool="run_command"):
        payload = {"conversationId": "test", "hookEventName": name,
                   "toolCall": {"name": tool}, "cwd": "sample-project"}
        start = time.monotonic()
        result = subprocess.run([sys.executable, SCRIPT, "--max-seconds", "5"],
                                input=json.dumps(payload), env=self.env, text=True,
                                capture_output=True, timeout=2, check=True)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(result.stdout, "{}\n")
        return self.events.get(timeout=1)["state"]

    def assert_exited(self, pid):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                self.assertFalse(self.pid.exists())
                return
            time.sleep(0.02)
        self.fail("Watcher still running")

    def test_approval_and_resume(self):
        self.assertEqual(self.hook("PreToolUse"), "tool_calling")
        pid = int(self.pid.read_text())
        for status, state, detail in [(9, "waiting_approval", "等待你的批准"),
                                      (2, "running", "继续执行中")]:
            with self.db:
                self.db.execute("UPDATE steps SET status=?", (status,))
            event = self.events.get(timeout=1)
            self.assertEqual(event, dict(agent="antigravity", sessionId="test",
                                         toolName="run_command", projectPath="sample-project",
                                         state=state, detail=detail, parentAgent="codex",
                                         parentSessionId="parent", isSubagent=True))
        self.assert_exited(pid)

    def test_cancellation(self):
        for name, expected in [("PostToolUse", "running"), ("Stop", "idle"),
                               ("SessionEnd", "idle"), ("PreToolUse", "waiting_approval")]:
            with self.subTest(name=name):
                self.assertEqual(self.hook("PreToolUse", "Agent"), "delegating")
                pid = int(self.pid.read_text())
                self.assertEqual(self.hook(name, "ask_question"), expected)
                self.assert_exited(pid)


def _load_report_status():
    spec = importlib.util.spec_from_file_location("serein_report_status", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EventMappingTests(unittest.TestCase):
    """Multi-agent lifecycle event unions (Gemini CLI, Cursor, Windsurf, ...)."""

    @classmethod
    def setUpClass(cls):
        cls.report = _load_report_status()

    def classify(self, event, agent="claudeCode", payload=None, **kwargs):
        return self.report.classify(payload or {}, agent=agent, event=event, **kwargs)

    def state(self, event, agent="claudeCode", payload=None):
        result = self.classify(event, agent=agent, payload=payload)
        self.assertIsNotNone(result, event)
        return result["state"]

    def test_start_events(self):
        for event in [
            "PreInvocation", "UserPromptSubmit", "BeforeAgent", "beforeSubmitPrompt",
            "pre_user_prompt", "userPromptSubmitted", "TaskStart"
        ]:
            self.assertEqual(self.state(event), "running", event)

    def test_tool_events(self):
        for event in [
            "PreToolUse", "BeforeTool", "preToolUse", "pre_run_command", "pre_write_code"
        ]:
            self.assertIn(self.state(event), ("tool_calling", "delegating"), event)
        for event in [
            "PostToolUse", "PostToolUseFailure", "AfterTool", "postToolUse",
            "post_run_command", "post_write_code"
        ]:
            self.assertEqual(self.state(event), "running", event)

    def test_approval_subagent_and_stop_events(self):
        for event in ["PermissionRequest", "permission_prompt"]:
            self.assertEqual(self.state(event), "waiting_approval", event)
        self.assertEqual(self.state("SubagentStart"), "delegating")
        self.assertEqual(self.state("SubagentStop"), "running")
        for event in [
            "Stop", "SessionEnd", "AfterAgent", "stop", "post_cascade_response",
            "TaskComplete", "sessionEnd"
        ]:
            self.assertEqual(self.state(event), "idle", event)

    def test_windsurf_tool_payloads(self):
        result = self.classify(
            "pre_run_command",
            agent="windsurf",
            payload={"tool_info": {"command_line": "npm test"}},
        )
        self.assertEqual(result["state"], "tool_calling")
        self.assertEqual(result["toolName"], "run_command")

        write = self.classify(
            "pre_write_code",
            agent="windsurf",
            payload={"tool_info": {"path": "main.py"}},
        )
        self.assertEqual(write["state"], "tool_calling")
        self.assertEqual(write["toolName"], "write_code")

    def test_session_start_requires_parent_or_active(self):
        with mock.patch.dict(os.environ, {"SEREIN_PARENT_AGENT": "", "SEREIN_PARENT_SESSION": ""}):
            self.assertIsNone(self.classify("SessionStart", agent="cursor"))
            self.assertIsNone(self.classify("sessionStart", agent="claudeCode"))
            active = self.classify("sessionStart", agent="copilot", active_on_start=True)
            self.assertEqual(active["state"], "running")

    def test_cursor_windsurf_and_cline_events_and_ids(self):
        for event in ["beforeShellExecution", "beforeMCPExecution", "beforeReadFile"]:
            result = self.classify(
                event,
                agent="cursor",
                payload={
                    "session_id": "cursor-session",
                    "workspace_roots": ["/tmp/cursor-project"],
                    "tool_name": "Shell",
                },
            )
            self.assertEqual(result["state"], "tool_calling", event)
            self.assertEqual(result["sessionId"], "cursor-session", event)
            self.assertEqual(result["projectPath"], "/tmp/cursor-project", event)
            self.assertEqual(result["toolName"], "Shell", event)

        for event in ["afterShellExecution", "afterMCPExecution", "afterFileEdit"]:
            self.assertEqual(self.state(event, agent="cursor"), "running", event)
        self.assertEqual(self.state("afterAgentResponse", agent="cursor"), "idle")
        self.assertEqual(self.state("sessionEnd", agent="cursor"), "idle")

        errored = self.classify("stop", agent="cursor", payload={"status": "error"})
        self.assertEqual(errored["state"], "error")
        self.assertEqual(self.state("stop", agent="cursor", payload={"status": "success"}), "idle")

        self.assertEqual(self.state("TaskResume", agent="cline"), "running")
        self.assertEqual(self.state("TaskCancel", agent="cline"), "idle")
        cline = self.classify("TaskStart", agent="cline", payload={"taskId": "task-42"})
        self.assertEqual(cline["state"], "running")
        self.assertEqual(cline["sessionId"], "task-42")

        windsurf = self.classify(
            "post_cascade_response",
            agent="windsurf",
            payload={"thread_id": "ws-thread", "workspacePaths": ["/tmp/ws"]},
        )
        self.assertEqual(windsurf["state"], "idle")
        self.assertEqual(windsurf["sessionId"], "ws-thread")
        self.assertEqual(windsurf["projectPath"], "/tmp/ws")

    def test_session_and_workspace_aliases(self):
        for key in [
            "conversationId", "conversation_id", "session_id", "sessionId",
            "thread_id", "trajectory_id", "taskId",
        ]:
            result = self.classify("UserPromptSubmit", agent="cursor", payload={key: f"id-{key}"})
            self.assertEqual(result["sessionId"], f"id-{key}", key)

        for payload, expected in [
            ({"cwd": "/tmp/a"}, "/tmp/a"),
            ({"projectPath": "/tmp/b"}, "/tmp/b"),
            ({"workspacePaths": ["/tmp/c", "/tmp/second"]}, "/tmp/c"),
            ({"workspace_roots": ["/tmp/d"]}, "/tmp/d"),
        ]:
            result = self.classify("UserPromptSubmit", agent="cursor", payload=payload)
            self.assertEqual(result["projectPath"], expected, payload)

    def test_non_string_payload_values_are_coerced(self):
        result = self.classify(
            "PreToolUse",
            agent="cursor",
            payload={
                "conversationId": 12345,
                "sessionId": {"nested": True},
                "thread_id": ["x"],
                "cwd": 99,
                "projectPath": {"path": "/tmp"},
                "workspacePaths": [42, "ignored"],
                "workspace_roots": [{"not": "str"}],
                "toolCall": {"name": 7},
                "toolName": 88,
                "tool_name": False,
                "detail": ["not", "text"],
            },
        )
        self.assertEqual(result["state"], "tool_calling")
        for key in ("sessionId", "projectPath", "toolName"):
            self.assertNotIn(key, result, key)
        self.assertEqual(result["detail"], "调用工具中")

        fallback = self.classify(
            "UserPromptSubmit",
            agent="claudeCode",
            payload={"detail": {"not": "text"}, "parentAgent": 123, "parentSessionId": ["x"]},
        )
        self.assertEqual(fallback["detail"], "思考与规划中")
        self.assertFalse(fallback["isSubagent"])

        stop_error = self.classify("stop", agent="cursor", payload={"error": {"message": "boom"}})
        self.assertEqual(stop_error["state"], "error")
        self.assertIsInstance(stop_error["detail"], str)

        for value in result.values():
            self.assertIn(type(value), (str, bool))


class StdoutAndPortTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _load_report_status()

    def test_emit_stdout(self):
        for agent, expected in [
            ("cursor", {"continue": True}),
            ("cline", {"cancel": False}),
            ("claudeCode", {}),
            ("antigravity", {}),
        ]:
            with self.subTest(agent=agent):
                buffer = io.StringIO()
                with mock.patch("sys.stdout", buffer):
                    self.report.emit_stdout(agent, "Stop")
                self.assertEqual(json.loads(buffer.getvalue()), expected)

    def test_subprocess_stdout_for_agents_and_unknown_flags(self):
        for agent, expected in [
            ("cursor", {"continue": True}),
            ("cline", {"cancel": False}),
            ("claudeCode", {}),
        ]:
            with self.subTest(agent=agent):
                result = subprocess.run(
                    [sys.executable, SCRIPT, "--agent", agent, "--event", "unknownEvent",
                     "--unknown-flag", "value"],
                    input="{}", env=dict(os.environ, SEREIN_HOOK_PORT="1"),
                    text=True, capture_output=True, timeout=2, check=True,
                )
                self.assertEqual(json.loads(result.stdout), expected)

    def test_port_argument_overrides_environment(self):
        server = HTTPServer(("127.0.0.1", 0), Receiver)
        events = server.events = queue.Queue()
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        env = dict(os.environ, SEREIN_HOOK_PORT="1", SEREIN_PARENT_AGENT="")
        payload = {"sessionId": "port-test", "hookEventName": "PreToolUse"}
        result = subprocess.run(
            [sys.executable, SCRIPT, "--port", str(server.server_port), "--agent", "claudeCode"],
            input=json.dumps(payload), env=env, text=True,
            capture_output=True, timeout=2, check=True,
        )
        self.assertEqual(json.loads(result.stdout), {})
        event = events.get(timeout=1)
        self.assertEqual(event["sessionId"], "port-test")
        self.assertEqual(event["state"], "tool_calling")

    def test_stdin_left_open_does_not_hang(self):
        process = subprocess.Popen(
            [sys.executable, SCRIPT, "--agent", "cursor", "--event", "unknownEvent"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=dict(os.environ, SEREIN_HOOK_PORT="1"),
        )
        try:
            process.stdin.write("{}")
            process.stdin.flush()
            process.wait(timeout=2)
            stdout = process.stdout.read()
            self.assertEqual(json.loads(stdout), {"continue": True})
        finally:
            if process.stdin:
                process.stdin.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)


class WatcherHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _load_report_status()

    def test_stop_watcher_ignores_unrelated_process(self):
        sleep = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        self.addCleanup(sleep.kill)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name)
        with mock.patch.object(self.report.tempfile, "gettempdir", return_value=str(tmp)):
            path = self.report.pid_path("unrelated")
            path.write_text(str(sleep.pid))
            self.report.stop_watcher("unrelated")
            self.assertIsNone(sleep.poll(), "Unrelated process must not be terminated")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
