# Linkora

[简体中文](README.zh-CN.md) · [MCP 工具与故障排查](docs/guide.zh-CN.md) · [MIT License](LICENSE)

Linkora is a local MCP server for handing work between coding agents on the same Mac. Ask Codex to get a second opinion from an existing Claude Desktop Code session, or ask Claude to start a Codex task in a separate Git worktree. The reply can wake the conversation that asked.

> “Ask Claude to review my changes on the current branch. Tell me when the review is ready.”

Linkora uses the accounts and quotas of the connected apps. It runs over stdio, needs no additional API key, and opens no listening port. Normal sends to active sessions and result reads run in the background. Some desktop actions can briefly move the pointer or take focus.

## Supported clients

| MCP target | Client | Verification |
| --- | --- | --- |
| `codex` | Codex in ChatGPT Desktop | Tested on macOS with the Codex CLI and App Server |
| `claude_manager` | Claude Desktop Code inside Claude Manager | Tested in both directions with Codex, including startup and completion notifications |
| `claude_desktop` | Native Claude Desktop Code on macOS | Experimental. Local fixtures only, no live client test yet |

Only local Code sessions are supported on the Claude side. Linux support is limited to the Manager guest. Windows and Linux desktop hosts are outside this release.

## Get started

1. Clone or unpack the project into a writable folder you plan to keep. Use Python 3.11+ on macOS 14+. No pip packages are required. Install Xcode Command Line Tools for desktop controls.
2. Sign in to your clients. If using Manager, open it and share the Linkora directory and any required workspaces with the selected sandbox.
3. Run these commands in the project root.

```sh
./linkora doctor
./linkora setup
```

4. **Review and apply the printed commands or MCP configuration.** `setup` only prints instructions. Check for an existing registration first. Reconnect MCP in both apps.
5. Try “List the available sessions in the other app without waking it.” This reads session metadata without sending a task.

If both Claude variants are installed, run `./linkora setup claude_manager` or `./linkora setup claude_desktop`. For multiple Manager accounts, set `LINKORA_MANAGER_ACCOUNT` to a unique account name or ID before setup. The generated commands pin the selected ID. Moving the project or Python requires updating the registered paths.

## Optional discussion language

By default Linkora adds no language instructions. To use English between agents in both directions, create or edit `~/.config/linkora/config.toml` on the Mac running Linkora. Add this top-level setting.

```toml
discussion_language = "en"
```

Supported codes are `en`, `zh-CN`, `zh-TW`, `ja`, `ko`, `fr`, `de`, `es`, `pt`, `it` and `ru`. Remove the setting to turn it off. Missing, invalid or unsupported values leave the default in place.

With `en`, both sending tools ask the caller to write tasks and follow-ups in English even when the user writes in another language. Keep code, paths, quotations and exact choices intact. Linkora appends “Reply in English.” for the recipient. The sender handles translation. Linkora makes no translation calls and leaves results and completion notices unchanged. The hint counts toward the 8,192-byte message limit. Queued tasks and follow-ups by request ID keep the original preference.

Changes apply on the next tool listing or call. Refresh the tool list or reconnect MCP if the client caches descriptions. A service started before 0.13.0 needs one normal reconnect of all clients to detect later config edits.

## Updating

From 0.9.0 onward, run `git pull --ff-only` in the registered checkout. The next tool listing or call checks the local revision. New calls use the validated update while active calls, queued messages and callbacks finish on their original code. Linkora never fetches updates itself.

**Automatic reconnection in 0.11.0.** Each new connection keeps a small local relay between the client and the shared service. If the service exits, the relay reconnects on demand without restarting either app. The worker exits after 60 idle seconds and the service exits a few seconds after the last client disconnects. No heartbeat or configuration change is needed.

A lost response can leave delivery uncertain. Linkora retries interrupted result reads without `notify=true`. It never automatically repeats a send, amendment, session creation or notification registration. Check the original `request_id` with plain `get_result`. Existing queue jobs and callback workers run independently.

Older connections pick up the relay on their next normal MCP reconnect. If the relay itself exits or the client closes its pipes, reconnect Linkora in that client. The shared mode uses the system `/usr/bin/perl` on macOS. If unavailable at startup, Linkora runs in single-connection mode.

## Six tools

| Tool | What it does |
| --- | --- |
| `list_agents` | Show configured destinations. Pass `probe=true` to check status, Accessibility and, for Manager, Screen Recording. |
| `list_models` | List models and available effort levels. Claude may briefly open a menu. |
| `list_sessions` | Find a session by title or UUID. Claude targets support explicit `wake=true`. |
| `create_session` | Start a session and send the first task. Optionally choose a model, effort, workspace, worktree and base branch. Codex requires an absolute `cwd`. |
| `send_message` | Send a task by `sid`, amend it with `follow_up_to`, or answer a choice by `question_id`. |
| `get_result` | Read, wait, page or enable one completion notice using the original `request_id`. |

**Need the reply this turn?** Use `wait=120` for up to 120 seconds. Notifications are off by default.

While `status=running`, a receipt can include `activity` and `last_active_seconds` for the matched turn. A finished tool is one step. Wait for `status=done` for the answer. Missing activity alone does not indicate a stall.

**Long task or still queued?** Set `notify=true` when sending or later with `get_result`. In either direction, use the original caller, target and request ID. For example, after sending a review to Claude Manager, call

```json
{"name":"get_result","arguments":{"target":"claude_manager","request_id":"review_001","notify":true}}
```

This checks for a ready result first. If `notification=watching`, finish other work and end your turn. The notice arrives when the caller is idle and may start another model turn. Repeated requests share one notice. Reading the final result before dispatch suppresses it. If the original caller cannot be verified, including on older tasks without sender metadata, use plain `get_result`. Never resend the task to enable a notice.

**Answering a technical question.** In either direction, a reply can include `question_id`, `question`, `options` and `blocking`. Call `send_message` on the same target with `question_id` and the exact option label as `answer`. Leave approvals, secrets and sensitive decisions to the user.

- With `blocking=false`, the choice belongs to a completed turn. A background message continues that session under a new request ID. It does not click or dismiss the old card. Use the returned ID to read the next reply. A new task or a manual reply can invalidate the choice.
- With `blocking=true`, Linkora can answer a verified, single-choice Codex input request on its original App Server connection. This keeps the original request ID and completion notice. With notifications enabled, an unanswered blocking question can send one additional idle notice.
- For clients without native questions, the other agent can return only `{"type":"question","question":"Which format?","options":["CSV","JSON"]}`. Linkora adds no prompt to ordinary tasks. If the question is stale or delivery is uncertain, read the existing receipt instead of sending another answer.

**Claude Manager history.** Keep the existing model and effort to use the background inbox. For an inactive session, Linkora verifies the sandbox, assigned proxy and guest TLS connectivity before opening a UUID-only link. This step requires no Screen Recording. Claude may briefly come forward and select that conversation. Delivery waits for the original inbox. If verification fails, Linkora stops.

**Busy sessions.** Independent tasks wait in order and keep their own receipts. To amend a running task, send to the same session with a fresh `request_id` and `follow_up_to` set to the original ID. Read the original result and reuse its callback. Claude may process a late update in the next turn.

**Codex follow-ups.** For a live turn without a request ID, use the exact `follow_up_to` from `list_sessions(query=<full UUID>)`. Linkora uses the original connection or an existing local shared App Server (optional `websockets>=15`) first. If neither is available, it can explicitly queue one copy and use macOS Accessibility to press **Steer** only on a uniquely matched row in an existing window. This path does not switch conversations, type, move the pointer or change the Queue/Steer preference. If the row cannot be verified, the message stays queued. Check `delivery` before interpreting a receipt. `native_queue` means waiting, and `next_turn` means Codex started it separately. Neither creates an extra callback. Never resend an uncertain delivery. To require steering on an existing idle Codex thread, set `steerable=true` on the initial send. This requires an available writer and cannot handle interactive approvals.

**If delivery is uncertain, keep the original request ID.** Read the result instead of submitting the task again. A `done` result means a final reply arrived. Check the reply and any claimed changes separately.

A `queued` receipt means the task is already waiting. Sending it again may duplicate the task. If steering is unsupported and `delivery=not_sent`, call `send_message` with the same target, session and message, a new request ID and no `follow_up_to` or `steerable`. Reconnect the MCP client after updating if those fields are missing.

## Before enabling desktop access

- Register only trusted clients. A task can run tools with the destination session's permissions. Review requests for credentials, approvals, or changes to your system yourself.
- For Claude Manager, `create_session` automatically trusts the selected directory or new worktree when the guest and the workspace dialog match its full path. Choose only directories where Claude may read, write and run files. Other approvals stay manual.
- Some operations need macOS Accessibility. Manager's image-based controls can also require Screen Recording and briefly use the clipboard. Clipboard history tools may retain copied text.
- Keep `.state/` private. It contains local request metadata, paths and session identifiers. Client transcripts may retain full messages. Avoid secrets in prompts, logs and issue reports.
- This is an independent integration. Some features depend on client-specific session formats and UI behavior. Recheck compatibility after upgrades and follow the terms of each service.

## Development

Run `python3 -B scripts/check.py` on a Mac with Swift and Git. It runs offline Python tests, type-checks the desktop helper, and tests synthetic controls and text recognition. No signed-in clients or model calls are required.

The [MCP contract](mcp/tools.py), [adapter registry](adapters/registry.py) and [platform backends](platforms/) are separate. See the [architecture and verification notes](docs/guide.zh-CN.md#架构与边界) for details.
