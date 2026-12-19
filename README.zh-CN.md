[English](README.md) | [简体中文](README.zh-CN.md)

# serein-ai-status

一个极简、零依赖的生命周期 Hook 上报器，服务于
[SereinAIStatus](https://github.com/RainYangty/SereinAIStatus) macOS 菜单栏应用。
它把本地代理的事件 —— 思考/规划、工具调用、子代理委派、审批提示、空闲与错误 ——
通过本机回环 HTTP 转发给菜单栏应用：

```
POST http://127.0.0.1:47321/event
```

仅使用 Python 3 标准库。每次 Hook 调用最多只占用应用 `0.18 s`，绝不会阻塞或导致宿主代理失败，
并且始终向标准输出打印 `{}`，以满足 Hook 的 stdout 约定。如果 SereinAIStatus 没有运行，
事件会被静默丢弃。

## 目录结构

| 路径 | 用途 |
|---|---|
| `plugin.json` | Antigravity 插件清单 |
| `hooks.json` | Antigravity Hook 接线（`PreInvocation`、`PreToolUse`、`PostToolUse`、`Stop`） |
| `scripts/report_status.py` | 通用上报器：对 Hook 负载分类、POST 事件，并运行 Antigravity 的脱离式审批监听器 |
| `assets/logo.svg` | 插件图标 |

## 安装

先把上报器安装到一个固定路径（下面的 Hook 片段都会引用它）：

```sh
mkdir -p ~/.config/serein-ai-status
install -m 755 scripts/report_status.py ~/.config/serein-ai-status/report_status.py
```

SereinAIStatus 的设置视图同样提供与 `HookInstaller` 输出一致的可复制片段。

### Antigravity

把本仓库复制或克隆到 Antigravity 的插件目录中：

```sh
mkdir -p ~/.gemini/config/plugins
cp -R . ~/.gemini/config/plugins/serein-ai-status
```

Antigravity 会从该目录读取 `plugin.json` 和 `hooks.json`，并以
`python3 ./scripts/report_status.py` 运行脚本，将 Hook 负载通过 stdin 传入。
无需任何参数：上报器默认使用 `--agent antigravity`。

Antigravity 的原生 Hook 不包含单独的 `PermissionRequest` 事件。
为了仍能呈现审批提示，上报器会在 `PreToolUse` 期间派生一个轻量、脱离父进程、只读的监听器，
它每 `0.25 s` 轮询一次当前会话的 SQLite 数据库（`steps.status == 9`），
并在 `PostToolUse` / `Stop` 时立刻取消。它通过 HTTP 上报 `waiting_approval`，
因此 `SereinAIStatus` 应用始终保持 100% 的纯 Hook 接收方定位。

### Codex

Codex CLI `0.177+` 已将 `hooks` 作为 `stable` 功能启用，并移除了 `plugin_hooks`，
因此 SereinAIStatus 的 Hook 注册在 `~/.codex/hooks.json` 中，而不是打包为 Codex 插件。
请把下面的片段合并到该文件的顶层 `"hooks"` 键下（这正是 SereinAIStatus 生成的原始结构）：

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent codex --event SessionStart" }] }
    ],
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent codex --event UserPromptSubmit" }] }
    ],
    "PreToolUse": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent codex --event PreToolUse" }] }
    ],
    "PostToolUse": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent codex --event PostToolUse" }] }
    ],
    "Stop": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent codex --event Stop" }] }
    ]
  }
}
```

新添加的 Hook 需要**一次性信任批准**：先交互式运行一次 `codex` 并接受 Hook 信任提示，
让 Codex 把 `trusted_hash` 写入 `~/.codex/config.toml` 的 `[hooks.state]` 下。
此后，无论是交互式 `codex` 还是非交互式 `codex exec` 都会自动运行这些 Hook，无需额外参数。
若要在交互式信任之前以自动化方式运行 `codex exec`，请显式传入
`--dangerously-bypass-hook-trust`。

### Claude Code

在 `~/.claude/settings.json` 的 `"hooks"` 下添加同样的结构，并使用 `--agent claudeCode`。
除了上面列出的这些事件外，Claude Code 还应额外接入 `Notification` 与 `SessionEnd`：

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event SessionStart" }] }
    ],
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event UserPromptSubmit" }] }
    ],
    "PreToolUse": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event PreToolUse" }] }
    ],
    "PostToolUse": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event PostToolUse" }] }
    ],
    "Notification": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event Notification" }] }
    ],
    "Stop": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event Stop" }] }
    ],
    "SessionEnd": [
      { "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent claudeCode --event SessionEnd" }] }
    ]
  }
}
```

`Notification` 仅在 `permission_prompt` / `elicitation_dialog` 时会上报，
其他通知类型会被忽略。对交互式会话而言，`SessionStart` 默认保持静默 ——
除非设置了父级标记或传入了 `--active-on-start` —— 因此打开一个空闲的交互式会话
不会点亮控制台。

### DeepSeek Harness（`dsh`）

`dsh` 使用相同的 stdin Hook 负载。请在 `dsh` 的 Hook 配置中（默认位于
`~/.dsh/config.json`，在 `"hooks"` 下）为每个生命周期 Hook 添加该上报命令，
并使用 `--agent deepseekHarness`：

```json
{
  "hooks": {
    "PreInvocation": [
      { "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent deepseekHarness --event PreInvocation" }
    ],
    "PreToolUse": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent deepseekHarness --event PreToolUse" }] }
    ],
    "PostToolUse": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent deepseekHarness --event PostToolUse" }] }
    ],
    "Stop": [
      { "type": "command", "command": "SEREIN_HOOK_PORT=47321 python3 ~/.config/serein-ai-status/report_status.py --agent deepseekHarness --event Stop" }
    ]
  }
}
```

接收端同样接受该代理的别名 `deepseek` 与 `dsh`。

### 其他任意代理

把 Hook 负载通过 stdin 传入（或通过命令行参数传入元数据）即可调用上报器：

```sh
echo '{"state":"running","cwd":"'"$PWD"'"}' | python3 ~/.config/serein-ai-status/report_status.py --agent opencode --event PostToolUse --session-id "$session"
```

## 父级标记委派约定

当某个代理启动另一个代理时（例如 Antigravity 启动 `codex exec`，或一次 `claude -p` 评审），
请为子进程的**整个生命周期**（包括其 `Stop` 事件）打上标记，这样 SereinAIStatus
就能把它归并到父代理之下，而不会多出一个孤立的槽位：

| 变量 | 含义 |
|---|---|
| `SEREIN_PARENT_AGENT` | 发起委派的代理别名，例如 `antigravity`、`claudeCode`、`codex` |
| `SEREIN_PARENT_SESSION` | 可选的父会话 / 对话 ID；用于让父代理保持在同一个槽位 |

```sh
SEREIN_PARENT_AGENT=antigravity \
SEREIN_PARENT_SESSION="$conversation_id" \
  codex exec "Review the changes"
```

这样子代理事件就会带有 `isSubagent: true` 以及 `parentAgent`（若提供还包括
`parentSessionId`）。应用会隐藏子代理行，并让父代理保持 delegating 状态，
直到所有子代理都结束。相同的值也可以在 Hook 负载中以 `parentAgent` / `parentSessionId`
的形式提供。

## 事件参考

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--agent` | `antigravity` | 可选 `claudeCode`、`codex`、`antigravity`、`opencode`、`vscode`、`deepseekHarness`、`rex`、`magpie` |
| `--event` | 取自负载 | 覆盖 `hookEventName` / `hook_event_name` / `event` / `state` |
| `--session-id` | 取自负载 | 覆盖 `conversationId` / `session_id` / `sessionId` / `thread_id` |
| `--detail` | 取自负载 | 覆盖面向人阅读的详情文本 |
| `--active-on-start` | 关闭 | 让交互式会话的 `SessionStart` 也可见 |
| `SEREIN_HOOK_PORT` | `47321` | `127.0.0.1` 上的接收端口 |

分类规则：`PreInvocation` / `UserPromptSubmit` → `running`；`PreToolUse` →
`delegating`（子代理 / CLI 委派类工具）、`waiting_approval`（提问类工具）
或 `tool_calling`；`PostToolUse` → `running`；`Notification`
（`permission_prompt`、`elicitation_dialog`）→ `waiting_approval`；
`Stop` / `SessionEnd` → `idle`（若负载中报告了错误则为 `error`）。
显式给出的状态 `running`、`tool_calling`、`delegating`、`waiting_approval`、
`idle`、`error` 会被原样转发。对于 Antigravity，审批提示由上文所述的脱离式监听器
检测，而非某个 Hook 事件。

## 验证

```sh
curl -s http://127.0.0.1:47321/health
curl -s -X POST http://127.0.0.1:47321/event \
  -H 'Content-Type: application/json' \
  -d '{"agent":"codex","state":"waitingApproval","toolName":"Bash","detail":"Test"}'
```

## 开源协议与商标声明

本插件原创源码采用 **GNU Affero General Public License v3.0 or later（`AGPL-3.0-or-later`）** 开源，详见 [LICENSE](LICENSE)。所涉及的各第三方品牌名称、商标与图标（包括但不限于 Antigravity、Codex、Claude、DeepSeek、OpenCode、VS Code、Magpie、Rex 等）均已有明确版权归属，**明确不受 AGPL-3.0-or-later 协议涵盖**，其版权与商标权均归各自权利方独有，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
