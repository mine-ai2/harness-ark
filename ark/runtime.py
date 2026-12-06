"""Session runtime: persistence, turn loop, tool dispatch."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import AsyncIterator

from dataclasses import asdict, is_dataclass

from . import broker, models, paths, projects, tools
from .config import AgentConfig, Config
from .provider import AnthropicProvider, Provider
from .types import (
    AssistantText,
    AssistantTurnEnd,
    Message,
    Project,
    RunEnd,
    RunError,
    RunErrorEvent,
    RuntimeEvent,
    SharedFile,
    SessionContext,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolCallEvent,
    ToolResult,
    ToolResultEvent,
    TurnMetrics,
    TurnUsageEvent,
    UserMessageInjected,
    UserText,
    message_from_row,
    message_to_row,
)


# ---------------------------------------------------------------------------
# Provider construction
# ---------------------------------------------------------------------------


def make_provider(
    provider_type: str,
    *,
    api_key: str,
    base_url: str | None = None,
    read_timeout_seconds: float | None = None,
) -> Provider:
    """`read_timeout_seconds` (providers.<name>.read_timeout_seconds, default
    120) reaches the OpenAI-compatible clients; the Anthropic and Google
    adapters keep their SDK defaults."""
    if provider_type == "anthropic":
        return AnthropicProvider(api_key=api_key, base_url=base_url)
    if provider_type == "openai":
        from .provider import OpenAIProvider

        return OpenAIProvider(
            api_key=api_key, base_url=base_url,
            read_timeout_seconds=read_timeout_seconds,
        )
    if provider_type == "openrouter":
        from .provider import OpenRouterProvider

        return OpenRouterProvider(
            api_key=api_key, base_url=base_url,
            read_timeout_seconds=read_timeout_seconds,
        )
    if provider_type == "google":
        from .provider import GoogleProvider

        return GoogleProvider(api_key=api_key, base_url=base_url)
    raise ValueError(f"unsupported provider_type: {provider_type}")


# ---------------------------------------------------------------------------
# Per-session in-memory state (e.g. loaded skills)
# ---------------------------------------------------------------------------


_session_loaded_skills: dict[str, set[str]] = {}


def loaded_skills(session_id: str) -> set[str]:
    return _session_loaded_skills.setdefault(session_id, set())


def reset_session_state(session_id: str) -> None:
    _session_loaded_skills.pop(session_id, None)


# ---------------------------------------------------------------------------
# Session persistence
# ---------------------------------------------------------------------------


def now_ms() -> int:
    return int(time.time() * 1000)


def create_session(
    conn: sqlite3.Connection,
    agent_name: str,
    kind: str = "conversational",
    project_id: str | None = None,
    cron_id: str | None = None,
    metadata: dict | None = None,
) -> str:
    sid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO sessions(id, agent_name, kind, created_at, project_id, cron_id, "
        "metadata_json) VALUES (?,?,?,?,?,?,?)",
        (
            sid,
            agent_name,
            kind,
            now_ms(),
            project_id,
            cron_id,
            json.dumps(metadata) if metadata else None,
        ),
    )
    return sid


def session_metadata(conn: sqlite3.Connection, session_id: str) -> dict:
    """Client-supplied session metadata ({} when none). Server-side only:
    surfaced to skills via ToolContext, never to the model."""

    row = conn.execute(
        "SELECT metadata_json FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None or not row["metadata_json"]:
        return {}
    try:
        data = json.loads(row["metadata_json"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def session_project(conn: sqlite3.Connection, session_id: str) -> Project | None:
    """Return the Project bound to a session, or None if the session is
    project-less (or the project has been deleted)."""

    row = conn.execute(
        "SELECT project_id FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None or row["project_id"] is None:
        return None
    p = projects.get(conn, row["project_id"])
    if p is None or p.deleted_at is not None:
        return None
    return p


def list_sessions(
    conn: sqlite3.Connection,
    agent_name: str,
    *,
    kind: str | None = None,
    limit: int = 50,
) -> list[dict]:
    sql = "SELECT id, agent_name, kind, created_at, ended_at FROM sessions WHERE agent_name = ?"
    params: list = [agent_name]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def session_exists(conn: sqlite3.Connection, session_id: str, agent_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sessions WHERE id = ? AND agent_name = ?",
        (session_id, agent_name),
    ).fetchone()
    return row is not None


def delete_session(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    reset_session_state(session_id)


def load_history(conn: sqlite3.Connection, session_id: str) -> list[Message]:
    rows = conn.execute(
        "SELECT role, content_json FROM messages WHERE session_id = ? ORDER BY seq",
        (session_id,),
    ).fetchall()
    return [message_from_row(r["role"], json.loads(r["content_json"])) for r in rows]


def append_message(conn: sqlite3.Connection, session_id: str, msg: Message) -> None:
    role, content = message_to_row(msg)
    next_seq = conn.execute(
        "SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE session_id = ?",
        (session_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO messages(session_id, seq, role, content_json, created_at) "
        "VALUES (?,?,?,?,?)",
        (session_id, next_seq, role, json.dumps(content), now_ms()),
    )


# ---------------------------------------------------------------------------
# Agent helpers
# ---------------------------------------------------------------------------


def system_prompt(
    agent: AgentConfig,
    contexts: list[SessionContext] | None = None,
    project: Project | None = None,
) -> str:
    """Build the system prompt.

    Layers (top to bottom):
      1. The user's `session_context.md` — agent identity / persona
      2. The Environment stanza — runtime facts (workspace path, available
         file/shell/upload helpers)
      3. Project framing — only when this session is bound to a project
      4. Any client-supplied SessionContext messages, concatenated in order
    """

    ctx_path = paths.agent_dir(agent.name) / "session_context.md"
    body = (
        ctx_path.read_text()
        if ctx_path.exists()
        else f"You are {agent.name}, an agent in the Ark harness."
    )
    env = (
        "\n\n---\n"
        "Environment (managed by the Ark harness, do not invent paths):\n"
        f"- Your name: {agent.name}\n"
        f"- Your workspace directory: {agent.workspace}\n"
        "- File and shell tools (read_file, write_file, list_files, run_command) "
        "operate on real paths on this server. The current working directory for "
        "each tool call is your workspace above. When in doubt about where a file "
        "lives, call list_files first instead of guessing.\n"
        "- Files the user attaches arrive in `uploads/` (relative to your workspace, "
        "or to the project root if this session is in a project — see below). "
        "Newer uploads of the same name are auto-suffixed (e.g. `report-2.pdf`). "
        "Use `list_uploads` to see what's available, newest first.\n"
        "- To hand a file back to the user, write it anywhere in your workspace "
        "and then call `share_with_client(path)`. The user's client will be "
        "notified and given a download link.\n"
    )
    out = body + env
    if project is not None:
        proj = (
            "\n\n---\n"
            "Project (this session):\n"
            f"- Name: {project.name}\n"
            f"- Root: {project.root}\n"
        )
        if project.description:
            proj += f"- Description: {project.description}\n"
        if project.project_context.strip():
            proj += "\n" + project.project_context.strip() + "\n"
        proj += (
            "\nAll file operations should target paths under the project root above "
            "unless explicitly asked to modify your workspace. The project is where "
            "the user can see and edit your work; your workspace is private scratch "
            "space. Uploads in this session land in `<project_root>/uploads/`.\n"
        )
        out += proj
    if contexts:
        # Named-block dedupe (mine-capstone#697): a NAMED block renders the
        # text of its LAST occurrence at the position of its FIRST, so a
        # refreshed block (focus object, mode note) replaces itself instead
        # of growing the prompt. Unnamed blocks stay additive in order.
        latest: dict[str, str] = {}
        for c in contexts:
            if c.name and c.text.strip():
                latest[c.name] = c.text
        seen: set[str] = set()
        parts: list[str] = []
        for c in contexts:
            if not c.text.strip():
                continue
            if c.name:
                if c.name in seen:
                    continue
                seen.add(c.name)
                parts.append(latest[c.name])
            else:
                parts.append(c.text)
        joined = "\n\n".join(parts)
        if joined:
            out += (
                "\n\n---\n"
                "Session context (provided by the client for this session — "
                "additive, do not override the agent context above):\n"
                + joined
                + "\n"
            )
    return out


def append_context(
    conn: sqlite3.Connection,
    session_id: str,
    text: str,
    name: str | None = None,
) -> tuple[int, bool]:
    """Append a SessionContext message to a session.

    Returns ``(total, replaced)`` — ``replaced`` is True when ``name`` is
    given and a block of that name already existed (the prompt-build dedupe
    in :func:`system_prompt` will render this text in the old position).
    Rows are append-only; nothing is mutated."""

    replaced = False
    if name:
        row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? "
            "AND role = 'session_context' "
            "AND json_extract(content_json, '$.name') = ?",
            (session_id, name),
        ).fetchone()
        replaced = bool(row and row[0])
    append_message(conn, session_id, SessionContext(text=text, name=name))
    total = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'session_context'",
        (session_id,),
    ).fetchone()[0]
    return total, replaced


def split_tool_images(output: str) -> "tuple[str, list[dict[str, str]] | None]":
    """Pop the in-band ``__ark_images__`` attachment a skill may embed in a
    JSON tool result (the mineai_tools image protocol) — the images ride the
    ToolResult as first-class content blocks, never as base64 text the model
    would read as prose. Anything unparseable passes through untouched."""
    if '"__ark_images__"' not in output:
        return output, None
    import json as _json

    try:
        body = _json.loads(output)
    except ValueError:
        return output, None
    if not isinstance(body, dict):
        return output, None
    raw = body.pop("__ark_images__", None)
    images = [
        {"media_type": str(i.get("media_type") or "image/png"), "data_b64": i["data_b64"]}
        for i in (raw if isinstance(raw, list) else [])
        if isinstance(i, dict) and isinstance(i.get("data_b64"), str) and i["data_b64"]
    ]
    if not images:
        return output, None
    return _json.dumps(body), images


def _tool_result_bytes(m: ToolResult) -> int:
    size = len(m.output.encode("utf-8")) if isinstance(m.output, str) else 0
    for img in m.images or []:
        size += len(img.get("data_b64", ""))
    return size


def elide_tool_results(
    messages: list[Message],
    keep_turns: int = 2,
    elide_over: int = 2048,
    max_bytes: int = 65536,
) -> list[Message]:
    """In-memory tool-result elision (mine-capstone#697) — rows untouched.

    HYSTERESIS by design: nothing happens until the total in-view
    tool-result bytes exceed ``max_bytes``; then ONE pass replaces results
    older than the last ``keep_turns`` user turns that are larger than
    ``elide_over`` with a short stub naming the tool and call id. A
    per-turn trim would change the prompt prefix every turn and bust the
    provider prompt cache — one bulk pass keeps it warm between passes.
    Attached images count toward both thresholds and are dropped with the
    stub (they dwarf any text payload)."""

    total = sum(
        _tool_result_bytes(m)
        for m in messages
        if isinstance(m, ToolResult) and isinstance(m.output, str)
    )
    if total <= max_bytes:
        return messages
    # The index of the user turn ``keep_turns`` from the end — everything at
    # or after it is protected.
    # Mid-turn input is NOT a turn boundary — counting it would shrink the
    # protected tail inside the very turn that is still running.
    user_indexes = [
        i for i, m in enumerate(messages) if isinstance(m, UserText) and not m.mid_turn
    ]
    protected_from = user_indexes[-keep_turns] if len(user_indexes) >= keep_turns else 0
    out: list[Message] = []
    for i, m in enumerate(messages):
        if (
            isinstance(m, ToolResult)
            and i < protected_from
            and isinstance(m.output, str)
            and _tool_result_bytes(m) > elide_over
        ):
            size = _tool_result_bytes(m)
            dropped = f" (+{len(m.images)} image(s) dropped)" if m.images else ""
            out.append(
                ToolResult(
                    call_id=m.call_id,
                    output=(
                        f"[tool result elided: {size} bytes{dropped}; tool "
                        f"{m.name or 'unknown'}; call {m.call_id} — re-run "
                        "if needed]"
                    ),
                    is_error=m.is_error,
                    name=m.name,
                )
            )
        else:
            out.append(m)
    return out


_PROVIDER_MESSAGE_KEYS = ("message", "error_description", "detail")


def _readable_provider_message(raw: str) -> str:
    """Pull the human sentence out of a provider error string.

    Providers stringify their JSON body into the exception (``Error code: 400
    - {'error': {'message': '...'}}``), so the useful sentence arrives buried
    in punctuation. Clients were surfacing the whole blob verbatim. Falls
    back to the raw string whenever nothing parses — never invents text.
    """

    start = raw.find("{")
    if start == -1:
        return raw
    blob = raw[start:]
    for candidate in (blob, blob.replace("'", '"')):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            inner = parsed.get("error")
            for source in (inner if isinstance(inner, dict) else None, parsed):
                if not isinstance(source, dict):
                    continue
                for key in _PROVIDER_MESSAGE_KEYS:
                    value = source.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return raw


def classify_provider_error(exc: Exception) -> tuple[str, str]:
    """Map a provider exception to (code, message) for client surfacing.

    Codes: 'context_too_long' | 'rate_limit' | 'auth' | 'bad_request' |
    'upstream_unavailable' | 'other'. The match is intentionally loose — uses both exception class
    name and message text so it works across Anthropic, OpenAI, OpenRouter
    (OpenAI-shaped), and Google without coupling to their import paths.

    ``bad_request`` is the "we sent something the model would not accept"
    bucket — a malformed conversation, an unsupported parameter, a rejected
    tool schema. It is worth its own code because, unlike a rate limit, it is
    OUR bug and retrying identical input can never help.

    ``upstream_unavailable`` is the opposite: the provider (or the network
    path to it) failed — a 5xx, a connection error, a read/idle timeout, an
    overloaded upstream. Nothing about the request was wrong, so it is
    retried like a rate limit when nothing has streamed yet
    (mine-capstone#1413).
    """

    name = type(exc).__name__
    raw = _readable_provider_message(str(exc))
    low = raw.lower()
    context_hits = (
        "context_length_exceeded",
        "context length",
        "prompt is too long",
        "input is too long",
        "input token count",
        "exceeds the model's context",
        "exceeds the maximum context",
        "maximum context length",
    )
    if any(k in low for k in context_hits):
        return "context_too_long", raw
    if "RateLimit" in name or "rate limit" in low or "rate_limit" in low or "429" in raw:
        return "rate_limit", raw
    if (
        "Authentication" in name
        or "Unauthorized" in name
        or "401" in raw
        or "invalid api key" in low
        or "invalid_api_key" in low
    ):
        return "auth", raw
    # Checked AFTER rate_limit/auth so a 429 or 401 keeps its specific code.
    # Matched on the ORIGINAL string: the readable message rarely repeats the
    # status code that identifies the class of failure.
    original = str(exc)
    original_low = original.lower()
    if (
        "BadRequest" in name
        or "InvalidRequest" in name
        or "InvalidArgument" in name
        or "invalid_request" in original_low
        or "error code: 400" in original_low
        or '"code":400' in original_low.replace(" ", "")
        or "'code':400" in original_low.replace(" ", "")
        or "bad request" in original_low
        or "request was rejected" in original_low
    ):
        return "bad_request", raw
    # Checked LAST, and never for a 4xx: OpenRouter wraps a rejected request
    # in the same "Provider returned error" envelope as a failed upstream, and
    # only the status tells them apart. Retrying a 4xx cannot help.
    if _CLIENT_STATUS_RE.search(original_low):
        return "other", raw
    if (
        any(k in name for k in _UPSTREAM_ERROR_NAMES)
        or any(k in original_low for k in _UPSTREAM_ERROR_PHRASES)
        or _UPSTREAM_STATUS_RE.search(original_low)
    ):
        return "upstream_unavailable", raw
    return "other", raw


# Exception class names (substring match, across the openai / anthropic /
# google-genai / httpx / builtin families) that mean "the provider or the
# path to it failed", never "our request was wrong".
_UPSTREAM_ERROR_NAMES = (
    "InternalServerError",   # openai / anthropic 5xx
    "ServiceUnavailable",
    "Overloaded",            # anthropic 529
    "ServerError",           # google-genai 5xx
    "APIConnectionError",    # openai / anthropic transport failure
    "APITimeoutError",
    "ReadTimeout",           # httpx
    "ConnectTimeout",
    "PoolTimeout",
    "ConnectError",
    "ReadError",
    "RemoteProtocolError",   # peer closed mid-response
    "TimeoutError",          # builtin / asyncio
    "DeadlineExceeded",
)
# Message fragments, matched on the lowercased ORIGINAL string. "idle
# timeout" / "provider returned error" are OpenRouter's wording for a failed
# upstream (the two production failures behind mine-capstone#1413).
_UPSTREAM_ERROR_PHRASES = (
    "idle timeout",
    "provider returned error",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "overloaded",
    "connection error",
    "timed out",
    "peer closed connection",
    "incomplete chunked read",
)
# A 5xx status as the SDKs print it: "Error code: 502", {"code": 503},
# {'code': 500}, "status_code: 504", "HTTP 502".
_STATUS_PREFIX = r"(?:error code:|status code:?|status_code[=:]|[\"']code[\"']:|http)\s*"
# 408 (request timeout) is the one 4xx that is the upstream's doing.
_UPSTREAM_STATUS_RE = re.compile(_STATUS_PREFIX + r"(?:5\d\d|408)\b")
_CLIENT_STATUS_RE = re.compile(_STATUS_PREFIX + r"4(?!08)\d\d\b")

# Provider error classes retried before the first streamed event.
RETRYABLE_PROVIDER_CODES = frozenset({"rate_limit", "upstream_unavailable"})


# ---------------------------------------------------------------------------
# Turn loop
# ---------------------------------------------------------------------------

# Backoff schedule for transient provider failures: a 429 (mine-capstone#557)
# or an unavailable upstream — 5xx, connection error, read/idle timeout
# (mine-capstone#1413) — that arrives before ANY event has streamed is retried
# after these sleeps; a fourth strike (or any mid-stream failure) surfaces as
# the usual RunError.
RATE_LIMIT_BACKOFF_SECONDS: tuple[float, ...] = (2.0, 5.0, 15.0)

# Tool result for a call whose arguments were cut off by the output limit.
TRUNCATED_TOOL_CALL_MESSAGE = (
    "arguments truncated by the output limit — retry with a smaller call. "
    "The tool was NOT executed: the argument JSON was cut off before it was "
    "complete. Split the work into several smaller calls (fewer items or "
    "shorter text per call)."
)

# Advisory per-session effort presets (mine-capstone#557/#568): clients may
# put `effort: "medium" | "high"` in session-create metadata. `medium` IS
# the baseline (listed so the accepted vocabulary is explicit); `high` buys
# deeper work per user turn — a larger output budget and a higher tool-loop
# ceiling. Presets only ever RAISE the agent's configured budgets (max(),
# below), and unknown/absent values fall through to the defaults, so a
# client that sends nothing gets exactly today's behavior.
EFFORT_PRESETS: dict[str, dict[str, int]] = {
    "medium": {},
    "high": {"max_tokens": 8192, "max_iterations": 32},
}


def _session_overrides(
    conn: sqlite3.Connection, session_id: str, agent: AgentConfig
) -> tuple[str, dict[str, int]]:
    """Resolve the session's advisory (model, effort-preset) pair from its
    create metadata. Model: any non-empty string wins (provider ids are
    open-ended — OpenRouter routes `vendor/model` strings we can't
    enumerate); a bad id fails the provider call and surfaces as the usual
    RunError. Everything else → the agent's configured model. Effort: only
    the known preset names map; anything else is ignored.

    `metadata.max_iterations` (mine-capstone#1423) is additive like `effort`:
    a positive int joins the returned preset as its `max_iterations` (the
    larger of it and the effort preset's). It can only RAISE the turn's
    tool-loop ceiling — `_resolve_max_iterations` takes the max with the
    agent's configured value and clamps to the agent's
    `max_iterations_ceiling`. Anything else (bools, strings, floats, <= 0)
    is ignored."""
    meta = session_metadata(conn, session_id)
    model = agent.model
    requested = meta.get("model")
    if isinstance(requested, str) and requested.strip():
        model = requested.strip()
    effort = meta.get("effort")
    preset = dict(EFFORT_PRESETS.get(effort, {})) if isinstance(effort, str) else {}
    steps = meta.get("max_iterations")
    if isinstance(steps, int) and not isinstance(steps, bool) and steps > 0:
        preset["max_iterations"] = max(preset.get("max_iterations", 0), steps)
    return model, preset


def _resolve_max_iterations(
    agent: AgentConfig, base: int | None, preset: dict[str, int]
) -> int:
    """The turn's effective tool-loop ceiling. `base` is the caller's explicit
    value (tests, embedders) or None for the agent's configured
    `max_iterations`. Session overrides (effort preset / metadata) only ever
    raise it, and never past the agent's `max_iterations_ceiling` — the
    ceiling bounds what a CLIENT may ask for, it never lowers the base."""
    if base is None:
        base = agent.max_iterations
    ceiling = max(agent.max_iterations_ceiling, base)
    return min(max(base, preset.get("max_iterations", 0)), ceiling)


async def run_user_turn(
    *,
    conn: sqlite3.Connection,
    config: Config,
    agent: AgentConfig,
    session_id: str,
    user_text: str,
    provider_factory=None,
    max_iterations: int | None = None,
) -> AsyncIterator[RuntimeEvent]:
    """Persist the user message, then drive the model → tools → model loop.

    `max_iterations=None` (every production caller) means the agent's
    configured `max_iterations`; see `_resolve_max_iterations` for how a
    session may raise it."""

    # Late-bound default: resolve the module attribute at call time so tests
    # can inject a stub via `runtime.make_provider` (the def-time default
    # captured the original function and silently ignored that patch).
    if provider_factory is None:
        provider_factory = make_provider

    append_message(conn, session_id, UserText(text=user_text))

    provider_cfg = config.providers[agent.provider]
    provider = provider_factory(
        provider_cfg.provider_type,
        api_key=provider_cfg.api_key,
        base_url=provider_cfg.base_url,
        read_timeout_seconds=provider_cfg.read_timeout_seconds,
    )
    skills_for_session = loaded_skills(session_id)
    # Advisory per-session model/effort (mine-capstone#568): overrides come
    # from session-create metadata; the effort preset only ever raises the
    # configured budgets. The agent's max_context_tokens override describes
    # its CONFIGURED model — for a session-overridden model, fall back to
    # the table.
    model, effort_preset = _session_overrides(conn, session_id, agent)
    max_output_tokens = max(agent.max_tokens or 4096, effort_preset.get("max_tokens", 0))
    max_iterations = _resolve_max_iterations(agent, max_iterations, effort_preset)
    context_window = models.context_window_for(
        model, agent.max_context_tokens if model == agent.model else None
    )
    project = session_project(conn, session_id)

    last_stop_reason: str | None = None
    # Message kinds that exist as session-history metadata but must NOT be
    # passed to the LLM as conversation turns (system_prompt material,
    # telemetry, recorded errors, or client-artifact records).
    #
    # SharedFile is excluded for a correctness reason, not just tidiness
    # (mine-capstone#602 follow-up). `share_with_client` appends its
    # SharedFile row from INSIDE tools.execute — i.e. between the assistant's
    # ToolCall and the ToolResult the turn loop appends after it. The
    # provider folders group a contiguous run of
    # (AssistantText | ToolCall | SharedFile) into ONE assistant message, so
    # the first SharedFile of a turn is absorbed into the tool_calls cluster
    # harmlessly but every one after it opens a NEW assistant message that
    # lands between the tool_calls and their results. Two shares in one turn
    # therefore emit a `tool` message with no preceding assistant tool call,
    # which strict providers reject outright (observed: Kimi K3 400 "tool
    # messages need a tool/name or a preceding assistant tool call"; Gemini
    # "The model request was rejected"). The history is durable, so once a
    # turn does this EVERY later turn re-sends the malformed array and the
    # session can never recover.
    #
    # Nothing is lost by excluding it: the tool's own ToolResult already
    # tells the model "shared <path> with the client (<n> bytes)".
    _llm_excluded = (SessionContext, TurnMetrics, RunError, SharedFile)
    for iteration in range(max_iterations):
        # Provider calls this turn has started, for the terminal frame
        # (`done.iterations`); the registry lets the stop path report it too.
        _turn_steps[session_id] = (iteration + 1, max_iterations)
        if iteration:
            # Mid-turn input: messages the user sent while this turn was
            # running join the history here — after the previous
            # iteration's tool results, before the next provider call — so
            # the model reads them at its next step. Only drained when a
            # provider call follows; leftovers at turn end are reported as
            # `done.undelivered` by run_and_publish, never silently dropped.
            for queued in _drain_inbox(session_id):
                append_message(
                    conn, session_id, UserText(text=queued["text"], mid_turn=True)
                )
                yield UserMessageInjected(
                    text=queued["text"],
                    client_message_id=queued["client_message_id"],
                )
        history = load_history(conn, session_id)
        contexts = [m for m in history if isinstance(m, SessionContext)]
        turn_messages = [m for m in history if not isinstance(m, _llm_excluded)]
        if agent.tool_result_max_bytes:
            turn_messages = elide_tool_results(
                turn_messages,
                keep_turns=agent.tool_result_keep_turns,
                elide_over=agent.tool_result_elide_over,
                max_bytes=agent.tool_result_max_bytes,
            )
        system = system_prompt(agent, contexts, project=project)
        active = tools.active_schemas(agent, skills_for_session)
        pending_tool_calls: list[ToolCallEvent] = []
        turn_text = ""

        attempt = 0
        emitted_any = False
        text_saved = False
        while True:
            try:
                async for evt in provider.stream_turn(
                    model=model,
                    system=system,
                    messages=turn_messages,
                    tools=active,
                    max_tokens=max_output_tokens,
                    prompt_caching=agent.prompt_caching,
                ):
                    emitted_any = True
                    if isinstance(evt, TextDelta):
                        turn_text += evt.text
                        yield evt
                    elif isinstance(evt, ThinkingDelta):
                        yield evt
                    elif isinstance(evt, ToolCallEvent):
                        pending_tool_calls.append(evt)
                        yield evt
                    elif isinstance(evt, TurnUsageEvent):
                        append_message(
                            conn,
                            session_id,
                            TurnMetrics(
                                input_tokens=evt.input_tokens,
                                output_tokens=evt.output_tokens,
                                model=evt.model or model,
                                cached_input_tokens=evt.cached_input_tokens,
                                cache_write_tokens=evt.cache_write_tokens,
                            ),
                        )
                        # Re-emit with the agent's known context_window so the
                        # client can show a percentage.
                        yield TurnUsageEvent(
                            input_tokens=evt.input_tokens,
                            output_tokens=evt.output_tokens,
                            model=evt.model or model,
                            context_window=context_window,
                            cached_input_tokens=evt.cached_input_tokens,
                            cache_write_tokens=evt.cache_write_tokens,
                        )
                    elif isinstance(evt, AssistantTurnEnd):
                        last_stop_reason = evt.stop_reason
                        if turn_text:
                            append_message(conn, session_id, AssistantText(text=turn_text))
                            text_saved = True
                        for tc in pending_tool_calls:
                            append_message(
                                conn,
                                session_id,
                                ToolCall(
                                    id=tc.id,
                                    name=tc.name,
                                    input=tc.input,
                                    thought_signature=tc.thought_signature,
                                ),
                            )
                        yield AssistantTurnEnd(text=turn_text, stop_reason=evt.stop_reason)
                break
            except Exception as exc:  # noqa: BLE001
                code, message = classify_provider_error(exc)
                if (
                    code in RETRYABLE_PROVIDER_CODES
                    and not emitted_any
                    and attempt < len(RATE_LIMIT_BACKOFF_SECONDS)
                ):
                    # Provider throttled or unavailable before anything
                    # reached the client (mine-capstone#557 CP2: DO serverless
                    # 429s; #1413: OpenRouter 5xx / "Upstream idle timeout
                    # exceeded" were failing whole turns): absorb with backoff
                    # instead of surfacing an error. Never retried once output
                    # has streamed — a replayed stream would double-emit to
                    # the client.
                    await asyncio.sleep(RATE_LIMIT_BACKOFF_SECONDS[attempt])
                    attempt += 1
                    continue
                if turn_text and not text_saved:
                    # Mid-stream failure: the client already rendered this
                    # text delta by delta. Persist it BEFORE the error row so
                    # history (and the model's next turn) holds what the user
                    # saw instead of losing it (mine-capstone#1413). Tool
                    # calls from the broken stream are NOT kept — a ToolCall
                    # without its ToolResult would poison the history.
                    append_message(conn, session_id, AssistantText(text=turn_text))
                append_message(conn, session_id, RunError(code=code, message=message))
                yield RunErrorEvent(code=code, message=message)
                yield RunEnd(
                    stop_reason=f"error:{code}",
                    iterations=iteration + 1,
                    max_iterations=max_iterations,
                )
                return

        if not pending_tool_calls:
            yield RunEnd(
                stop_reason=last_stop_reason,
                iterations=iteration + 1,
                max_iterations=max_iterations,
            )
            return

        # File tools run where the session's files actually live
        # (mine-capstone#602): project-bound sessions share the project tree
        # — the same root uploads land in, `workspace_files.*` reads, and the
        # MineAI download proxy serves. Unbound sessions keep the agent
        # workspace. Without this, read_file/write_file/run_command wrote to a
        # directory no client surface could see.
        ctx = tools.ToolContext(
            conn=conn,
            config=config,
            agent=agent,
            session_id=session_id,
            cwd=Path(project.root) if project is not None else agent.workspace,
            loaded_skills=skills_for_session,
            metadata=session_metadata(conn, session_id),
        )
        for tc in pending_tool_calls:
            if tc.truncated:
                # The output limit cut the argument JSON (mine-capstone#1413).
                # Running the tool with `{}` fails confusingly and the model
                # retries the same oversized call, burning iterations — say
                # what happened instead, and never execute.
                output, is_error = TRUNCATED_TOOL_CALL_MESSAGE, True
            else:
                output, is_error = await tools.execute(tc.name, tc.input, ctx=ctx)
            images = None
            if not is_error:
                # In-band image attachments (map.satellite) become first-class
                # blocks on the result; the SSE event carries the text only.
                output, images = split_tool_images(output)
            append_message(
                conn,
                session_id,
                ToolResult(
                    call_id=tc.id, output=output, is_error=is_error, name=tc.name,
                    images=images,
                ),
            )
            yield ToolResultEvent(call_id=tc.id, output=output, is_error=is_error)

    yield RunEnd(
        stop_reason="max_iterations",
        iterations=max_iterations,
        max_iterations=max_iterations,
    )


# ---------------------------------------------------------------------------
# In-flight turn registry (mine-capstone#485)
# ---------------------------------------------------------------------------

# session_id -> the asyncio.Task driving its in-flight turn. Registered by
# run_and_publish itself (asyncio.current_task on entry), so every spawn
# site — the WS handler, the scheduler — gets stop support without changes.
# A `user_message` for a session whose turn is running is queued into that
# turn (mid-turn input, `enqueue_user_message`) — the WS handler never spawns
# a second concurrent turn for one session. Other spawn sites (the
# scheduler) still follow "the newest turn owns the slot".
_active_turns: dict[str, "asyncio.Task"] = {}


# session_id -> user messages that arrived while that session's turn was
# running (mid-turn input). Drained by run_user_turn between tool iterations;
# whatever is left when the turn ends is reported on the terminal frame as
# `undelivered` and cleared — the CLIENT decides whether to send it as the
# next turn (Ark never auto-starts one).
_turn_inboxes: dict[str, list[dict]] = {}


# session_id -> (provider calls started, effective max_iterations) for the
# turn in flight (mine-capstone#1423). Written by run_user_turn at the top of
# each iteration; read by run_and_publish's stop path, which has no RunEnd to
# take the numbers from; cleared when the turn closes.
_turn_steps: dict[str, tuple[int, int]] = {}


def turn_running(session_id: str) -> bool:
    task = _active_turns.get(session_id)
    return task is not None and not task.done()


def enqueue_user_message(
    session_id: str, text: str, client_message_id: str | None = None
) -> bool:
    """Queue ``text`` for the session's RUNNING turn. Returns False when no
    turn is running — the caller then starts a turn as usual (never a second
    concurrent turn for one session)."""
    if not turn_running(session_id):
        return False
    _turn_inboxes.setdefault(session_id, []).append(
        {"client_message_id": client_message_id, "text": text}
    )
    return True


def _drain_inbox(session_id: str) -> list[dict]:
    return _turn_inboxes.pop(session_id, [])


def _close_turn(session_id: str, task) -> list[dict]:
    """Unregister the turn, THEN take its leftovers — in that order, with
    no await between, so a message arriving afterwards starts a fresh turn
    instead of landing in an inbox nobody drains."""
    if task is not None and _active_turns.get(session_id) is task:
        del _active_turns[session_id]
    _turn_steps.pop(session_id, None)
    return _drain_inbox(session_id)


def stop_turn(session_id: str) -> bool:
    """Cancel the in-flight turn for a session (the `stop` WS command).

    Returns True when a running turn was cancelled. The cancelled task
    publishes a terminal ``done {"stopped": true}`` itself, so every
    subscriber sees the turn close.
    """

    task = _active_turns.get(session_id)
    if task is None or task.done():
        return False
    task.cancel()
    return True


# ---------------------------------------------------------------------------
# Wire-format conversion + broker publishing
# ---------------------------------------------------------------------------


def event_to_wire(evt: RuntimeEvent | Message) -> dict:
    """Convert a RuntimeEvent (or persisted Message) to its wire-format dict.

    Lives in runtime.py rather than server.py so both the WebSocket handler
    and the scheduler can use it without circular imports.
    """

    if isinstance(evt, TextDelta):
        return {"type": "assistant_delta", "text": evt.text}
    if isinstance(evt, ThinkingDelta):
        return {"type": "thinking", "delta": evt.text}
    if isinstance(evt, AssistantTurnEnd):
        return {"type": "assistant_message", "text": evt.text}
    if isinstance(evt, ToolCallEvent):
        wire = {"type": "tool_call", "id": evt.id, "name": evt.name, "input": evt.input}
        if evt.truncated:
            # Additive: only present on a call the loop refused to execute.
            wire["truncated"] = True
        return wire
    if isinstance(evt, ToolResultEvent):
        return {
            "type": "tool_result",
            "id": evt.call_id,
            "output": evt.output,
            "error": evt.is_error,
        }
    if isinstance(evt, TurnUsageEvent):
        return {
            "type": "turn_usage",
            "input_tokens": evt.input_tokens,
            "output_tokens": evt.output_tokens,
            "model": evt.model,
            "context_window": evt.context_window,
            "cached_input_tokens": evt.cached_input_tokens,
            "cache_write_tokens": evt.cache_write_tokens,
        }
    if isinstance(evt, RunErrorEvent):
        return {"type": "error", "code": evt.code, "message": evt.message}
    if isinstance(evt, RunEnd):
        wire: dict = {"type": "done", "stop_reason": evt.stop_reason}
        # Additive (mine-capstone#1423): present whenever the loop knows them.
        if evt.iterations is not None:
            wire["iterations"] = evt.iterations
        if evt.max_iterations is not None:
            wire["max_iterations"] = evt.max_iterations
        return wire
    if isinstance(evt, UserMessageInjected):
        return {
            "type": "user_message_injected",
            "client_message_id": evt.client_message_id,
            "text": evt.text,
        }
    if is_dataclass(evt):
        return {"type": type(evt).__name__, **asdict(evt)}
    return {"type": "unknown"}


async def run_and_publish(
    *,
    conn: sqlite3.Connection,
    config: Config,
    agent: AgentConfig,
    session_id: str,
    user_text: str,
) -> None:
    """Drive a user turn and publish each event to the broker.

    Every event is tagged with `session_id` and `agent_name` so subscribers
    (per-session or global) can route. Use this from any code path that wants
    a turn's events visible to connected clients — the unified WS handler,
    the scheduler, etc.
    """

    task = asyncio.current_task()
    if task is not None:
        _active_turns[session_id] = task
    try:
        async for evt in run_user_turn(
            conn=conn,
            config=config,
            agent=agent,
            session_id=session_id,
            user_text=user_text,
        ):
            wire = event_to_wire(evt)
            wire["session_id"] = session_id
            wire["agent_name"] = agent.name
            if isinstance(evt, RunEnd):
                # Terminal frame: close the turn first (later messages start
                # a new turn), then report what never reached the model.
                undelivered = _close_turn(session_id, task)
                if undelivered:
                    wire["undelivered"] = undelivered
            broker.publish(session_id, wire)
    except asyncio.CancelledError:
        # Real mid-turn cancel (`stop`, mine-capstone#485): close the turn
        # with a terminal event so clients aren't left mid-stream, then let
        # the cancellation land (the task ends cancelled).
        frame = {
            "type": "done",
            "stop_reason": "stopped",
            "stopped": True,
            "session_id": session_id,
            "agent_name": agent.name,
        }
        steps = _turn_steps.get(session_id)
        if steps is not None:
            frame["iterations"], frame["max_iterations"] = steps
        undelivered = _close_turn(session_id, task)
        if undelivered:
            frame["undelivered"] = undelivered
        broker.publish(session_id, frame)
        raise
    except Exception as e:  # noqa: BLE001
        # run_user_turn catches provider exceptions itself; this is for anything
        # that escapes (programming errors, broker failures, etc.).
        frame = {
            "type": "error",
            "session_id": session_id,
            "agent_name": agent.name,
            "code": "other",
            "message": f"{type(e).__name__}: {e}",
        }
        undelivered = _close_turn(session_id, task)
        if undelivered:
            frame["undelivered"] = undelivered
        broker.publish(session_id, frame)
    finally:
        if task is not None and _active_turns.get(session_id) is task:
            del _active_turns[session_id]
            # Unreachable in practice (every exit path above closes the
            # turn); never leave a stale inbox behind a dead turn.
            _turn_inboxes.pop(session_id, None)
            _turn_steps.pop(session_id, None)
