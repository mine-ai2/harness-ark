# Changelog

## Unreleased — configurable tool-loop ceiling (mine-capstone#1423)

- **`agents.<name>.max_iterations`** (default `16`) replaces the hard-coded
  per-turn tool-loop ceiling; **`agents.<name>.max_iterations_ceiling`**
  (default `64`) bounds what a session may ask for. The Talos deploy
  template sets `32` / `64`.
- **Session `metadata.max_iterations`** is honoured like `effort`: a
  positive integer only ever RAISES the configured value, clamped to the
  agent's ceiling; anything else is ignored. `effort: high` (32) keeps
  working — the turn takes the largest of the three, under the ceiling.
- **`done.iterations` / `done.max_iterations`**: every terminal `done`
  (plain-text end, `max_iterations`, classified error, `stop`) now reports
  the provider calls the turn made and the ceiling it ran under, so clients
  can render "stopped at the tool-step limit (N)". Additive keys.
- `GET /health` → `"features": ["mid_turn_input", "max_iterations_override"]`.
  `deploy/scripts/smoke.sh` already tolerates additive features (PR #25); a
  test now pins that against the new body.

## Unreleased — mid-turn input

- **`user_message` while a turn runs is injected, not a second turn.** The
  WS handler queues it into the running turn (per-session inbox); the
  runtime drains the queue after each tool-results batch, before the next
  provider call — persisted as `UserText` with `mid_turn: true` (also in
  `/history` + catch-up `data`; turn starts carry `false`), announced as
  `user_message_injected {client_message_id, text}`. Optional
  `client_message_id` on `user_message` is echoed back.
- **`done.undelivered`**: queued messages that never reached the model
  (plain-text end, `max_iterations`, error, `stop`) are listed on the
  terminal frame and cleared — Ark never auto-starts a follow-on turn.
- Turn tasks are registered synchronously at spawn, closing a window where
  two buffered `user_message`s could start two concurrent turns.
- Anthropic/Gemini adapters fold text that follows tool results into the
  same user turn; tool-result elision does not count `mid_turn` text as a
  turn boundary.
- `GET /health` → `{"ok": true, "features": ["mid_turn_input"]}`; the CLI
  viewer prints delivered / undelivered mid-turn messages.

## Unreleased — provider resilience (mine-capstone#1413)

- **`upstream_unavailable`** joins the classified provider error codes:
  5xx, connection errors, read timeouts and OpenRouter's "Upstream idle
  timeout exceeded" / "Provider returned error" envelopes (never a 4xx).
  Like `rate_limit`, it is retried after 2 / 5 / 15 s when it arrives
  before anything has streamed; once output has streamed there is no retry.
- **Partial text survives a mid-stream failure**: the text already
  streamed is saved as `AssistantText` before the `RunError` row.
- **Read timeout**: the OpenAI / OpenRouter clients use
  `httpx.Timeout(connect=10, read=120, write=30, pool=10)` instead of the
  SDK's 600 s; `providers.<name>.read_timeout_seconds` overrides the read
  leg.
- **Truncated tool calls are not executed**: argument JSON cut off by the
  output limit yields `tool_call {…, "truncated": true}` and an error
  `tool_result` ("arguments truncated by the output limit — retry with a
  smaller call") instead of running the tool with `{}`.

## Unreleased — web-search key plumbing + readiness

- **Deploys can carry a search key** (mine-capstone#1422). The config
  template renders `tools.search_web` / `tools.brave_search` /
  `tools.tavily` from the optional `BRAVE_SEARCH_API_KEY` /
  `TAVILY_API_KEY` environment secrets; `render-config.sh` gains
  `OPTIONAL_VARS` (unset → `""`, feature off, deploy green) and picks the
  provider from the key that is present. Owner step in `deploy/README.md`.
- **`GET /tools/readiness`** (authenticated) →
  `{"search_web": {"configured": bool, "provider": str}}` — config only, no
  network call, never the key. `/health` is unchanged.

## Unreleased — context efficiency: named blocks, tool-result elision, prompt caching

Port of the upstream context-efficiency PR
([druths/ark#4](https://github.com/druths/ark/pull/4)) onto the fork
(mine-capstone#697), minus the compaction integration this build doesn't
have.

- **Named context blocks.** `POST .../context` accepts `"name"`; a named
  block is replaced at prompt-build time — the LAST text renders at the
  FIRST occurrence's position — so a periodically refreshed block (focus
  object, mode note) stops growing the prompt. Unnamed appends stay
  additive; history rows are never mutated. The response gains
  `replaced: true|false`.
- **`GET .../context` introspection**: `system_prompt_bytes`,
  `blocks[{name, bytes, seq}]` deduped exactly as rendered, latest usage,
  `context_window`, and `compactions` (always 0 here, kept for shape
  parity with upstream).
- **Tool-result elision** (in-memory only, rows untouched): once in-view
  tool-result bytes exceed `tool_result_max_bytes` (64 KB), ONE pass
  replaces results older than the last `tool_result_keep_turns` (2) user
  turns and larger than `tool_result_elide_over` (2 KB) with a short stub.
  Single-pass hysteresis by design — a per-turn trim would bust the
  provider prompt cache every turn.
- **Prompt caching** (`agents.<name>.prompt_caching`, default true):
  `cache_control` markers on the system block and conversation tail for
  Anthropic native and `anthropic/*` via OpenRouter. Usage is normalized
  across all three adapters so `input_tokens` is ALWAYS the total prompt;
  `cached_input_tokens`/`cache_write_tokens` land on `TurnMetrics` rows,
  `turn_usage` wire events, and the CLI's usage line (`% cached`).
- kimi-k3 added to the context-window table (256k).

## Unreleased — proxy-skill schema fixes

- **`@tool` understands PEP 604 unions** (mine-capstone#1419).
  `_hint_to_schema` only unwrapped `typing.Union`, so `X | None` fell through
  to `string`: `mineai_call_tool.options` is now `object` and
  `mineai_list_tools.names` is `array` (`items: string` — a scalar element
  type is declared). Bare `list` / `dict` hints map to `array` / `object`.
- **Tool descriptions are the whole docstring**, not its first paragraph, so
  the guidance after the summary reaches the model (`remediation`,
  `retryable`, `replayed`, `_compaction`, `options.full`).
  `@tool(description="…")` overrides the docstring. The two proxy docstrings
  were rewritten as model-facing instructions: `mineai_call_tool` 107 → 693
  bytes, `mineai_list_tools` 94 → 319 bytes.
- **Honest `agent_image.attached`.** Only the Anthropic translator carries
  `ToolResult.images`; on OpenRouter / OpenAI / Google the image was dropped
  while the result said `attached: true`. `ark.provider.
  carries_tool_result_images(provider_type)` states which paths carry
  images; the proxy skill now skips the fetch on the others and returns
  `agent_image: {attached: false, note: "<one-line reason>"}`.

## Unreleased — share_with_client no longer poisons the conversation

`share_with_client` appends its `SharedFile` row from inside the tool call,
so it landed BETWEEN the assistant's `ToolCall` and the `ToolResult` the turn
loop appends after it. The provider folders group a contiguous
`(AssistantText | ToolCall | SharedFile)` run into one assistant message, so
the first `SharedFile` of a turn was absorbed harmlessly but every one after
it opened a NEW assistant message between the tool calls and their results —
emitting a `tool` message with no preceding assistant tool call. Two shares
in one turn was enough. History is durable, so once a turn did this EVERY
later turn re-sent the malformed array and the session could never recover.

Seen twice in production on two providers: Kimi K3 `400 "tool messages need a
tool/name or a preceding assistant tool call"` and Gemini `"The model request
was rejected"`. `SharedFile` now joins `_llm_excluded` — the client still gets
its artifact rows, and the model still learns about the file from the tool's
own result string (`shared <path> with the client (<n> bytes)`).

`classify_provider_error` gains a **`bad_request`** code for "we sent
something the model would not accept" — distinct from a transient failure
because retrying identical input can never help. It is matched after
`rate_limit`/`auth` so those keep their specific codes. Error messages are
also unwrapped from the provider's stringified JSON body, so clients surface
the human sentence instead of `Error code: 400 - {'error': {...}}`.

## Unreleased — Talos persona: finish-or-ask, truth from tool results, identity

- `deploy/agents/talos/session_context.md` rewritten (mine-capstone#1420,
  owner decisions T3 / T7), 2,535 → 4,550 bytes:
  - **Identity** — "Talos, built by MineAI"; never name the underlying model
    or its vendor; asked directly: "a hosted model MineAI selects".
  - **Finish or ask** — every turn ends in exactly one of three ways: the
    result, a question (`chat.ask_user` when present), or writes parked for
    approval. Never on a promise ("Let me…").
  - **Truth from tool results** — a write is done only when a tool result
    says so; quote the id.
  - **Errors** — read `error.message` / `error.remediation`, correct once,
    else ask; never repeat a denied or identical failing call.
  - **Numbers** — totals via `run_command`, showing the rows.
  - **Uploads** — read the bytes (`list_uploads`, `read_file`, `openpyxl`,
    `pypdf`) before answering; never guess from a file name.
  - The `run_command` foreground rule (mine-capstone#1418).
  - Kept: the working-directory, `share_with_client`, documents,
    `embed_block` and MineAI-tools sections.
- `tests/test_talos_persona.py` pins the rules and the kept lines.
- Applies on the next deploy (the file is copied to
  `~/.ark/agents/talos/`); sessions pick it up on their next turn.

## Unreleased — one file root for project sessions + document libraries

Tool execution in a **project-bound session** now runs in the PROJECT ROOT
instead of the agent workspace (mine-capstone#602). That is the root uploads
already land in and the root every MineAI surface reads — `workspace_files.*`,
the files panel, the download proxy — so `write_file`/`read_file`/
`run_command` finally agree with what the user can see. Unbound sessions are
unchanged (agent workspace).

`share_with_client` resolves against the same root for bound sessions and
publishes a PROJECT-ROOT-relative path, which is exactly what the MineAI
download proxy feeds to `read_project_file` — the shared-file → download
round trip returned 404 for every project session before this. The other root
is tried as a fallback, so paths produced under the old behavior still share
successfully.

`python-pptx`, `openpyxl`, `pypdf`, and `reportlab` join `requirements.txt`
(pure-Python wheels) so agents can generate real PPTX/XLSX/PDF artifacts with
`run_command` and hand them over with `share_with_client`. Talos's
`session_context.md` documents the project-root file home, the document
libraries, and the verbatim-`embed_block` norm.

## Unreleased — `run_command` detach prevention

- **`run_command` refuses commands that detach** (mine-capstone#1418). A
  detached loop outlived its turn by 13 minutes in production and ignored
  `stop`, because `stop` signals the command's process group and `setsid`
  leaves it. Before spawning, the command is scanned (`ark/shell_guard.py`)
  and rejected with a teaching `ToolError` when it uses `setsid`, `nohup`,
  `disown`, `screen`, `tmux`, `systemd-run`, `crontab` or `at` as a command
  (also by path, behind `sudo` / `env` / `timeout` / `xargs`, inside
  `sh -c '…'`, `eval` or a here-doc fed to a shell), or a background `&`
  that is not reaped by a later top-level `wait`.
- Still allowed: `&&`, `|&`, `2>&1`, `>&2`, `&>`, `&` inside quotes,
  arithmetic `$(( a & b ))`, here-doc bodies fed to non-shell programs, and
  the parallel idiom `a & b & wait`.
- The scan is a guard against model habits, not a sandbox: a script written
  to disk and then run is not inspected (cgroup kill is mine-capstone#1434).
  Rules and examples: `docs/tools.md`.

## Unreleased — advisory per-session model/effort overrides

Session-create metadata may carry `model` (any provider model id) and
`effort` (`medium` | `high`). The turn loop resolves them per session: the
model override replaces the agent's configured model and is echoed in
usage events/metrics (the effective model, mine-capstone#568); the `high`
effort preset raises the output budget to 8192 tokens and the tool-loop
ceiling to 32 iterations — presets only ever RAISE the agent's configured
budgets. Absent or unknown values fall through to today's behavior exactly
(ignore-if-absent), so clients that send nothing are unaffected.

## Unreleased — provider rate-limit backoff

A provider 429 that arrives before ANY event has streamed is retried with
backoff (2s/5s/15s) instead of failing the turn — heavy tool-loop sessions
on rate-limited serverless inference (mine-capstone#557 CP2) no longer
surface FAILED turns for transient throttles. A 429 after output has
streamed still fails honestly (a replayed stream would double-emit), as
does the fourth strike.

## Unreleased — MCP servers as first-class tool sources

Ark speaks [Model Context Protocol](https://modelcontextprotocol.io) as a
client. Configured MCP servers appear to agents alongside Python skills,
same discovery + loading affordances. See [docs/mcp.md](docs/mcp.md) for
the full reference.

### New config

Two additive blocks, both optional:

```json
"mcp_servers": {
  "linear":   { "transport": "stdio", "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-linear"],
                "env": { "LINEAR_API_KEY": "lin_..." } },
  "notion":   { "transport": "http", "url": "https://mcp.notion.com/mcp",
                "headers": { "Authorization": "Bearer nti_..." } }
},
"agents": {
  "scribe": {
    ...
    "mcp_servers": ["linear", "notion"],           // per-agent whitelist
    "always_loaded_mcp_servers": ["linear"]        // schemas exposed every turn
  }
}
```

Existing configs continue to work unchanged.

### Tool namespace

MCP tool names are prefixed with the server name: `linear__create_issue`,
`postgres__query`. Double-underscore separator so no provider's
tool-schema validator objects.

### Unified with skills

`list_skills` shows both Python skills and MCP servers (tagged `(mcp)`),
and `load_skill("linear")` works uniformly — the distinction is invisible
from the agent's perspective. The only difference is the tool-name
prefix.

### Lifecycle

Persistent connections opened at server boot and reused across all
sessions. Per-server startup failures don't abort Ark — the server is
marked unavailable, its tools return errors when called. Connections
close cleanly on shutdown.

`GET /agents/{name}` now includes per-agent MCP server status
(`ready`/`error`/`tool_count`/`always_loaded`) so clients can render an
"MCP health" panel.

### Sharp edges

- **stdio servers are uvicorn subprocesses**. Clean shutdown via
  `systemctl restart`; `kill -9` may leave zombies.
- **MCP tools have no context**. No `current_context()`, no DB, no
  workspace. Right boundary for external integrations.
- **Token bloat if abused**. Always-loading multiple 50-tool servers is
  real cost. Prefer lazy `load_skill` unless the agent uses those tools
  every turn.
- **No per-tool ACL yet**. You can gate at the server level, not per
  tool. Comes later.

### Dependency

Adds `mcp>=1.0` (official Python SDK). Requires Python 3.10+; the
production container is on 3.11 and the dev container on 3.12, so this is
fine. The local dev venv on macOS Python 3.9 keeps working — the SDK
import in `ark/mcp.py` is lazy and gated on config, and MCP-specific
tests use a stub connection factory.

## Unreleased — Cron fire history + session metadata + ark show

For debugging "what did this cron actually do," the scheduler now records
which cron entry triggered each fire, and there are dedicated endpoints +
CLI commands for inspecting the history.

### Schema migration v4

Adds `sessions.cron_id TEXT` (nullable). Populated only for sessions
created by the scheduler firing that cron. Existing sessions stay `NULL`.
No backfill — history starts now.

### New REST endpoints

```
GET /sessions/{sid}
  → { id, agent_name, kind, created_at, ended_at, project_id, cron_id,
      cron_prompt? }   # cron_prompt present only when kind='cron'

GET /agents/{name}/crons/{cron_id}/sessions?limit=N
  → [ { session_id, created_at, ended_at, had_error, error_code, summary }, … ]
```

`summary` resolution order: first `post_to_session.body` (covers the most
common cron pattern — "send a briefing"), then last `AssistantText`, then
`"(no output)"` for fires that produced nothing (Gemini safety filter,
empty user input, etc.).

`had_error` + `error_code` come from any `RunError` row persisted during
the run.

### New CLI commands

```
ark cron history <agent> <cron-id> [--limit 20]
ark show <session-id>
```

`ark show` works for any session kind (cron, heartbeat, conversational).
It collapses turns into a readable transcript, surfaces `RunError` and
`TurnMetrics` rows inline, and prints the cron prompt when applicable.

## Unreleased — Recursive directory delete

`DELETE /projects/{id}/files/{path}` and `DELETE /agents/{name}/files/{path}`
now remove directories recursively (whole subtree). Previously they only
removed empty directories, returning `409` otherwise.

**Behavior change for clients**: if you were relying on `409` to detect
"this is a non-empty directory" and then prompting the user to confirm,
that signal is gone — the call now succeeds and the contents are removed.
If you want a confirm-before-recursive-delete UX, gate that on the client
side using the directory listing returned by `GET`.

Defense-in-depth note: the handler explicitly refuses to delete a path
that resolves to the project root or workspace root itself, even though
URL normalization already eats `.` / `..` segments before they reach the
handler.

## Unreleased — File rename

Adds an `op=rename` action to the file management `POST` handler on both
the project and workspace filesystem endpoints. Works on files and
directories, never silently overwrites, and applies path-traversal checks
to both source and destination.

```
POST /projects/{id}/files/{path}?op=rename&dest=<dest>
POST /agents/{name}/files/{path}?op=rename&dest=<dest>
```

Responses on success: `{"ok": true, "from": "<old>", "to": "<new>"}`.
Errors: `400` if `dest` is missing or escapes the root; `404` if the
source doesn't exist; `409` if `dest` already exists.

## Unreleased — Workspace filesystem REST + live events

Adds a browsable / editable REST surface for an agent's workspace,
mirroring the project filesystem endpoints. The previously download-only
`GET /agents/{name}/files/{path}` now also returns directory listings when
the target is a directory, and is joined by `PUT` / `DELETE` / `POST ?op=mkdir`
for symmetry with `/projects/{id}/files/...`. Every agent's workspace is
now also filesystem-watched, with changes fanning out as a new
`workspace_file_changed` event on `/events`.

### New on the wire

**REST**:

```
GET    /agents/{name}/files                  # list workspace root
GET    /agents/{name}/files/{path}           # file → bytes; dir → JSON listing
PUT    /agents/{name}/files/{path}           # write file (raw body)
DELETE /agents/{name}/files/{path}           # delete file or empty dir
POST   /agents/{name}/files/{path}?op=mkdir
```

**New WS event** on `/events`:

```json
{
  "type": "workspace_file_changed",
  "agent_name": "scribe",
  "path": "scratch/draft.md",
  "change": "created" | "modified" | "deleted"
}
```

Same coalescing window and ignore-list as `project_file_changed`.

### Behavior change worth flagging

The existing `GET /agents/{name}/files/{path}` endpoint **adds a new
behavior** when the target path is a directory: it now returns a JSON
listing instead of 404. Files continue to stream as bytes. If a client was
relying on directory-paths returning 404, switch to checking the response
content-type or shape.

### Server-side internals

- `ark/file_watcher.py` generalized: a `FileWatcher` now hosts multiple
  *subjects* (kinds: `project` or `workspace`) with one Observer.
  `watch(kind, id, root)` / `unwatch(kind, id)`. Event-type and id-field
  mapping is data-driven.
- `ark/server.py`: workspace endpoints added; lifespan now starts a
  workspace watch for every configured agent at boot.
- No DB schema change.

## Unreleased — Projects

Adds a new concept of **projects** — shared user-visible working
directories that one or more sessions can be bound to. Unlike an agent's
private workspace, a project's contents are intended for the user to
inspect, edit, upload to, and watch changing in real time. Multiple agents
can work in one project.

See [docs/projects.md](docs/projects.md) for the full reference.

### New on the wire

**REST: project CRUD**

```
POST   /projects                         # create
GET    /projects                         # list active; ?include_deleted=true for all
GET    /projects/{id}
PUT    /projects/{id}                    # update name/description/project_context
DELETE /projects/{id}                    # soft-delete (files survive)
```

**REST: per-project filesystem**

```
GET    /projects/{id}/files
GET    /projects/{id}/files/{path}       # file → bytes; dir → JSON listing
PUT    /projects/{id}/files/{path}       # raw body
DELETE /projects/{id}/files/{path}
POST   /projects/{id}/files/{path}?op=mkdir
```

**Session creation** (`POST /agents/{name}/sessions`) now accepts an optional
`project_id` to bind the session to a project at creation. Binding is
immutable for the life of the session.

```diff
  POST /agents/{name}/sessions
  {
    "context": "...",
+   "project_id": "<project-uuid>"
  }
```

**New WS event** on `/events`:

```json
{
  "type": "project_file_changed",
  "project_id": "<uuid>",
  "path": "subdir/draft.md",
  "change": "created" | "modified" | "deleted"
}
```

Coalesced within ~200ms, with a default ignore-list (`.git`,
`node_modules`, `__pycache__`, etc.).

### New / changed agent tools

| Tool | Change |
|---|---|
| `get_current_session_info` | Now includes `project_id`, `project_name`, `project_root` (null when the session isn't in a project). |
| `get_project_info` | **NEW.** Returns the project record (id, name, root, description, project_context) or null. |
| `list_uploads` | Now dispatches: lists `<project_root>/uploads/` when in a project, `<workspace>/uploads/` otherwise. No call-site change. |

### Behavior changes for project sessions

- **System prompt** gains a "Project (this session)" section between the
  Environment stanza and per-session context. The agent is told the project
  root path and instructed to default to operating under it unless
  explicitly asked to modify the workspace.
- **Uploads** land in `<project_root>/uploads/` instead of the workspace's
  uploads dir.
- **`cwd` is unchanged** — still the agent's workspace. The agent uses
  absolute paths when operating on project files. This was a deliberate
  call to keep `cwd` predictable across all sessions.

### DB schema

Migration to user_version 3 adds:

- New `projects` table (id, name, root, description, project_context,
  created_at, deleted_at).
- New `project_id` column on `sessions` (nullable, FK).
- Unique index on `projects(name)` filtered to non-deleted rows, so a
  deleted project's name can be reused.

Applied automatically on server start.

### Client migration notes

This release is **additive** — existing clients that don't use projects
continue to work unchanged. To adopt projects:

1. Surface a project picker. On startup, `GET /projects` for the list.
2. When creating a session, optionally include `project_id` in the body.
3. Handle the new WS event type `project_file_changed`. Filter by
   `project_id` if you only care about specific projects.
4. Build a file browser / editor against the per-project filesystem
   endpoints. Listings are JSON; file contents are raw bytes.

### Server-side internals

- New `ark/projects.py` for CRUD + path resolution (mirrors `ark/workspace.py`).
- New `ark/file_watcher.py` — `watchdog`-based per-project filesystem
  watcher, with coalescing + ignore-list, publishing to the broker.
- `ark/runtime.py`: `session_project()` helper; `system_prompt` accepts a
  `project` arg.
- `ark/server.py`: project CRUD + filesystem endpoints; lifespan starts the
  watcher and adds watches for all active projects.
- `watchdog>=4.0` added to `requirements.txt`.

## Earlier — Unified event stream

(Original entry — see git history for details.) Replaced the per-session
WebSocket with a single per-client event stream (`WS /events`), added a
cross-session catch-up REST endpoint (`GET /events?since_id=...`), and
removed the old per-session WS endpoint. Every server-pushed event now
carries `session_id` and `agent_name`; commands sent over the WS specify
their target session in the body.
