#!/usr/bin/env python3
"""Report local agent lifecycle events to SereinBar."""

from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import time

TIMEOUT_SEC = 0.18

DELEGATION_TOOLS = {
    "Agent", "Task", "spawn_agent", "invoke_subagent",
    "swarm",
    "run_workflow",
    "coding_agent_run",
    "coding_agent_reply",
    "coding_agent_review",
    "codex_agent_run",
}

# Lifecycle event unions across Gemini CLI, Cursor, Windsurf, Copilot CLI,
# Cline, Qwen Code, Droid and Claude Code.
SESSION_START_EVENTS = ("SessionStart", "sessionStart")
START_EVENTS = (
    "PreInvocation", "UserPromptSubmit", "BeforeAgent", "beforeSubmitPrompt",
    "pre_user_prompt", "userPromptSubmitted", "TaskStart", "TaskResume",
)
PRE_TOOL_EVENTS = (
    "PreToolUse", "BeforeTool", "preToolUse", "pre_run_command", "pre_write_code",
    "beforeShellExecution", "beforeMCPExecution", "beforeReadFile",
)
POST_TOOL_EVENTS = (
    "PostToolUse", "PostToolUseFailure", "AfterTool", "postToolUse",
    "post_run_command", "post_write_code",
    "afterShellExecution", "afterMCPExecution", "afterFileEdit",
)
APPROVAL_EVENTS = ("PermissionRequest", "permission_prompt")
STOP_EVENTS = (
    "Stop", "SessionEnd", "AfterAgent", "stop", "agentStop", "post_cascade_response",
    "TaskComplete", "sessionEnd", "afterAgentResponse", "TaskCancel",
)


def as_str(value):
    """Return value only when it is a non-empty string (safe for JSON payloads)."""
    return value if isinstance(value, str) and value else None


def classify(payload: dict, agent="antigravity", event=None, session_id=None,
             detail_override=None, active_on_start=False):
    parent = (as_str(os.getenv("SEREIN_PARENT_AGENT", "").strip())
              or as_str(payload.get("parentAgent")) or "")
    parent_session = (as_str(os.getenv("SEREIN_PARENT_SESSION", "").strip())
                      or as_str(payload.get("parentSessionId")) or "")
    event_name = (event or payload.get("hookEventName") or payload.get("hook_event_name")
                  or payload.get("event") or payload.get("state"))
    conv_id = as_str(session_id)
    if not conv_id:
        for candidate in (
            payload.get("conversationId"),
            payload.get("conversation_id"),
            payload.get("session_id"),
            payload.get("sessionId"),
            payload.get("thread_id"),
            payload.get("trajectory_id"),
            payload.get("taskId"),
        ):
            conv_id = as_str(candidate)
            if conv_id:
                break
    cwd = as_str(payload.get("cwd")) or as_str(payload.get("projectPath"))
    if not cwd and agent == "claudeCode":
        cwd = as_str(os.getenv("CLAUDE_PROJECT_DIR"))
    if not cwd:
        for workspaces_key in ("workspacePaths", "workspace_roots"):
            workspaces = payload.get(workspaces_key)
            if isinstance(workspaces, list) and workspaces:
                cwd = as_str(workspaces[0])
                if cwd:
                    break

    state = "running"
    tool_name = None
    detail = None

    if event_name in SESSION_START_EVENTS:
        if not (parent or active_on_start):
            return None
    elif event_name in START_EVENTS:
        state = "running"
        detail = "思考与规划中"

    elif event_name in PRE_TOOL_EVENTS:
        tool_call = payload.get("toolCall")
        if not isinstance(tool_call, dict):
            tool_call = {}
        tool_name = (as_str(tool_call.get("name"))
                     or as_str(payload.get("tool_name"))
                     or as_str(payload.get("toolName")))
        args = tool_call.get("args") or payload.get("tool_input") or {}
        if not isinstance(args, dict):
            args = {}
        tool_info = payload.get("tool_info")
        if not args and isinstance(tool_info, dict):
            args = tool_info
        if not tool_name:
            if event_name in ("pre_run_command", "post_run_command"):
                tool_name = "run_command"
            elif event_name in ("pre_write_code", "post_write_code"):
                tool_name = "write_code"

        # 1. Calling subagents / external coding agents -> rainbow delegating arc
        if tool_name in DELEGATION_TOOLS:
            state = "delegating"
            detail = f"委派任务: {tool_name}"
        elif tool_name == "call_mcp_tool":
            mcp_tool = str(args.get("ToolName") or args.get("toolName") or "")
            if any(k in mcp_tool.lower() for k in ("coding_agent", "codex_agent", "subagent")):
                state = "delegating"
                detail = f"委派子代理: {mcp_tool}"
            else:
                state = "tool_calling"
                detail = f"调用工具: {mcp_tool or tool_name}"
        elif tool_name in ("run_command", "Bash", "shell"):
            cmd = str(args.get("CommandLine") or args.get("commandLine")
                      or args.get("command") or args.get("command_line") or "")
            lower_cmd = cmd.lower()
            if any(k in lower_cmd for k in ("codex exec", "claude -p", "rex run")):
                state = "delegating"
                detail = "通过 Rex/CLI 委派 Agent"
            else:
                state = "tool_calling"
                detail = "执行终端命令"
        elif tool_name in ("ask_question", "AskUserQuestion", "request_user_input"):
            state = "waiting_approval"
            detail = "等待你的确认与选择"
        else:
            state = "tool_calling"
            detail = f"调用工具: {tool_name}" if tool_name else "调用工具中"

    elif event_name in POST_TOOL_EVENTS:
        state = "running"
        detail = "分析工具结果"

    elif event_name == "SubagentStart":
        state = "delegating"
        detail = "委派子代理"
    elif event_name in ("SubagentStop", "subagentStop"):
        state = "running"
        detail = "子代理已返回"
    elif event_name == "errorOccurred":
        state = "error"
        detail = (as_str(payload.get("error")) or as_str(payload.get("message"))
                  or "执行出错")[:120]

    elif event_name in APPROVAL_EVENTS:
        state = "waiting_approval"
        detail = "等待你的批准"
    elif event_name == "Notification":
        notification = payload.get("notification_type") or payload.get("notificationType")
        if notification not in ("permission_prompt", "elicitation_dialog"):
            return None
        state = "waiting_approval"
    elif event_name in STOP_EVENTS:
        reason = str(payload.get("terminationReason") or payload.get("reason") or "")
        status = str(payload.get("status") or "").lower()
        if reason.lower() == "error" or payload.get("error") or status == "error":
            state = "error"
            detail = (as_str(payload.get("error")) or as_str(payload.get("message"))
                      or "执行出错")[:120]
        else:
            state = "idle"
            detail = "已完成"

    elif event_name in ("running", "tool_calling", "delegating", "waiting_approval", "idle", "error"):
        state = event_name
    else:
        return None

    detail = as_str(detail_override) or as_str(payload.get("detail")) or detail
    out = {"agent": agent, "state": state, "isSubagent": bool(parent or payload.get("isSubagent"))}
    if parent:
        out["parentAgent"] = parent
        if parent_session:
            out["parentSessionId"] = parent_session
    if cwd:
        out["projectPath"] = cwd
    if tool_name:
        out["toolName"] = tool_name
    if detail:
        out["detail"] = detail
    if conv_id:
        out["sessionId"] = conv_id
    return out


_active_port = None


def current_port() -> int:
    return _active_port or int(os.getenv("SEREIN_HOOK_PORT", "47321"))


def send_event(event: dict, port=None) -> None:
    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port or current_port(), timeout=TIMEOUT_SEC)
        conn.request(
            "POST",
            "/event",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            },
        )
        conn.getresponse().read()
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def pid_path(conv_id):
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", conv_id)
    return Path(tempfile.gettempdir()) / f"serein-agy-watch-{safe_id}.pid"


def read_pid_file(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def process_command(pid):
    for ps in ("ps", "/bin/ps"):
        try:
            result = subprocess.run(
                [ps, "-o", "command=", "-p", str(pid)],
                capture_output=True, text=True, timeout=1, check=False,
            )
        except FileNotFoundError:
            continue
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout or ""
    return ""


def stop_watcher(conv_id):
    path = pid_path(conv_id)
    try:
        raw_pid = read_pid_file(path)
        if raw_pid:
            pid = int(raw_pid)
            if (pid > 1 and pid != os.getpid()
                    and "report_status.py" in process_command(pid)):
                os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError, OverflowError):
        pass
    try:
        path.unlink()
    except OSError:
        pass


def start_watcher(conv_id, tool_name=None, cwd=None, db_path=None,
                  interval=0.25, max_seconds=600.0):
    stop_watcher(conv_id)
    command = [sys.executable, os.path.abspath(__file__), "--watch-approval", conv_id,
               "--detached", "--interval", str(interval), "--max-seconds", str(max_seconds),
               "--port", str(current_port())]
    for flag, value in (("--tool-name", tool_name), ("--cwd", cwd), ("--db-path", db_path)):
        if value:
            command.append(f"{flag}={value}")
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    try:
        with pid_path(conv_id).open("x") as record:
            record.write(str(child.pid))
    except OSError:
        child.terminate()


def watch_approval(conv_id, tool_name=None, cwd=None, db_path=None,
                   interval=0.25, max_seconds=600.0, detached=False):
    import sqlite3
    from contextlib import closing

    stopped = False

    def stop(signum, frame):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    path = pid_path(conv_id)
    pid = str(os.getpid())
    if detached:
        if read_pid_file(path) != pid:
            return
    else:
        stop_watcher(conv_id)
        with path.open("x") as record:
            record.write(pid)
    try:
        database = (Path(db_path).expanduser() if db_path else
                    Path.home() / ".gemini/antigravity/conversations" / f"{conv_id}.db")
        uri = database.absolute().as_uri() + "?mode=ro"
        event = classify({"cwd": cwd}, event="waiting_approval", session_id=conv_id,
                         detail_override="等待你的批准")
        if tool_name:
            event["toolName"] = tool_name
        sent_waiting = False
        start = time.monotonic()
        while not stopped and time.monotonic() - start < max_seconds:
            try:
                with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
                    rows = db.execute("SELECT status FROM steps ORDER BY idx DESC LIMIT 8")
                    statuses = {row[0] for row in rows}
            except sqlite3.Error:
                statuses = None
            if stopped or read_pid_file(path) != pid:
                break
            elapsed = time.monotonic() - start
            if statuses is not None:
                if 9 in statuses:
                    if not sent_waiting:
                        send_event(event)
                        sent_waiting = True
                elif sent_waiting:
                    if statuses & {1, 2}:
                        send_event(dict(event, state="running", detail="继续执行中"))
                    break
                elif elapsed >= 1.5 and statuses and statuses.isdisjoint({1, 2}):
                    break
            time.sleep(max(0, min(interval, max_seconds - elapsed)))
    finally:
        try:
            if read_pid_file(path) == pid:
                path.unlink()
        except OSError:
            pass


def emit_stdout(agent: str, event: str | None) -> None:
    if agent == "cursor":
        payload = {"continue": True}
    elif agent == "cline":
        payload = {"cancel": False}
    else:
        payload = {}
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def read_stdin_payload() -> str:
    """Read JSON from stdin without blocking when the host keeps stdin open."""
    try:
        if sys.stdin.isatty():
            return ""
    except (OSError, ValueError):
        return ""
    chunks = []
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0.1)
        except (OSError, ValueError, TypeError, AttributeError):
            try:
                return sys.stdin.read()
            except (OSError, ValueError):
                return ""
        if not ready:
            break
        try:
            fd = sys.stdin.fileno()
        except (OSError, ValueError, AttributeError):
            try:
                return sys.stdin.read()
            except (OSError, ValueError):
                return ""
        try:
            chunk = os.read(fd, 65536)
        except (BlockingIOError, InterruptedError):
            continue
        except (OSError, ValueError):
            break
        if not chunk:
            break
        chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        if raw.strip():
            try:
                json.loads(raw)
                return raw
            except ValueError:
                pass
    return b"".join(chunks).decode("utf-8", errors="replace") if chunks else ""


def main() -> None:
    agent = "antigravity"
    event_name = None
    global _active_port
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--agent", default="antigravity")
        parser.add_argument("--event")
        parser.add_argument("--port", type=int, default=None)
        parser.add_argument("--session-id")
        parser.add_argument("--detail", dest="detail_override")
        parser.add_argument("--active-on-start", action="store_true")
        parser.add_argument("--watch-approval")
        parser.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
        parser.add_argument("--tool-name")
        parser.add_argument("--cwd")
        parser.add_argument("--db-path")
        parser.add_argument("--interval", type=float, default=0.25)
        parser.add_argument("--max-seconds", type=float, default=600.0)
        options, _ = parser.parse_known_args()
        agent = options.agent
        _active_port = options.port or int(os.getenv("SEREIN_HOOK_PORT", "47321"))
        if options.watch_approval:
            watch_approval(options.watch_approval, options.tool_name, options.cwd,
                           options.db_path, options.interval, options.max_seconds, options.detached)
            return
        raw = read_stdin_payload()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            name = (options.event or payload.get("hookEventName") or payload.get("hook_event_name")
                    or payload.get("event") or payload.get("state"))
            if isinstance(name, str):
                event_name = name
            event = classify(payload, options.agent, name, options.session_id,
                             options.detail_override, options.active_on_start)
            if event:
                conv_id = event.get("sessionId") if options.agent == "antigravity" else None
                watch = name == "PreToolUse" and event["state"] != "waiting_approval"
                if conv_id and not watch and name in ("PreToolUse", "PostToolUse", "Stop", "SessionEnd"):
                    stop_watcher(conv_id)
                send_event(event)
                if conv_id and watch:
                    start_watcher(conv_id, event.get("toolName"), event.get("projectPath"),
                                  options.db_path, options.interval, options.max_seconds)
    except Exception:
        pass
    finally:
        try:
            emit_stdout(agent, event_name)
        except (BrokenPipeError, OSError):
            pass


if __name__ == "__main__":
    main()
