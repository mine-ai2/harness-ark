# Sessions

A *session* is one conversation thread with an agent. Three kinds exist
(`conversational`, `heartbeat`, `cron` — see [design/design.md](../design/design.md)),
all sharing the same shape: a UUID, an agent owner, an ordered list of
messages, and an open-ended lifetime.

This doc covers the session-level API surface. For file transfer (uploads,
downloads, agent-shared artifacts) see [files.md](files.md).

## REST endpoints

All require `Authorization: Bearer <auth_secret>`.

### Create a session

```
POST /agents/{name}/sessions
Body (optional): { "context": "..." }
→ { "id": "<uuid>" }
```

Always creates a `conversational` session. If `context` is provided, it's
appended as the session's first `SessionContext` message — see
[Per-session context](#per-session-context) below.

Empty or absent bodies are accepted (creates an empty session, no context).
`Content-Type` of `application/json` is not strictly required for the empty
case.

### List sessions

```
GET /agents/{name}/sessions
GET /agents/{name}/sessions?kind=conversational&limit=20
→ [ { id, agent_name, kind, created_at, ended_at }, ... ]
```

Most recent first. `kind` filters to `conversational`, `heartbeat`, or
`cron`. `limit` defaults to 50.

### Read history

```
GET /agents/{name}/sessions/{sid}/history
→ [ { "kind": "<MessageKind>", "data": {...} }, ... ]
```

Returns every message in the session, ordered chronologically. `kind` is the
class name of the message (`UserText`, `AssistantText`, `ToolCall`,
`ToolResult`, `UploadMessage`, `SharedFile`, `SessionContext`).

### Delete a session

```
DELETE /agents/{name}/sessions/{sid}
→ { "ok": true }
```

Deletes the session row and (via cascade) all of its messages. Workspace
files survive — they're agent-scoped, not session-scoped. See
[files.md](files.md) for the file lifecycle nuance.

## Per-session context

The agent's persona and behavior come from `<ARK_HOME>/agents/<name>/session_context.md`
(see [config.md](config.md)) — that's set by whoever runs the server and is
the same across all sessions of one agent. **Per-session context** lets a
*client* layer additional instructions on top, just for one session, without
touching the agent file.

### How it stacks

The system prompt sent to the model is composed top-to-bottom:

```
<agent's session_context.md content>          ← agent persona/identity

---
Environment (managed by the Ark harness, do not invent paths):
- Your name: ...
- Your workspace directory: ...
- ...                                          ← runtime facts

---
Session context (provided by the client for this session —
additive, do not override the agent context above):
<context message 1>

<context message 2>                            ← client-supplied,
                                                  only if any have been added
```

The "do not override" line makes the layering legible to the model.

### Adding context

```
POST /agents/{name}/sessions
Body: { "context": "..." }                    ← seeds on session creation

POST /agents/{name}/sessions/{sid}/context
Body: { "context": "..." }                    ← appends mid-session
→ { "ok": true, "count": N }                  ← N = total context messages
```

The mid-session endpoint:
- **Always appends.** No replace, no edit. Multiple posts accumulate in
  the order they arrive.
- Rejects empty/whitespace-only text with `400`.
- Returns the total context-message count so the client can confirm, and
  `replaced` when a named block already existed (see Named blocks below).

### Behavior

- **Visibility timing.** New context shows up on the *next* user turn, not
  within an in-flight one. The system prompt is built once at the start of
  each turn; mid-tool-loop additions wait their turn.
- **Not sent as LLM messages.** `SessionContext` rows live in the session
  history (for audit + replay) but the runtime strips them before passing
  the message list to the provider. They contribute to the system prompt
  only — otherwise the model would see the same text twice.
- **History inspection.** They appear as `{"kind": "SessionContext"}` in
  `GET /history` so clients can see what's been added.
- **No DELETE.** Wipe-and-restart isn't supported in v1. If you really need
  a clean slate, delete the session and create a new one.

### CLI

```
ark chat <agent> --context "..."             # seed at creation
ark chat <agent> --context-file PATH         # read from file
ark chat <agent> --session SID --context "..." # append to a resumed session

# mid-chat
you> /context <additional instructions>
```

### Named blocks

`POST .../context` accepts an optional `"name"`. A named block is
REPLACED in the system prompt when the same name is appended again — the
last text renders at the first occurrence's position, so a periodically
refreshed block (a focus object, a mode note) costs one slot instead of
growing the prompt every refresh. Unnamed appends stay additive. The
response reports `replaced: true|false`. Rows in history are append-only;
the dedupe is prompt-build-time only.

`GET /agents/{name}/sessions/{sid}/context` returns the introspection
view: `system_prompt_bytes`, `blocks[{name, bytes, seq}]` (deduped as
rendered), `last_input_tokens`, `last_cached_input_tokens`,
`context_window`, `compactions` (always `0` on this build — the field is
kept for shape parity with upstream servers that compact).

### Tool-result elision

Old, oversized tool results are elided from the LLM's view (never from
history) once the in-view result bytes exceed
`tool_result_max_bytes` (64 KB): one pass replaces results older than the
last `tool_result_keep_turns` (2) user turns and larger than
`tool_result_elide_over` (2 KB) with
`[tool result elided: N bytes; tool <name>; call <id> — re-run if needed]`.
The single-pass hysteresis keeps the provider prompt cache warm.

### Cache telemetry

`turn_usage` events and `TurnMetrics` rows carry `cached_input_tokens`
and `cache_write_tokens`; `input_tokens` is ALWAYS the total prompt
(providers that exclude cached tokens from their raw count are
normalized). With `agents.<name>.prompt_caching` (default true), Anthropic
paths (native + `anthropic/*` via OpenRouter) get `cache_control` markers
on the system block and the conversation tail, so the repeated prefix is
served from cache.

## The event stream (unified per-client)

Ark exposes a **single WebSocket per client** that carries events for every
session the bearer token has access to. The same connection delivers
streaming text from the active chat, cron-injected messages from other
sessions, tool calls happening in background runs, and so on — clients
multiplex on `session_id` to decide what to render where.

```
WS /events
Authorization: Bearer <auth_secret>           # header, or ?token=... in URL
```

Every event the server pushes has `session_id` and (where applicable)
`agent_name`. Commands the client sends carry `session_id` to route to the
right session.

### Server → client events

| Event | Fields | When |
|---|---|---|
| `assistant_delta` | `text` | Streaming assistant text |
| `assistant_message` | `text` | End of one provider turn |
| `thinking` | `delta` | Extended-thinking text (Gemini/Anthropic) |
| `tool_call` | `id`, `name`, `input`, `truncated`? | Model invoked a tool. `truncated: true` (omitted otherwise) marks a call whose arguments were cut off by the output limit — it is answered with an error result, never executed. |
| `tool_result` | `id`, `output`, `error` | Tool returned |
| `turn_usage` | `input_tokens`, `output_tokens`, `model`, `context_window` | Per-turn token counts (`context_window` is null if unknown). See [Usage tracking](#usage-tracking) below. |
| `file_available` | `path`, `description`, `size` | Agent shared a file (see [files.md](files.md)) |
| `injected_message` | `from_session_id`, `text` | Another session injected a message via `post_to_session` |
| `user_message_injected` | `client_message_id`, `text` | A `user_message` sent while this session's turn was running was just added to the model's history (after a tool-results batch, before the next provider call). See [Mid-turn input](#mid-turn-input). |
| `error` | `code`, `message` | Classified failure. `code` is one of `context_too_long`, `rate_limit`, `auth`, `other`. The runtime persists the same error as a `RunError` message in history. |
| `done` | `stop_reason`, `iterations`, `max_iterations`, `undelivered`? | Whole run-loop finished for that session, awaiting next user input. On classified errors, `stop_reason` is `"error:<code>"`; after `stop`, `stopped: true` and `stop_reason: "stopped"`; when the tool loop hit its ceiling, `stop_reason` is `"max_iterations"`. `iterations` is the number of provider calls the turn made and `max_iterations` the ceiling it ran under (so `iterations == max_iterations` on a capped turn). `undelivered` (omitted when empty) lists mid-turn messages that never reached the model: `[{"client_message_id", "text"}]`. |

Every event also carries `session_id` and (except for the broad "error" case
where the session couldn't be identified) `agent_name`.

### Client → server commands

| Command | Required fields | Effect |
|---|---|---|
| `user_message` | `session_id`, `text` (optional `client_message_id`: string) | No turn running → start a new turn in that session. Multiple sessions can have turns running concurrently — events stream back tagged with their `session_id`. A turn already running for the session → the message is queued INTO that turn ([Mid-turn input](#mid-turn-input)); a session never has two concurrent turns from this command. |
| `stop` | `session_id` | Cancel the running turn: the turn publishes `done {"stopped": true}` (with `undelivered` for queued mid-turn input) and any in-flight `run_command` process group is terminated. No running turn → silent no-op. |

Per-session context is **not** added over the WS — it's a REST operation
even mid-chat. The CLI does the REST call when you type `/context ...`.

### Mid-turn input

A `user_message` that arrives while the session's turn is running is
queued into that turn instead of starting another one. After each
tool-results batch — right before the next provider call — the runtime
drains the queue in arrival order: each message is persisted as a
`UserText` at that point in history with `"mid_turn": true` (so `/history`
and catch-up can tell it from a turn start, whose `mid_turn` is `false`)
and announced with `user_message_injected`, echoing the client's
`client_message_id`. Provider adapters fold that text
into the same user turn as the tool results (Anthropic/Gemini) or send it
as the next `user` message (OpenAI-compatible), so the model reads it at
its next step.

Messages still queued when the turn ends — the model answered without
another tool call, hit `max_iterations`, errored, or was stopped — are
**not** run automatically: the terminal `done` (or the unclassified
`error` frame) lists them in `undelivered`, and the client decides whether
to send them as the next turn. A message that arrives after the turn has
closed starts a new turn as usual. `GET /health` advertises the capability
as `mid_turn_input` in its `features` list.

### Cross-session catch-up

```
GET /events?since_id=<int>&since_ms=<int>&limit=<int>
```

Returns persisted messages across *every* session, ordered by the monotonic
message id. Use this to fill the gap between disconnect and reconnect, to
compute unread counts, or to populate "what's new since I last opened the
app" UIs.

Response:

```json
{
  "events": [
    {
      "id": 12345,
      "session_id": "...",
      "agent_name": "scribe",
      "created_at": 1747852800000,
      "kind": "AssistantText",
      "data": { "text": "..." }
    },
    {
      "id": 12346,
      "session_id": "different-session",
      "agent_name": "vanto",
      "created_at": 1747852805000,
      "kind": "InjectedMessage",
      "data": { "text": "...", "from_session_id": "..." }
    }
  ],
  "next_since_id": 12346,
  "has_more": false
}
```

- `since_id` is the durable cursor — pass back what came as `next_since_id`
  on your previous call to resume cleanly.
- `since_ms` is a wall-clock-relative window (Unix milliseconds). Best-effort
  — wall-clock ties can be ambiguous; prefer `since_id` for "exact resume."
- Default (no cursor) returns the most recent `limit` events, ascending.
- `limit` defaults to 200, max 1000.
- Same `kind` translation as `/history` — including `InjectedMessage`
  surfacing for cross-session injections.

## Usage tracking

Every provider call (every iteration of the model→tools→model loop within
a user turn) emits a `turn_usage` event with token counts pulled from the
provider's response metadata. Two consumers:

- **Live UI**. The CLI prints a dim indicator after each turn:
  `[12,440/200,000 ctx (6.2%) · out 348 · claude-sonnet-4-6]`. When the
  model's context ceiling is unknown, the percentage is omitted.
- **Persistent record**. Each event is also written to the session's
  message log as a `TurnMetrics` row. These rows are filtered out before
  the message list is sent to the next provider call (they're telemetry,
  not conversation), but `GET /history` returns them so clients can sum
  token usage across a session.

**Context-ceiling source of truth.** The harness ships a small table of
known model → max input tokens in [ark/models.py](../ark/models.py).
You can override per-agent in config:

```json
"agents": {
  "scribe": {
    "provider": "anthropic",
    "model": "claude-sonnet-4-6",
    "max_context_tokens": 1000000   // opt into Anthropic's 1M beta
  }
}
```

If neither the table nor a config override has a value, `context_window`
is `null` in the event and the CLI shows raw counts only.

**No compaction in v1.** When a session's accumulated input would exceed
the model's window, the provider returns an error, the runtime classifies
it as `context_too_long` and records it as a `RunError` in history. The
CLI surfaces this with an actionable message. Recovery is "start a new
session." Compaction / summarization is a separate piece of work.

## Error tracking

Provider exceptions are caught inside `run_user_turn`, classified into one
of these codes, persisted as a `RunError` message, and surfaced over the WS
as an `error` event:

| Code | Triggered by |
|---|---|
| `context_too_long` | "context length exceeded" / "prompt is too long" / "input is too long" from any provider |
| `rate_limit` | 429s, "rate limit" in the message, or a `RateLimit*` exception type |
| `auth` | 401s, "authentication" / "invalid api key" in the message, or `Authentication*` exception types |
| `bad_request` | 400s / `BadRequest*` exception types — the provider rejected what we sent; retrying identical input cannot help |
| `upstream_unavailable` | The provider or the path to it failed: 5xx, connection errors, read timeouts (`providers.<name>.read_timeout_seconds`), OpenRouter's "Upstream idle timeout exceeded" / "Provider returned error" (never for a 4xx) |
| `other` | Anything else |

**Transient failures are retried before the first byte.** A `rate_limit`
or `upstream_unavailable` failure that arrives before the provider has
streamed anything is retried after 2 s, 5 s and 15 s; the fourth failure
surfaces as the error. Once anything has streamed there is no retry (a
replayed stream would double-emit to clients) — instead the text already
streamed is saved as an `AssistantText` message *before* the `RunError`
row, so history and the model's next turn keep what the user saw.

**Truncated tool calls are not executed.** When the output limit cuts a
tool call's argument JSON, the `tool_call` event carries `truncated: true`
(with `input: {}`), the tool does not run, and its `tool_result` is an
error: "arguments truncated by the output limit — retry with a smaller
call".

After an error, the run loop ends with `stop_reason: "error:<code>"`. The
session is not deleted — history is fully readable and you can attempt
another turn (which will likely hit the same problem until you act on the
code).

## Cross-session messaging

An agent can inject a message into another of its own sessions via the
built-in `post_to_session` tool. The receiving session records the message
in history and pushes a `file_available`-style `injected_message` event to
any connected WS clients. See [design/design.md §8](../design/design.md) for
the rationale; the implementation lives in [ark/broker.py](../ark/broker.py)
and the `post_to_session` tool in [ark/tools.py](../ark/tools.py).

## Advisory model/effort overrides

Three session-create metadata keys get runtime meaning (everything else in
`metadata` stays opaque, surfaced to skills only):

```json
{ "metadata": { "model": "moonshotai/kimi-k3", "effort": "high", "max_iterations": 48 } }
```

- `model` — any provider model id; replaces the agent's configured model
  for this session's turns. The **effective** model is echoed in
  `turn_usage` events and persisted metrics, so clients always see what
  actually ran. A bad id fails the provider call and surfaces as the usual
  run error.
- `effort` — `medium` (the baseline, explicit no-op) or `high` (output
  budget raised to 8192 tokens, tool-loop ceiling to 32 iterations).
  Presets only ever *raise* the agent's configured budgets.
- `max_iterations` — a positive integer asking for a higher tool-loop
  ceiling for this session's turns. Additive like `effort`: the turn runs
  under the largest of the agent's configured `max_iterations`, the effort
  preset and this value, clamped to the agent's `max_iterations_ceiling`
  (default 64). It can never lower the configured value; non-integers and
  values ≤ 0 are ignored. The ceiling a turn actually ran under comes back
  as `done.max_iterations`. `GET /health` advertises the capability as
  `max_iterations_override` in `features`.

Absent or unrecognized values fall through to the agent's configuration —
fully backward compatible; clients that send nothing are unaffected.

## Session metadata + cron fire history

For debugging "what did the cron actually do," two endpoints + two CLI
commands:

```
GET /sessions/{sid}                                 # session metadata
GET /agents/{name}/crons/{cron_id}/sessions[?limit] # fires of a specific cron
```

The metadata endpoint returns `{id, agent_name, kind, created_at, ended_at,
project_id, cron_id, cron_prompt?}`. `cron_prompt` is present only when the
session is a cron fire — it's the prompt from the cron entry at the time the
fire was rendered, which makes transcripts self-explanatory.

The fire-history endpoint returns each fire enriched with a one-line
`summary` (the first `post_to_session` body, falling back to last
`AssistantText`, falling back to `"(no output)"`), plus `had_error` and
`error_code`. Clients can render a table without round-tripping `/history`
per row.

```bash
ark cron history <agent> <cron-id> [--limit N]
ark show <session-id>
```

`ark show` pretty-prints any session — cron, heartbeat, or conversational —
collapsing turns and surfacing `RunError` rows + token-usage metrics inline.

`sessions.cron_id` is populated only for sessions created by the scheduler
firing that cron. Historical sessions (pre-migration) keep a null
`cron_id` and won't surface in the new history endpoint.

## Heartbeat and cron sessions

When a heartbeat fires or a cron expression matches, the scheduler creates
a fresh session of kind `heartbeat` or `cron` and runs the same turn loop a
conversational session uses. The starting prompt comes from
`<ARK_HOME>/agents/<name>/heartbeat_prompt.md` (heartbeats) or the cron
entry's `prompt` column (crons). Scheduled sessions can post to
conversational sessions via `post_to_session` to surface results to humans.

Adding per-session context to a scheduled session is unusual but works —
the same REST endpoint accepts any session id regardless of kind.
