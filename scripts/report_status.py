#!/usr/bin/env python3
"""Report local agent lifecycle events to SereinAIStatus."""

import argparse

import http.client
import json
import os
import sys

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


def classify(payload: dict, agent="antigravity", event=None, session_id=None,
             detail_override=None, active_on_start=False):
    parent = (os.getenv("SEREIN_PARENT_AGENT", "").strip()
              or str(payload.get("parentAgent") or "").strip())
    parent_session = (os.getenv("SEREIN_PARENT_SESSION", "").strip()
                      or str(payload.get("parentSessionId") or "").strip())
    event_name = (event or payload.get("hookEventName") or payload.get("hook_event_name")
                  or payload.get("event") or payload.get("state"))
    conv_id = (session_id or payload.get("conversationId") or payload.get("session_id")
               or payload.get("sessionId") or payload.get("thread_id"))
    cwd = payload.get("cwd") or payload.get("projectPath")
    if not cwd and agent == "claudeCode":
        cwd = os.getenv("CLAUDE_PROJECT_DIR")
    if not cwd:
        workspaces = payload.get("workspacePaths") or []
        if isinstance(workspaces, list) and workspaces:
            cwd = workspaces[0]

    state = "running"
    tool_name = None
    detail = None

    if event_name == "SessionStart":
        if not (parent or active_on_start):
            return None
    elif event_name in ("PreInvocation", "UserPromptSubmit"):
        state = "running"
        detail = "思考与规划中"

    elif event_name == "PreToolUse":
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or payload.get("tool_name") or payload.get("toolName") or "") or None
        args = tool_call.get("args") or payload.get("tool_input") or {}
        if not isinstance(args, dict):
            args = {}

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
            cmd = str(args.get("CommandLine") or args.get("commandLine") or args.get("command") or "")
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

    elif event_name == "PostToolUse":
        state = "running"
        detail = "分析工具结果"

    elif event_name == "Notification":
        notification = payload.get("notification_type") or payload.get("notificationType")
        if notification not in ("permission_prompt", "elicitation_dialog"):
            return None
        state = "waiting_approval"
    elif event_name in ("Stop", "SessionEnd"):
        reason = str(payload.get("terminationReason") or payload.get("reason") or "")
        if reason.lower() == "error" or payload.get("error"):
            state = "error"
            detail = str(payload.get("error") or "执行出错")[:120]
        else:
            state = "idle"
            detail = "已完成"

    elif event_name in ("running", "tool_calling", "delegating", "waiting_approval", "idle", "error"):
        state = event_name
    else:
        return None

    detail = detail_override or payload.get("detail") or detail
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
        out["sessionId"] = str(conv_id)
    return out


def send_event(event: dict) -> None:
    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(os.getenv("SEREIN_HOOK_PORT", "47321")), timeout=TIMEOUT_SEC)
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


def main() -> None:
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--agent", default="antigravity")
        parser.add_argument("--event")
        parser.add_argument("--session-id")
        parser.add_argument("--detail", dest="detail_override")
        parser.add_argument("--active-on-start", action="store_true")
        options = parser.parse_args()
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            event = classify(payload, **vars(options))
            if event:
                send_event(event)
    except Exception:
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
