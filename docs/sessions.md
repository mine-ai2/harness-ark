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
Body (optional): {
  "context"?: "...",
  "project_id"?: "<uuid>",
  "metadata"?: { ... }               // opaque server-only JSON object
}
→ { "id": "<uuid>" }
→ { "id": "<uuid>", "tool_policy": { "builtins": [...] } }   // when metadata.tool_policy was given
```

Always creates a `conversational` session. If `context` is provided, it's
appended as the session's first `SessionContext` message — see
[Per-session context](#per-session-context) below. If `project_id` is
provided, the session is bound to that project — see
[projects.md § Binding a session to a project](projects.md#binding-a-session-to-a-project).
If `metadata` is provided, it's stored server-side and made available to
skills — see [Session metadata](#session-metadata) below. `metadata.tool_policy`
restricts the session's built-in tools — see [Tool policy](#tool-policy).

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
`ToolResult`, `UploadMessage`, `SharedFile`, `SessionContext`,
`CompactionSummary`, `ProjectAssignmentChanged`, `DateMarker`).
`UserText` data is `{text, mid_turn, client_message_id}` — the last is the
id the client sent with the `user_message` (null when it sent none), the
anchor [rewind](#rewind-a-session) and [fork](#fork-a-session) take.

### Delete a session

```
DELETE /agents/{name}/sessions/{sid}
→ { "ok": true }
```

Deletes the session row and (via cascade) all of its messages. Workspace
files survive — they're agent-scoped, not session-scoped. See
[files.md](files.md) for the file lifecycle nuance.

### Rewind a session

```
POST /agents/{name}/sessions/{sid}/rewind
Body: {
  "anchor": { ... },              // see "Anchors" below
  "require_latest"?: bool,        // refuse when a later turn exists
  "missing_ok"?: bool             // unknown anchor → found:false, not 422
}
→ 200 {
  "ok": true, "found": true,
  "removed": <rows deleted>, "kept": <rows kept after the cut>,
  "text": "<the opener's text>", "client_message_id": "<id>" | null,
  "cut_seq": <seq of the first row cut>
}
```

Forgets a turn: deletes its opener and every row after it, including later
turns, plus a `DateMarker` written directly before the opener (the next
turn writes its own). Rows after the cut that record state still true
outside the conversation — `UploadMessage`, `SessionContext`,
`ProjectAssignmentChanged` — stay, with their ids and order. The session's
loaded skills are reset. Publishes `{"type": "session_rewound",
session_id, agent_name, removed, cut_seq, client_message_id}` (not when
`found` is false). The usual client pattern for "retry": rewind the latest
turn with `require_latest`, then send the same text again as a new
`user_message`.

### Fork a session

```
POST /agents/{name}/sessions/{sid}/fork
Body (optional): {
  "anchor"?: { ... },                             // omit → copy everything
  "remap_client_message_ids"?: {"<old>": "<new>"}
}
→ 201 {
  "id": "<new session uuid>", "forked_from": "<sid>",
  "copied": <rows>, "first_id": <int> | null, "last_id": <int> | null,
  "through_seq": <source seq of the last copied turn row> | null
}
```

Creates a session for the same agent with the source's kind, project and
metadata, whose history is a copy of every row up to the end of the
anchored turn — the last row the turn itself wrote (assistant text, tool
calls/results, turn metrics, run errors, mid-turn input, shared files) —
plus every `SessionContext` written after that point (context is
timeless). Rows written between turns after the anchored turn (uploads,
date markers, compaction summaries, the next turn) are not copied. Copies
get new ids (`first_id`…`last_id`, so a client mirroring `/events` can
skip them), `seq` from 0, and the source's `created_at`. Workspace files
are shared, so copied upload rows still point at real files.
`remap_client_message_ids` renames the copied user rows' ids, for a client
that stores its own copy of the transcript under new ids.

### Anchors

Rewind and fork name a turn by its **opener** — the `UserText` that started
it (not mid-turn input). Exactly one form:

| Anchor | Matches |
|---|---|
| `{"client_message_id": "<id>"}` | the opener whose stored `client_message_id` is `<id>` (the latest, if repeated) |
| `{"message_id": <int>}` | the opener row with that global `messages.id` |
| `{"opener_from_end": <k>, "expect_text": "<text>"}` | the k-th opener counting back from the latest (0 = latest), whose text equals `<text>` (whitespace-trimmed) — for rows stored before the client sent ids |

Errors use `{"ok": false, "code", "message"}`:

| Status | `code` | When |
|---|---|---|
| 400 | `bad_anchor` | the anchor is missing or malformed |
| 400 | `bad_request` | the body is not an object (fork: bad `remap_client_message_ids`) |
| 404 | — (`detail`) | unknown agent or session |
| 409 | `turn_running` | rewind: any turn is running; fork: the anchored turn (or, with no anchor, any turn) is running |
| 409 | `not_latest` | rewind with `require_latest` and a later turn exists |
| 422 | `anchor_not_found` | no such opener (or the `message_id` is not a user message) |
| 422 | `anchor_mid_turn` | the anchor names mid-turn input, not a turn's opener |
| 422 | `anchor_mismatch` | `opener_from_end` lands on a turn with different text |

The read and the cut run in one `BEGIN IMMEDIATE` transaction with no
`await` inside, so they can't interleave with a turn writing to the same
connection. `GET /health` lists `rewind` and `fork` in `features`.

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
`context_window`, `compactions` (how many `CompactionSummary` rows the
session has — see [Compaction](#compaction)) and `compaction_summary_bytes`
(size of the latest summary folded into the system prompt, or `null`).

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
## Session metadata

A parallel channel to per-session context, but **server-only** — never
rendered into the system prompt, never in the LLM message list, never
surfaced by any read API. Set once at session creation via the
`metadata` field on `POST /agents/{name}/sessions`; available to skills
via `current_context().metadata`.

```
POST /agents/{name}/sessions
Body: { "metadata": { "callback_url": "...", "callback_secret": "..." } }
```

The value must be a JSON object (`400` otherwise). Skills read it as:

```python
from ark.tools import current_context

def my_tool():
    ctx = current_context()
    callback_url = ctx.metadata.get("callback_url")   # {} if none supplied
    ...
```

### Why it exists

`SessionContext` text ends up in the model-visible conversation, where a
prompt-injection attack — a hostile document, a compromised web page —
can trick the agent into leaking or misusing the text. That's fine for
persona/behavior nudges but disastrous for capability credentials.

Metadata is deliberately kept on the same unforgeable server-side channel
as `session_id`: the model can neither observe nor mutate it. Use it for
per-session capabilities the skill needs but the model must never see:

- Callback URL + secret pair for a client-side tool gateway
- Per-tenant API tokens the skill will pass to an upstream service
- User identity/permissions the skill will check before acting

### Guarantees

- **Not in the system prompt.** The prompt is built from persona,
  environment, project, and `SessionContext` — never from metadata.
- **Not in the message list.** Metadata never appears as a `UserText` or
  any other message kind sent to the provider.
- **Not surfaced by read APIs.** `GET /sessions`, `GET /sessions/{sid}`,
  `GET /agents/{name}/sessions/{sid}/history` all omit metadata. It
  exists only on the row and in `ToolContext.metadata` during a turn.
  The one exception is `tool_policy`, which `GET /sessions/{sid}` reports
  as enforced (see [Tool policy](#tool-policy)).
- **Immutable within a session.** Set at creation; no update endpoint in
  v1. Rotating a callback secret today means starting a new session.
  (`PATCH /sessions/{sid}/metadata` is a natural follow-on if needed.)
- **Read-only from skills.** `ctx.metadata` is a dict, but writes from a
  skill don't persist — this is by design: writable metadata would let
  the model indirectly influence the channel, defeating the purpose.

### Empty by default

`ctx.metadata` is `{}` when nothing was supplied. Skills that expect
specific keys should handle absence explicitly rather than relying on
the caller.

## Tool policy

The creator of a session can restrict which **built-in** tools it may use,
for the session's whole life. Meant for sessions that run without a person
approving each step and read content the user did not write (an email, a
web page): a prompt injection there must not reach `run_command`,
`fetch_url`, `write_file`, the schedule tools or another session.

```
POST /agents/{name}/sessions
Body: { "metadata": { "tool_policy": { "builtins": ["read_file", "list_files"] } } }
→ { "id": "<uuid>", "tool_policy": { "builtins": ["read_file", "list_files"] } }
```

`builtins` is the **complete** list of built-in tools the session may use.
An empty list means none. No `tool_policy` key means no policy: every
built-in, exactly as before.

**Validation.** `tool_policy` must be an object whose only key is
`builtins`, a list of built-in tool names. Anything else is a `400` whose
`detail` is a plain sentence — an unknown name is refused, never ignored,
so a typo cannot silently widen or narrow the session. The built-in names
(the 400 for an unknown one lists them): `read_file`, `write_file`,
`list_files`, `run_command`, `search_web`, `fetch_url`, `set_heartbeat`,
`add_cron`, `remove_cron`, `list_crons`, `list_my_sessions`,
`post_to_session`, `get_current_time`, `get_current_session_info`,
`get_project_info`, `list_projects`, `list_uploads`, `share_with_client`,
`view_media`, `list_skills`, `load_skill`.

**Enforcement.**

- A built-in that is not listed is **not offered** to the model and is
  **refused if called** anyway, with the tool error
  `` `run_command` is turned off for this session. ``
- Skill tools and MCP tools are not affected — those are the deployer's
  per-agent configuration. One exception: without `load_skill`, nothing
  further can be loaded in the session; only the agent's
  `always_loaded_skills` / `always_loaded_mcp_servers` are available.
- A built-in that is off stays off under its name: a skill tool with the
  same name does not replace it.
- The policy cannot be changed after creation. Session metadata is written
  once, at create; rewind, compaction, context and project changes do not
  touch it.
- **Fork** copies it: the new session has exactly the parent's policy (the
  fork response carries `tool_policy` too). There is no way to pass a
  different one.
- **Schedules inherit it.** A cron made with `add_cron`, or a heartbeat
  turned on with `set_heartbeat`, by a session that has a policy stores
  that policy, and every session the schedule starts is created under it —
  so the prompt a restricted session wrote never runs with more built-ins
  than that session had. Editing such a cron over REST
  (`PUT /agents/{name}/crons/{id}`) keeps the policy; delete and re-create
  it to lift it. Changing the heartbeat interval over REST keeps it;
  turning the heartbeat off clears it. `add_cron` / `set_heartbeat` from a
  session without a policy store none. `GET /agents/{name}/crons` and
  `GET /agents/{name}` show `tool_policy` on such a cron, and
  `heartbeat_tool_policy` on such a heartbeat.
- **`post_to_session`** from a session with a policy is refused unless the
  target session has a policy whose built-ins are all in the sender's own
  list. The injected text becomes an assistant turn in the target's
  history, so posting into a session that can do more would be a way
  around the policy.

**Acknowledgement.** A harness that does not know `tool_policy` stores the
key and ignores it. To tell the two apart:

- the create response carries `"tool_policy": {"builtins": [...]}` — the
  enforced list — when one was given;
- `GET /sessions/{sid}` carries the same field for such a session;
- `GET /health` lists `tool_policy` in `features`.

A client that needs the restriction should refuse to run the session when
the create response has no `tool_policy`.

**What it does not do.** The policy selects built-ins; it does not confine
the ones it allows. `read_file`, `list_files` and `view_media` read any path
the server's user can read (including `$ARK_HOME/config.json`, which holds
the bearer token and provider keys), `write_file` writes anywhere outside
other agents' workspaces, and `run_command` is a shell — a session allowed
`run_command` or `write_file` is not restricted in any real sense. A
session whose stored `tool_policy` is not well-formed (possible only for a
session created by an older harness, which stored metadata unchecked) gets
no built-in at all.

## Date markers

Long-running sessions tend to confuse the model about time. If a user
sends a message, then comes back 2 days later and sends another, the
model's sense of "today" and "yesterday" is still anchored to the
conversation's earlier turns, not the current wall-clock date.

Ark addresses this at two levels:

### Always-fresh date in the system prompt

The Environment stanza rebuilds per turn with the current date. When
the client includes `timezone` on their `user_message` frame, that
zone's local date is shown with UTC in parentheses:

```
- Today's date (America/Los_Angeles): 2026-10-05  (UTC: 2026-10-06).
  Your training data has a cutoff; treat this field as the ground
  truth for "today" and defer to `get_current_time` (returns UTC) when
  you need the exact wall-clock time.
```

With no client timezone (UTC default), the line is just
`Today's date (UTC): 2026-10-05`.

Correctness-level guarantee: the model always has the right date
visible, independent of history age.

### `DateMarker` injection

When a user turn starts and the calendar date (in the client's
timezone) differs from the previous `UserText`'s date (same zone), the
runtime inserts a `DateMarker` row into history **before** persisting
the new user message. The model sees a synthetic user turn via
`_rewrite_for_llm`:

> `[system notification: Time has passed since the last turn in this session. The current date is 2026-10-05 (America/Los_Angeles). The previous turn was on 2026-09-29 (6 days ago). Your prior sense of "today", "yesterday", or recent events may be stale — recalibrate accordingly.]`

The explicit "recalibrate" line is the behavioral nudge. A static date
line in the system prompt tends to be read as background; a synthetic
turn mid-conversation is louder.

### Timezone semantics

The timezone used for the date comparison is **client-supplied per
turn** via the `timezone` field on the `user_message` WS frame (IANA
zone name, e.g. `"America/Los_Angeles"`). The CLI auto-detects the
system's local zone and sends it on every turn.

Rationale: the timezone is a property of the client at the moment of
the turn, not of the agent server-side. A user on their phone in NYC
and their laptop in SF each get correct markers for their current
location without any server config.

- **Both ends of the comparison** use the current turn's zone — "from
  the client's current frame of reference, has the date changed?"
  Simple semantic that handles travel-between-turns cleanly.
- **Fallback**: absent, invalid, or non-string `timezone` → UTC
  (unchanged pre-feature behavior).
- **Persistence**: the `DateMarker` row records the TZ it was computed
  in, so `/history` and the `date_marker` wire frame expose it.
  Clients rendering divider UI can show "── Oct 5 (LA time) ──".

### Scope

- **Conversational sessions only.** Cron/heartbeat sessions have their
  own temporal framing baked into their session kind (they're always
  "right now").
- **Calendar-date granularity.** No elapsed-hours trigger — a short gap
  within the same local day doesn't fire a marker. Date-change is
  sharp, deterministic, and the right unit for the "I came back later"
  case.
- **Previous `UserText` row** is the comparison anchor, not the last
  message of any kind. Cron-fired `post_to_session` activity between
  user turns doesn't hide the "user came back" signal.

### What clients see

A real `DateMarker` row in `/history`:

```json
{
  "kind": "DateMarker",
  "data": {
    "from_date": "2026-09-29",
    "to_date": "2026-10-05",
    "elapsed_days": 6,
    "timezone": "America/Los_Angeles"
  }
}
```

Live `date_marker` WS frame on `/events`:

```json
{
  "type": "date_marker",
  "session_id": "...", "agent_name": "scribe",
  "from_date": "2026-09-29",
  "to_date": "2026-10-05",
  "elapsed_days": 6,
  "timezone": "America/Los_Angeles",
  "event_id": 2201
}
```

Rendering is the client's call. Common policies:

- **Hide entirely** — filter `kind === "DateMarker"` out of the chat view.
  Matches how clients typically handle other system markers.
- **Render as a subtle divider** — `── Oct 5, 2026 (6 days later) ──`
  between messages, using the structured fields (not the model-facing
  notification text, which never reaches the client).
- **Loud banner** — unusual, but possible for an "it's been a while"
  callout.

The model-facing "[system notification: …]" string exists only in the
message list sent to the provider. It's not persisted and not returned
by any read API.

### Sharp edges to know

1. **Backfill**: existing sessions have no markers in history. The first
   new turn in an old session may fire a marker with an elapsed_days of
   weeks or months. That's actually desirable — it tells the model about
   the gap.
2. **Compaction interaction**: the marker is a durable row. If
   compaction runs across one, the summarizer sees the synthetic
   notification in its input and should preserve the "last known date"
   context (default summarizer prompt preserves significant events).
3. **No elapsed-time trigger**. If a session stays idle for 20 hours
   within the same UTC date (common for US-timezone users spanning an
   evening break), no marker fires. If this becomes a problem in
   practice, an elapsed-time trigger can be added later as a separate
   option.
4. **Timezone**: the marker's `from_date`/`to_date` are in whatever
   zone the client supplied on the `user_message` frame (`timezone`
   field). Clients that render the divider can either use the stored
   date strings as-is or re-convert from the matching `UserText` row's
   `created_at` + their own current zone.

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
| `progress` | `phase`, `iteration`, `max_iterations`, `elapsed_ms`, `turn_elapsed_ms`, plus per phase: `activity`, `tool`, `reasoning_chars`, `text_chars`, `tool_args_chars`, `call_id`, `tool_index`, `tool_count`, `duration_ms`, `error`, `attempt` (unset fields omitted) | What a running turn is doing right now. See [Turn progress](#turn-progress). |
| `tool_call` | `id`, `name`, `input`, `truncated`? | Model invoked a tool. `truncated: true` (omitted otherwise) marks a call whose arguments were cut off by the output limit — it is answered with an error result, never executed. |
| `tool_result` | `id`, `output`, `error` | Tool returned |
| `turn_usage` | `input_tokens`, `output_tokens`, `model`, `context_window` | Per-turn token counts (`context_window` is null if unknown). See [Usage tracking](#usage-tracking) below. |
| `file_available` | `path`, `description`, `size` | Agent shared a file (see [files.md](files.md)) |
| `injected_message` | `from_session_id`, `text` | Another session injected a message via `post_to_session` |
| `user_message_injected` | `client_message_id`, `text` | A `user_message` sent while this session's turn was running was just added to the model's history (after a tool-results batch, before the next provider call). See [Mid-turn input](#mid-turn-input). |
| `error` | `code`, `message` | Classified failure. `code` is one of `context_too_long`, `rate_limit`, `auth`, `other`. The runtime persists the same error as a `RunError` message in history. |
| `compaction_started` | `reason`, `input_tokens`, `context_window`, `model` | Compaction is about to run (see [Compaction](#compaction)) |
| `compaction_completed` | `summary`, `reason` | Summary persisted; subsequent turns use it |
| `compaction_failed` | `code`, `message`, `reason` | Summarizer call errored |
| `compaction_skipped` | `reason`, `input_tokens`, `context_window` | Threshold crossed but compaction is disabled — warning-only, no action taken |
| `session_project_changed` | `from_project_id`, `from_project_name`, `to_project_id`, `to_project_name`, `changed_at` | A session's project binding changed (see [projects.md § Reassigning a session's project](projects.md#reassigning-a-sessions-project)) |
| `date_marker` | `from_date`, `to_date`, `elapsed_days` | A UTC-date boundary was crossed since the previous user turn — the "time has passed" cue (see [Date markers](#date-markers) below) |
| `done` | `stop_reason`, `iterations`, `max_iterations`, `stopped?`, `undelivered?` | Whole run-loop finished for that session, awaiting next user input. On classified errors (including a [turn token budget](#turn-token-budget) breach), `stop_reason` is `"error:<code>"`; after `stop`, `stopped: true` and `stop_reason: "stopped"`; when the tool loop hit its ceiling, `stop_reason` is `"max_iterations"`. `iterations` is the number of provider calls the turn made and `max_iterations` the ceiling it ran under (so `iterations == max_iterations` on a capped turn). `undelivered` (omitted when empty) lists mid-turn messages that never reached the model: `[{"client_message_id", "text"}]`. |

Every event also carries `session_id` and (except for the broad "error" case
where the session couldn't be identified) `agent_name`.

### Turn progress

While a turn runs, Ark sends ephemeral `progress` frames so a client can say
what the agent is doing instead of showing a bare spinner (advertised as the
`progress` feature on `GET /health`). They are never persisted and never
replayed by catch-up; a client that misses one simply waits for the next.

| `phase` | When | Extra fields |
|---|---|---|
| `model_start` | A provider call begins (step `iteration` of `max_iterations`). On a throttled/unavailable provider the retry is announced before the back-off wait, with `attempt` (1, 2, …). | `attempt`? |
| `model_tick` | The provider call is still running: at most every 2 s while output arrives, and every 5 s when nothing arrives. | `activity`, `tool`?, `reasoning_chars`, `text_chars`, `tool_args_chars` |
| `tool_start` | A tool begins. | `tool`, `call_id`, `tool_index`, `tool_count` |
| `tool_tick` | The tool is still running (every 5 s). | same as `tool_start` |
| `tool_end` | The tool returned. | same as `tool_start`, plus `duration_ms`, `error` |

`activity` is what the model is producing: `waiting` (no output yet),
`thinking` (reasoning — counted, never surfaced as text), `writing` (reply
text), or `tool_call` (writing a tool call's arguments; `tool` names the
tool as soon as the model has written its name). The `*_chars` counters are
cumulative for the current provider call. `elapsed_ms` is time in the
current phase (this provider call, this tool); `turn_elapsed_ms` is time
since the turn started.

On OpenAI-compatible providers, reasoning (`delta.reasoning` /
`delta.reasoning_content`) and tool-call arguments still being written are
reported only through these counters: they do not count as streamed output,
so a provider failure after reasoning alone is still retried.

### Event ids

Events that correspond to a **persisted `messages` row** carry an
`event_id` field on the wire — the same integer `messages.id` that
`GET /events` returns for the row in catch-up.

Purpose: lets clients maintain a **durable cursor** that advances from
the live WS AND catch-up REST uniformly. On reconnect, a client fetches
`GET /events?since_id=<last_seen_event_id>` and skips whatever it already
saw via the live stream — no time-window text-hash dedupe required.

| Wire event | Persisted? | `event_id` |
|---|---|---|
| `assistant_delta` | No (streamed segments — final `AssistantText` at turn end) | No |
| `assistant_message` | Yes (`AssistantText`) | **Yes** (when the turn produced text) |
| `thinking` | No | No |
| `progress` | No (liveness) | No |
| `tool_call` | Yes (`ToolCall`) but persisted at TurnEnd, after this frame ships | **No** — see note below |
| `tool_result` | Yes (`ToolResult`) | **Yes** |
| `turn_usage` | Yes (`TurnMetrics`) | **Yes** |
| `error` | Yes (`RunError` — includes the outer-catch escape path) | **Yes** |
| `compaction_started` / `_failed` / `_skipped` | No (lifecycle markers) | No |
| `compaction_completed` | Yes (`CompactionSummary`) | **Yes** |
| `session_project_changed` | Yes (`ProjectAssignmentChanged`) | **Yes** |
| `date_marker` | Yes (`DateMarker`) | **Yes** |
| `injected_message` | Yes (`AssistantText` in target session) | **Yes** |
| `file_available` | Yes (`SharedFile`) | **Yes** |
| `workspace_file_changed` / `project_file_changed` | No (external FS events) | No |
| `done` | No (per-run terminator) | No |

**Client contract**: `event_id` absent → don't advance cursor. `event_id`
present → cursor := max(cursor, event_id). On reconnect,
`GET /events?since_id=cursor` picks up everything the live socket
missed, with no duplication of what the live socket already delivered.

**About `tool_call`**: the `ToolCall` row is persisted at the end of the
assistant turn (with `AssistantText`), not at the moment the streaming
frame is yielded. Adding `event_id` there would require reordering the
DB `seq` in a way that changes what the provider sees on subsequent
turns (Anthropic in particular expects assistant text before tool_use in
each block). Clients that want to reference a specific tool call by
persisted-row id can consume the corresponding `tool_result` frame's
`event_id` and read the paired `ToolCall` row from `/history`, or rely
on the tool-call correlation id in the frame's `id` field for live-only
matching.

**About the outer-catch `error` path**: if something escapes
`run_user_turn` entirely (a programming error, a broker failure, etc.),
the runtime now persists a `RunError` row for it too — same shape as
in-turn errors — so those `error` frames carry `event_id`. If the DB
write itself fails (unlikely but possible), the frame goes out without
`event_id` as a best-effort fallback.

**About wire naming**: the field is `event_id` (not `id`) to avoid
colliding with `tool_call.id` / `tool_result.id`, which are the
tool-call correlation ids for pairing request→response frames — a
different identifier space.

### Client → server commands

| Command | Required fields | Effect |
|---|---|---|
| `user_message` | `session_id`, `text`, optional `client_message_id` (string — stored on the `UserText`, see [Anchors](#anchors)), optional `timezone` (IANA zone, e.g. `"America/Los_Angeles"`), optional `speed` (e.g. `"fast"`) | No turn running → start a new turn in that session. Multiple sessions can have turns running concurrently — events stream back tagged with their `session_id`. A turn already running for the session → the message is queued INTO that turn ([Mid-turn input](#mid-turn-input)); a session never has two concurrent turns from this command. If `timezone` is included, the server uses it for the [Date markers](#date-markers) comparison and the Environment stanza's "today's date" line (otherwise UTC). Invalid or non-string → silent fallback to UTC. If `speed` is included, see [Speed hints](#speed-hints) — it's a per-turn, provider-specific routing nudge, strictly a hint. `timezone`/`speed` are ignored on a message queued into a running turn. |
| `stop` | `session_id` | Cancel the in-flight turn for that session. Fire-and-forget: the cancellation lands as a terminal `done {"stopped": true, "stop_reason": "stopped"}` on the events stream (with `undelivered` for queued mid-turn input). Silent no-op when no turn is running. Also terminates any in-flight `run_command` process group (SIGTERM immediately, SIGKILL after a 5s grace) so long-running shell commands don't outlive the cancel. |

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

**Automatic compaction.** When a session's fill approaches the model's
window, Ark summarizes prior conversation into a `CompactionSummary`
message and folds that summary into the system prompt from that point
forward, hiding the older turns from the LLM (but keeping them in
history for audit and client rendering). See [Compaction](#compaction)
below. If compaction is disabled or its summarizer call fails, the
underlying `context_too_long` error surfaces as before and the recovery
recipe (start a new session) still applies.

## Error tracking

Errors are caught inside `run_user_turn` — either classified provider
exceptions or a budget breach raised by the runtime itself — persisted as
a `RunError` message, and surfaced over the WS as an `error` event:

| Code | Triggered by |
|---|---|
| `context_too_long` | "context length exceeded" / "prompt is too long" / "input is too long" from any provider |
| `rate_limit` | 429s, "rate limit" in the message, or a `RateLimit*` exception type |
| `auth` | 401s, "authentication" / "invalid api key" in the message, or `Authentication*` exception types |
| `bad_request` | 400s / `BadRequest*` exception types — the provider rejected what we sent; retrying identical input cannot help |
| `upstream_unavailable` | The provider or the path to it failed: 5xx, connection errors, read timeouts (`providers.<name>.read_timeout_seconds`), OpenRouter's "Upstream idle timeout exceeded" / "Provider returned error" (never for a 4xx) |
| `token_budget_exceeded` | Cumulative input+output tokens across this turn's iterations exceeded the effective budget. See [Turn token budget](#turn-token-budget) below. |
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

**Error message enrichment.** For every classified code, the `message`
field carries the exception's class name and — when the SDK exposes them
— a status code and request id. So a bare provider 5xx that would
otherwise surface as just `"Internal Server Error"` becomes something
like `"InternalServerError [status=500]: Internal Server Error
(request_id=req_abc123)"`. This is done via duck-typed attribute lookup
(`status_code`, `request_id`, `response.headers['x-request-id']`), no
SDK imports — works uniformly across Anthropic, OpenAI, OpenRouter, and
Google. Full tracebacks are also logged to stderr on every classified
error so `docker compose logs ark | grep <session-id>` gives operators
the whole stack even when the wire message is thin.

## Turn token budget

Every turn has a cumulative token budget — input+output summed across the
iterations of the model→tools loop. When the budget is exceeded (checked
between iterations, so at least one iteration always runs), the turn
terminates with `error:token_budget_exceeded`.

On this fork the budget runs **alongside** the configurable tool-loop
ceiling (`agents.<name>.max_iterations`, mine-capstone#1423): whichever
trips first ends the turn. The ceiling ends it cleanly with
`stop_reason: "max_iterations"`; the budget is the backstop for a runaway
with a very large context. Because `input_tokens` is the TOTAL prompt
(cache reads included), set `max_turn_tokens` high enough for your
ceiling × typical context — at 50k context per call the 500k default ends
a turn around call 10.

**Precedence** (highest wins):

1. Explicit `max_tokens` arg to `run_user_turn` / `run_and_publish` — the
   scheduler passes `crons.max_tokens` here.
2. `AgentConfig.max_turn_tokens` — per-agent override in config.
3. `runtime.DEFAULT_TURN_TOKEN_BUDGET` — currently `500_000`. Generous by
   design — ordinary turns run 5–25k total.

**Metric**: cumulative `input_tokens + output_tokens` from every
`TurnMetrics` row written during this turn. Compaction's summarizer call
does NOT emit `TurnMetrics` and is not counted toward the budget.

**Config**:

```json
"agents": {
  "scribe": {
    ...
    "max_turn_tokens": 2000000
  }
}
```

Positive integer or omit for the default. Per-cron override lives on the
cron row itself — see [projects.md § Cron entries can be bound to a project](projects.md#cron-entries-can-be-bound-to-a-project).

## Per-response output cap

Separate from the turn budget above: `max_output_tokens` on `AgentConfig`
sets the per-response cap the runtime passes to `provider.stream_turn(...)`
on every call — the SDK's `max_tokens` kwarg. Falls back to **4096** when
unset (matching every provider adapter's def-time default).

```json
"agents": {
  "scribe": {
    ...
    "max_output_tokens": 16000
  }
}
```

**What it caps**: how much a single response from the model can be. A
turn that runs 10 iterations of the model→tools loop can produce
`10 × max_output_tokens` of output; this only bounds each iteration
individually.

**When to raise it**: agents that legitimately produce long single
responses — drafting a document, writing a large code block, producing a
detailed plan. The 4096 default truncates all of these mid-sentence with
no client-visible warning beyond `stop_reason: "max_tokens"` on `done`.

**When you can't set it to zero**: Anthropic requires `max_tokens` on
every API call, so there is no "uncapped" option. OpenAI and Gemini
would allow it, but Ark doesn't expose that variant today.

**Truncation behavior**: when the model hits the cap mid-generation, the
partial output is persisted, the run loop terminates naturally, and the
client sees `done` with `stop_reason: "max_tokens"`. No `RunError`.
Clients that want to make truncation visible can special-case that
`stop_reason` in their UI.

## Speed hints

Clients can suggest a response "speed" per turn via the optional `speed`
field on the `user_message` WS frame:

```json
{"type": "user_message", "session_id": "...", "text": "quick lookup?", "speed": "fast"}
```

The hint is strictly a **hint, not a contract**. It names a knob
("fast"); whether anything happens depends on the agent's provider:

- **OpenRouter** — built-in `fast → preferred_max_latency: {p50: 1.0}`. A
  **soft** threshold: OpenRouter pre-filters the provider pool to those
  whose rolling p50 TTFT sits under 1s, then its default router (which
  itself already weighs TTFT) picks from what's left. Fallbacks still
  work if nothing qualifies. We deliberately don't set `sort: "latency"`
  here — that opts out of the smart default router and in practice
  regresses TTFT by picking providers with worse p90/p99 behavior. See
  [OpenRouter: provider routing](https://openrouter.ai/docs/features/provider-routing).
- **Anthropic / OpenAI / Gemini direct** — no built-in. The hint is a
  silent no-op. "Fast" never means "switch to a smaller/cheaper model"
  — that would change behavior, not just speed.

Not sent, empty, or unknown value → nothing is applied; the turn runs
with default routing.

### Per-agent overrides (`speed_hints`)

Each agent can override, extend, or disable hints on
`AgentConfig.speed_hints`:

```json
"agents": {
  "scribe": {
    ...
    "speed_hints": {
      "fast":  { "provider_sort": "throughput" },
      "cheap": null
    }
  }
}
```

Resolution:

- **Missing key** → provider-type's built-in default (if any).
- **Object value** → overrides the baseline for this hint (keys depend
  on provider — OpenRouter understands `provider_sort`
  (`"latency" | "throughput" | "price"`) and
  `preferred_max_latency_p50` (float seconds); both translate to
  OpenRouter's `provider` extension and may be combined).
- **`null`** → explicitly disables the baseline. Different from "missing"
  — missing keeps the default, `null` makes the hint a no-op on this agent.

The merged (effective) map is visible via `GET /agents/{name}` under
`speed_hints`, and printed by `ark agents <name>`.

### CLI

In `ark chat`, prefix a message with `/fast` to send that one turn with
`speed: "fast"`, or type `/fast` alone to arm the next send:

```
you> /fast what's the capital of Belgium?    # one-shot
you> /fast                                     # [/fast: armed for next send]
you[fast]> ...                                 # next line goes out with speed=fast
you>                                           # cleared after send
```

The hint is never sticky across turns — once a send goes out, the next
prompt is back to default. This keeps "fast quietly rode along five turns
I didn't ask about" from happening.

### Audit trail

The hint itself is not persisted in history. The provider adapter
applies its chosen options at request time, and `TurnMetrics` records
the actual model string used plus two wall-clock timings — `ttft_ms`
(time-to-first-token) and `duration_ms` (total stream duration) — so
you can tell whether a `fast` turn actually came back faster than a
default one on the same model. Both are also surfaced live on the
`turn_usage` WS event per model→tools loop iteration.

## Multi-modal input

Phase 1 ships inbound image support via a built-in tool. The agent sees
images only when it explicitly chooses to — this is tool-centric
(symmetric with `read_file` for text), not upload-centric (no automatic
"here's everything the user has shown you" attached per turn).

### The `view_media` tool

```python
view_media(path: str)
```

Loads a file from disk and attaches it to the current tool call's result.
On the next iteration, the model perceives the image through its
provider's native multimodal content block. Returns a short text
acknowledgment of what was attached (size, mime). The model doesn't
see raw bytes — the perception happens outside the LM, in the
provider's vision pipeline.

**Supported types in v1**: images only — PNG, JPEG, WebP, GIF. PDF /
audio / video coming in later phases. Unsupported mime types return a
`ToolError` with the capability horizon.

**File location**: anywhere the agent can read — typically `uploads/`
(where client-uploaded files land) or the agent's own workspace output
dirs (where it saved something earlier). Both absolute and
workspace-relative paths work.

### How it flows end-to-end

1. User uploads `mockup.png` via `POST /uploads/mockup.png`. An
   `UploadMessage` row lands in history naming the file (same as
   today).
2. The agent reads its message list, notices the upload, decides to
   look. Calls `view_media("uploads/mockup.png")`.
3. The tool validates the file exists, detects the mime, registers the
   attachment on `current_context().pending_attachments`, returns a
   text ack.
4. The runtime drains the attachment list after the tool returns and
   folds it into the `ToolResult` row's `attachments` field (persisted
   alongside the row's text output).
5. On the next model iteration, the provider adapter translates the
   `ToolResult`-with-attachment into the provider's native shape:
   - **Anthropic**: `tool_result` content array with mixed text + image blocks.
   - **OpenAI / OpenRouter**: tool_result (text) followed by a user message with `image_url` blocks (data: URL, no transient hosting).
   - **Gemini**: `FunctionResponse` followed by a user `Content` with `inline_data` parts.
6. Model perceives the image via its vision tower and reasons about
   what it sees. Normal `assistant_message` follows.

### Why tool-centric

- **Lazy / token-efficient**: user uploads 10 screenshots to show
  different app states, agent only looks at the 2 relevant to its task.
  The other 8 never consume vision tokens.
- **Agent-controlled**: no runtime magic about "attach any upload since
  the last turn" with its edge cases.
- **Compacts naturally**: image-carrying `ToolResult` rows compact the
  same way text ones do — the summarizer sees the text ack ("attached
  mockup.png"), the image bytes drop. No special compaction policy for
  images.
- **One mechanism for three use cases**: user uploads + agent exploring
  workspace + MCP-returned images (coming in later phases) all flow
  through the same `ToolResult.attachments` pipeline.

### Dynamic capability — no table, no catalog fetch

Ark doesn't maintain a model-capability matrix. If the agent calls
`view_media` on a model that can't process images (text-only model),
the provider rejects the next call with its own error message
(something like *"this model doesn't accept image inputs"*), surfaced
to the agent as a normal provider error. Agent learns + recovers. No
upfront validation, no stale hardcoded tables, no catalog syncing.

### Why not a format-specific tool (`view_image`, `view_pdf`, …)?

Single tool keeps the manifest smaller, the agent's mental model
simpler, and future format additions zero-churn — adding PDF support
in Phase 2 is a server-side `_SUPPORTED_MEDIA_MIMES_V1` extension plus
adapter translation; the tool API doesn't change.

The tool's docstring tells the agent what's currently supported and
what to do when the model can't process the type ("don't retry with
the same media; find a text-based alternative").

### What's NOT in Phase 1

- **PDFs** (Phase 2) — Anthropic + Gemini have native support, OpenAI needs conversion first.
- **Audio** (Phase 3) — OpenAI + Gemini have native support, Anthropic doesn't.
- **Video** (Phase 4) — Gemini only.
- **Model-generated media outbound** (separate phase) — e.g., Gemini
  2.5 image generation inline in response streams. Needs new message
  types + wire events + per-adapter stream parsing.
- **MCP-returned images** (follow-on) — the MCP integration currently
  drops image content from tool results. Once Phase 1 is proven, the
  MCP tool-result path piggybacks on the same `ToolResult.attachments`
  mechanism.

## Compaction

When a session grows large, Ark automatically summarizes prior turns into a
`CompactionSummary` message and folds that summary into the system prompt.
Subsequent turns see:

```
<agent persona / environment / session context / project framing>
+ "Prior conversation (summarized): <summary text>"
+ conversation turns since the compaction
```

The pre-compaction turns stay in history — `GET /history` returns them and
clients can render them as a collapsed-by-default region below the summary
divider. But the LLM sees only the summary + fresh turns. Every compaction
is one durable message row; multiple compactions accumulate as an audit
trail of what got dropped and when.

### Triggers

| Trigger | When | `reason` value |
|---|---|---|
| **Proactive** | At turn start, if last observed `TurnMetrics.input_tokens` ≥ `compaction_threshold × context_window` | `auto:threshold(<tokens>/<window>)` |
| **Reactive** | On `context_too_long` at the first iteration of a turn (retries the same turn once with the compacted history) | `reactive:context_too_long` |
| **Client-invoked (server-generated)** | `POST /agents/{name}/sessions/{sid}/compact` with empty body — server runs the summarizer | `client-invoked` |
| **Client-invoked (client-supplied)** | Same endpoint with `{"summary": "..."}` — text is used verbatim, no LLM call | `client-supplied` |

Reactive only runs at the start of a turn — mid-tool-loop failures fall
through to the normal error path (compacting across an unmatched
`ToolCall`/`ToolResult` boundary would confuse the retry).

Compaction attempts at most once per turn. If reactive compaction succeeds
but the retry itself hits `context_too_long` again, the session fails with
`error:context_too_long` (existing recovery: start a new session).

### Config

Per-agent, both optional (defaults shown):

```json
"agents": {
  "scribe": {
    ...
    "compaction_enabled": true,
    "compaction_threshold": 0.85
  }
}
```

Threshold is a fraction strictly between 0 and 1. Setting
`compaction_enabled: false` keeps the old "just fail with `context_too_long`"
behavior for the automatic triggers; when the threshold would trigger under
that setting, a `compaction_skipped` event fires so clients can warn the
user. **The manual endpoint (`POST .../compact`) runs regardless of this
flag** — the client is explicitly asking.

### Manual compaction

```
POST /agents/{name}/sessions/{sid}/compact
Body: {}                            # server generates the summary
      { "summary": "..." }          # supplied text, no LLM call
Response (200): { "ok": true, "summary": "<text>", "reason": "client-invoked" | "client-supplied" }
Response (502): { "ok": false, "code": "<classified>", "message": "..." }
                — summarizer call failed; no CompactionSummary row was written
```

Guards:

- `404` if the agent or session doesn't exist.
- `409` if the session is mid-tool-loop (any `ToolCall` without a matching
  `ToolResult`) — compacting across that boundary would leave the retry
  seeing a `ToolResult` referencing a call id it can no longer see.
- `400` if a `summary` field is provided but empty or non-string.

Fires the same lifecycle events on `/events` as automatic compactions, so
any connected WS client sees the work happening.

CLI slash command mid-chat:

```
you> /compact                             # server-generated
you> /compact set: <your summary text>    # supplied
```

### Events

Every compaction attempt emits a lifecycle event pair on `/events`:

| Event | Fields | When |
|---|---|---|
| `compaction_started` | `reason`, `input_tokens`, `context_window`, `model` | About to run the summarizer |
| `compaction_completed` | `summary`, `reason` | Summary persisted; subsequent turns will use it |
| `compaction_failed` | `code`, `message`, `reason` | Summarizer call errored — the turn either continues uncompacted (proactive) or falls to `context_too_long` (reactive) |
| `compaction_skipped` | `reason`, `input_tokens`, `context_window` | Threshold crossed but `compaction_enabled: false` — a warning signal, no action taken |

Clients can render "Compacting session… (context was 87% full)" between
`compaction_started` and `compaction_completed`, and show the resulting
summary alongside the visual divider in the transcript.

### What the summarizer preserves

The default summarizer prompt asks the model (the session's own model —
same provider, same context) to preserve names, facts, decisions, files
referenced by path, code discussed or written, commitments made to the
user, open questions, and significant tool results. It's told to omit
persona/environment (those are provided separately) and to be complete
over concise.

If a prior `CompactionSummary` exists, its text is passed to the new
summarizer as background so information isn't lost across successive
compactions.

### Sharp edges

- **The summarizer's judgment is load-bearing.** A bad summary drops
  something the user cared about. Older summaries stay in history as an
  audit trail; a future "restore" flow could rewind past them.
- **Cost.** One extra provider call per compaction, using the session's
  own model. Later versions may allow a cheaper `compaction_model`
  override.
- **Guard floors.** Compaction skips when fewer than 6 messages have
  accumulated since the last summary — no point summarizing a handful of
  turns.
- **First turn.** With no `TurnMetrics` observed yet, the proactive check
  has no denominator; it skips.
- **Post-compaction fill unknown.** Immediately after a compaction, the
  last `TurnMetrics` still shows the pre-compaction count. The proactive
  check detects this and skips until the next turn's fresh metrics land.

## Cross-session messaging

An agent can inject a message into another of its own sessions via the
built-in `post_to_session` tool. The receiving session records the message
in history and pushes a `file_available`-style `injected_message` event to
any connected WS clients. A session with a [tool policy](#tool-policy) can
post only into a session that can do no more than it can. See [design/design.md §8](../design/design.md) for
the rationale; the implementation lives in [ark/broker.py](../ark/broker.py)
and the `post_to_session` tool in [ark/tools.py](../ark/tools.py).

## Advisory model/effort overrides

Three session-create metadata keys get runtime meaning (everything else in
`metadata` stays opaque, surfaced to skills only — apart from
[`tool_policy`](#tool-policy), which is enforced rather than advisory):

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
project_id, cron_id, cron_prompt?, tool_policy?}` (`tool_policy` only for a
session that has a [tool policy](#tool-policy)). `cron_prompt` is present only when the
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

**Cron entries can also carry a `project_id`**, in which case each fire
creates a session already bound to that project (system prompt gets the
project stanza from turn 1, uploads land in the project's dir). See
[projects.md § Cron entries can be bound to a project](projects.md#cron-entries-can-be-bound-to-a-project).
