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


if __name__ == "__main__":
    unittest.main()
