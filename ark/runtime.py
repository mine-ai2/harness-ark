"""Session runtime: persistence, turn loop, tool dispatch."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from dataclasses import asdict, is_dataclass

from . import broker, models, paths, projects, tools
from .config import AgentConfig, Config
from .provider import AnthropicProvider, Provider
from .types import (
    AssistantText,
    AssistantTurnEnd,
    CompactionCompletedEvent,
    CompactionFailedEvent,
    CompactionSkippedEvent,
    CompactionStartedEvent,
    CompactionSummary,
    DateMarker,
    DateMarkerEvent,
    Message,
    ProgressEvent,
    Project,
    ProjectAssignmentChanged,
    RunEnd,
    RunError,
    RunErrorEvent,
    RuntimeEvent,
    SharedFile,
    SessionContext,
    StreamActivity,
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


# Default per-turn cumulative token budget (input + output summed across
# iterations of the model→tools loop). Replaces the old hardcoded
# max_iterations=16 cap. Generous by design — ordinary turns run
# 5–25k total; a runaway hitting 500k is almost certainly broken. Overrides:
# AgentConfig.max_turn_tokens (per-agent) and crons.max_tokens (per-cron).
DEFAULT_TURN_TOKEN_BUDGET = 500_000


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


def provider_class_for(provider_type: str) -> type[Provider]:
    """Return the Provider class for a provider_type without instantiating.
    Used to query DEFAULT_SPEED_HINTS for the merged hint map on
    GET /agents/{name}, where no API call is being made."""
    from .provider import GoogleProvider, OpenAIProvider, OpenRouterProvider

    if provider_type == "anthropic":
        return AnthropicProvider
    if provider_type == "openai":
        return OpenAIProvider
    if provider_type == "openrouter":
        return OpenRouterProvider
    if provider_type == "google":
        return GoogleProvider
    raise ValueError(f"unsupported provider_type: {provider_type}")


def effective_speed_hints(
    agent: AgentConfig, provider_type: str
) -> dict[str, dict[str, Any] | None]:
    """Resolve the merged `hint -> options` map for an agent + provider.

    Semantics (per docs/sessions.md):
    - Missing from agent.speed_hints → use the provider-type's baseline
      (e.g. OpenRouter's built-in `fast → {provider_sort: "latency"}`).
    - Agent key with dict value → overrides the baseline for that hint.
    - Agent key with None value → explicitly disables the baseline (hint
      is a no-op even though the provider has a default).
    """
    baseline = dict(provider_class_for(provider_type).DEFAULT_SPEED_HINTS)
    merged: dict[str, dict[str, Any] | None] = {k: dict(v) for k, v in baseline.items()}
    if agent.speed_hints:
        for hint, override in agent.speed_hints.items():
            merged[hint] = None if override is None else dict(override)
    return merged


def resolve_speed_options(
    agent: AgentConfig, provider_type: str, hint: str | None
) -> dict[str, Any] | None:
    """Options the adapter should apply for THIS turn given the client hint.

    Returns a dict of structured options (the shape the adapter's
    `_build_extra_body` expects), or None if no options apply — either
    because no hint was sent, the agent disabled it, or the provider
    has nothing to say about that hint.
    """
    if not hint:
        return None
    merged = effective_speed_hints(agent, provider_type)
    options = merged.get(hint)
    if not options:  # covers None (disabled) and {} (no-op)
        return None
    return dict(options)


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


def append_message(conn: sqlite3.Connection, session_id: str, msg: Message) -> int:
    """Append `msg` to the session's message log and return the new row's
    globally-monotonic `id` (autoincrement on `messages.id`).

    That id is the same one `GET /events` exposes as `next_since_id`, so
    live events published via the broker can carry the same identifier
    downstream clients see on catch-up — enabling deterministic dedupe
    across the live-WS and catch-up-REST surfaces (see docs/sessions.md's
    "Event ids" section)."""
    role, content = message_to_row(msg)
    next_seq = conn.execute(
        "SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE session_id = ?",
        (session_id,),
    ).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO messages(session_id, seq, role, content_json, created_at) "
        "VALUES (?,?,?,?,?)",
        (session_id, next_seq, role, json.dumps(content), now_ms()),
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Agent helpers
# ---------------------------------------------------------------------------


def system_prompt(
    agent: AgentConfig,
    contexts: list[SessionContext] | None = None,
    project: Project | None = None,
    compaction_summary: str | None = None,
    client_timezone: str | None = None,
) -> str:
    """Build the system prompt.

    `client_timezone` is the IANA zone name the current turn's client
    supplied (or None/UTC). The Environment stanza's "today's date" line
    is rendered in that zone, with UTC also shown parenthetically when
    the two differ.

    Layers (top to bottom):
      1. The user's `session_context.md` — agent identity / persona
      2. The Environment stanza — runtime facts (workspace path, available
         file/shell/upload helpers, today's date)
      3. Project framing — only when this session is bound to a project
      4. Any client-supplied SessionContext messages, concatenated in order
      5. Prior-conversation summary — only after a compaction has occurred
    """

    ctx_path = paths.agent_dir(agent.name) / "session_context.md"
    body = (
        ctx_path.read_text()
        if ctx_path.exists()
        else f"You are {agent.name}, an agent in the Ark harness."
    )
    from datetime import datetime, timezone as _tz
    today_utc = datetime.now(_tz.utc).date().isoformat()
    tz_label = _coerce_tz(client_timezone)
    if tz_label == "UTC":
        date_line = (
            f"- Today's date (UTC): {today_utc}. Your training data has a cutoff; "
            "treat this field as the ground truth for \"today\" and defer to "
            "`get_current_time` when you need the exact wall-clock time.\n"
        )
    else:
        local_date = _now_local_date(tz_label)
        date_line = (
            f"- Today's date ({tz_label}): {local_date}  (UTC: {today_utc}). "
            "Your training data has a cutoff; treat this field as the ground "
            "truth for \"today\" and defer to `get_current_time` (returns UTC) "
            "when you need the exact wall-clock time.\n"
        )
    env = (
        "\n\n---\n"
        "Environment (managed by the Ark harness, do not invent paths):\n"
        f"- Your name: {agent.name}\n"
        f"- Your workspace directory: {agent.workspace}\n"
        f"{date_line}"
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
    if compaction_summary and compaction_summary.strip():
        out += (
            "\n\n---\n"
            "Prior conversation (summarized — this is your memory of everything "
            "that happened in this session before the messages that follow. Treat "
            "it as authoritative; the underlying turns have been dropped from "
            "your active context):\n"
            + compaction_summary.strip()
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


def _attachment_bytes(att: dict) -> int:
    """Bytes an attachment adds to the provider request: its file base64
    encoded (attachments are read from disk at message-build time). A file
    that is gone costs nothing — the provider adapters skip it too."""
    try:
        size = Path(att.get("path") or "").stat().st_size
    except (OSError, ValueError):
        return 0
    return (size + 2) // 3 * 4


def _tool_result_bytes(m: ToolResult) -> int:
    size = len(m.output.encode("utf-8")) if isinstance(m.output, str) else 0
    for att in m.attachments or []:
        size += _attachment_bytes(att)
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
    Attachments (images from `view_media` or a skill) count toward both
    thresholds at their base64 size and are dropped with the stub — a
    `view_media` result is a ~100-byte acknowledgement whose image would
    otherwise be re-sent on every turn."""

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
            dropped = (
                f" (+{len(m.attachments)} attachment(s) dropped)" if m.attachments else ""
            )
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


def set_session_project(
    conn: sqlite3.Connection,
    session_id: str,
    new_project_id: str | None,
) -> tuple[Project | None, Project | None, int] | None:
    """Change a session's project binding. Returns
    ``(from_project, to_project, marker_row_id)`` on a real change, or
    ``None`` when the assignment is unchanged (idempotent no-op — caller
    can treat as success without emitting a marker).

    Also appends a `ProjectAssignmentChanged` marker to session history so
    the next turn's LLM message list shows the transition, and clients can
    render a "project changed" divider in the timeline. `marker_row_id` is
    the persisted row's `messages.id`; the endpoint attaches it as
    `event_id` on the broker `session_project_changed` frame.

    Callers should have already validated: session exists, agent owns it,
    the new project exists and is not soft-deleted, and no pending tool
    calls in history."""

    row = conn.execute(
        "SELECT project_id FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"session {session_id} not found")
    current_project_id: str | None = row["project_id"]
    if current_project_id == new_project_id:
        return None  # idempotent no-op

    from_project = (
        projects.get(conn, current_project_id) if current_project_id else None
    )
    to_project = projects.get(conn, new_project_id) if new_project_id else None

    conn.execute(
        "UPDATE sessions SET project_id = ? WHERE id = ?",
        (new_project_id, session_id),
    )
    marker_id = append_message(
        conn,
        session_id,
        ProjectAssignmentChanged(
            from_project_id=current_project_id,
            to_project_id=new_project_id,
            from_project_name=from_project.name if from_project else None,
            to_project_name=to_project.name if to_project else None,
            from_root=from_project.root if from_project else None,
            to_root=to_project.root if to_project else None,
            changed_at=now_ms(),
        ),
    )
    return from_project, to_project, marker_id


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

    The returned message always carries the exception class name plus any
    structured detail the SDK exposes (status code, request id). Without
    this, a bare provider 5xx surfaces as "Internal Server Error" with no
    breadcrumbs; with it, the same error becomes
    "APIStatusError [status=500]: Internal Server Error (request_id=req_...)".
    """

    name = type(exc).__name__
    raw = _readable_provider_message(str(exc))
    low = raw.lower()
    message = _format_provider_error_message(exc, name, raw)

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
        return "context_too_long", message
    if "RateLimit" in name or "rate limit" in low or "rate_limit" in low or "429" in raw:
        return "rate_limit", message
    if (
        "Authentication" in name
        or "Unauthorized" in name
        or "401" in raw
        or "invalid api key" in low
        or "invalid_api_key" in low
    ):
        return "auth", message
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
        return "bad_request", message
    # Checked LAST, and never for a 4xx: OpenRouter wraps a rejected request
    # in the same "Provider returned error" envelope as a failed upstream, and
    # only the status tells them apart. Retrying a 4xx cannot help.
    if _CLIENT_STATUS_RE.search(original_low):
        return "other", message
    if (
        any(k in name for k in _UPSTREAM_ERROR_NAMES)
        or any(k in original_low for k in _UPSTREAM_ERROR_PHRASES)
        or _UPSTREAM_STATUS_RE.search(original_low)
    ):
        return "upstream_unavailable", message
    return "other", message


def _format_provider_error_message(exc: Exception, name: str, raw: str) -> str:
    """Enrich a provider exception with structured detail via duck typing.

    We don't want to import anthropic/openai/google-genai exception classes
    here — that would couple the runtime to specific SDK versions. Instead
    we look for common attributes on the exception object (`status_code`,
    `request_id`, `response.headers`) that those SDKs happen to expose,
    and include whatever's present.
    """
    status_code = getattr(exc, "status_code", None)
    request_id = getattr(exc, "request_id", None)
    if not request_id:
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                headers = getattr(response, "headers", None) or {}
                # OpenAI and Anthropic both use `x-request-id`; some
                # gateways use bare `request-id`.
                request_id = (
                    headers.get("x-request-id")
                    or headers.get("request-id")
                    or headers.get("x-anthropic-request-id")
                )
            except Exception:  # noqa: BLE001
                request_id = None

    prefix = name
    if status_code is not None:
        prefix += f" [status={status_code}]"
    out = f"{prefix}: {raw}" if raw else prefix
    if request_id:
        out += f" (request_id={request_id})"
    return out


def _log_error_traceback(prefix: str) -> None:
    """Log the current exception's traceback to stderr with a session-scoped
    prefix. Called from error-handling branches so an operator running
    `docker compose logs ark | grep <session-id>` can find the whole stack
    even when the wire message is thin."""
    import traceback

    print(prefix, file=sys.stderr)
    traceback.print_exc(file=sys.stderr)


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------


_SUMMARIZER_SYSTEM_PROMPT = """You are producing a summary of a prior conversation to preserve context that will be dropped from the model's active memory.

Include:
- Names, facts, and decisions from the conversation.
- Files referenced by path (created, modified, uploaded, shared).
- Code snippets discussed or written — paraphrase the logic; preserve file paths and function names.
- Commitments the assistant made to the user.
- Open questions and next steps.
- Any tool use that produced significant results.

Omit:
- Persona instructions or environment facts (those are provided separately).
- Small talk or greetings.
- Verbatim repetition of long tool outputs — summarize their essence.

Be complete over concise. The assistant will rely on this summary as its only memory of what happened before, so err toward including detail. Do not preface with "Here is a summary" — just write the summary."""


# LLM-invisible message kinds. Persisted in history for audit/replay/telemetry,
# but stripped before the message list is sent to the provider. Compaction
# summaries are excluded because their text is folded into the system prompt
# via the compaction slice logic instead. SharedFile is excluded for a
# correctness reason: `share_with_client` appends its row from INSIDE
# tools.execute, i.e. between the assistant's ToolCall and the ToolResult, and
# a second share in one turn would split the tool-call cluster into a
# malformed `tool` message with no preceding assistant tool call (seen in
# production on Kimi K3 and Gemini). The ToolResult already tells the model
# the file was shared; clients still get the rows and file_available events.
_LLM_EXCLUDED = (SessionContext, TurnMetrics, RunError, CompactionSummary, SharedFile)


def _coerce_tz(name: str | None) -> str:
    """Return a validated IANA zone name, or 'UTC' if `name` is None,
    empty, or not parseable. Centralises the per-turn fallback semantics
    so callers (date-marker + env stanza) can't disagree."""
    if not name:
        return "UTC"
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
        return name
    except Exception:  # noqa: BLE001
        return "UTC"


def _now_local_date(tz_name: str) -> str:
    """Current date in the named zone (ISO YYYY-MM-DD). Falls back to UTC
    if the zone can't be resolved (shouldn't happen if the caller used
    `_coerce_tz` first, but defensive)."""
    from datetime import datetime, timezone as _tz
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name)).date().isoformat()
    except Exception:  # noqa: BLE001
        return datetime.now(_tz.utc).date().isoformat()


def _maybe_insert_date_marker(
    conn: sqlite3.Connection, session_id: str, client_tz: str | None = None,
) -> DateMarkerEvent | None:
    """If this is a conversational session and the previous UserText's
    date (as computed in `client_tz`) differs from today's date (same
    zone), insert a DateMarker row and return a DateMarkerEvent carrying
    its row_id. Otherwise return None.

    `client_tz` is the IANA zone name the current turn's client supplied
    (via the `timezone` field on the `user_message` frame). Both ends of
    the comparison use this zone — "from the client's current frame of
    reference, has the date changed?" Falls back to UTC when None or
    unparseable (see `_coerce_tz`).

    Scope limits for v1 — see docs/sessions.md § Date markers:
    - Conversational sessions only (cron/heartbeat have their own temporal
      framing baked into their session kind).
    - Calendar-date granularity only (no elapsed-hour trigger).
    - Compared against the previous `UserText` row, not just any message
      (so cron-fired `post_to_session` activity between user turns doesn't
      hide the "user came back" signal).
    """
    from datetime import datetime, timezone as _tz

    tz_name = _coerce_tz(client_tz)
    kind_row = conn.execute(
        "SELECT kind FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if kind_row is None or kind_row["kind"] != "conversational":
        return None
    prev = conn.execute(
        "SELECT created_at FROM messages "
        "WHERE session_id = ? AND role = 'user' "
        "ORDER BY seq DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if prev is None:
        return None  # first turn — nothing to compare against

    # Interpret BOTH ends in the current turn's zone.
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = _tz.utc
        tz_name = "UTC"
    prev_date = datetime.fromtimestamp(prev["created_at"] / 1000, tz=tz).date()
    now_date = datetime.now(tz).date()
    if prev_date == now_date:
        return None
    elapsed = (now_date - prev_date).days
    marker = DateMarker(
        from_date=prev_date.isoformat(),
        to_date=now_date.isoformat(),
        elapsed_days=elapsed,
        timezone=tz_name,
    )
    row_id = append_message(conn, session_id, marker)
    return DateMarkerEvent(
        from_date=marker.from_date,
        to_date=marker.to_date,
        elapsed_days=marker.elapsed_days,
        timezone=marker.timezone,
        row_id=row_id,
    )


def _date_marker_notification(msg: DateMarker) -> str:
    """Render a DateMarker as the synthetic user turn the model sees in the
    LLM message list. Explicit about elapsed time + the recalibration ask
    so the model doesn't silently continue to treat prior turns' sense of
    "today" or "yesterday" as still valid. Uses the marker's own timezone
    (set at insertion time from the client's supplied TZ)."""
    days = msg.elapsed_days
    plural = "day" if days == 1 else "days"
    return (
        "[system notification: Time has passed since the last turn in this "
        f"session. The current date is {msg.to_date} ({msg.timezone}). The "
        f"previous turn was on {msg.from_date} ({days} {plural} ago). Your "
        "prior sense of \"today\", \"yesterday\", or recent events may be "
        "stale — recalibrate accordingly.]"
    )


def _rewrite_for_llm(messages: list[Message]) -> list[Message]:
    """Apply per-kind rewrites needed before a message list goes to a provider.

    - `ProjectAssignmentChanged` → synthetic UserText notification of the
      project transition.
    - `DateMarker` → synthetic UserText notification that time has passed
      since the last user turn.

    The original marker rows stay in history for audit + client rendering;
    only the LLM-facing message list is rewritten."""
    out: list[Message] = []
    for m in messages:
        if isinstance(m, ProjectAssignmentChanged):
            out.append(UserText(text=_project_change_notification(m)))
        elif isinstance(m, DateMarker):
            out.append(UserText(text=_date_marker_notification(m)))
        else:
            out.append(m)
    return out


def _latest_compaction(history: list[Message]) -> tuple[int, CompactionSummary] | None:
    """Return (index, msg) of the latest CompactionSummary in history, or None."""
    for i in range(len(history) - 1, -1, -1):
        if isinstance(history[i], CompactionSummary):
            return i, history[i]
    return None


def _project_change_notification(msg: ProjectAssignmentChanged) -> str:
    """Render a ProjectAssignmentChanged marker as the notification the LLM
    sees in the message list. Explicit about historicity so the model doesn't
    treat prior file references as still-in-scope."""

    def _describe(name: str | None, root: str | None) -> str:
        if name is None and root is None:
            return "no project assignment"
        return f"'{name or '(unnamed)'}' at {root or '(unknown path)'}"

    return (
        "[system notification: This session's project assignment changed.\n"
        f"Previously: {_describe(msg.from_project_name, msg.from_root)}\n"
        f"Now: {_describe(msg.to_project_name, msg.to_root)}\n"
        "Continue helping the user. References to files under the previous "
        "project are historical context, not the current working area. "
        "Uploads and project-scoped operations now target the new location.]"
    )


def has_pending_tool_calls(history: list[Message]) -> bool:
    """True if any ToolCall in history has no matching ToolResult — i.e. the
    session is mid-tool-loop. Compacting across this boundary would leave the
    LLM with a ToolResult referencing an id it can no longer see. Used to
    guard the manual compaction endpoint (proactive/reactive triggers already
    happen at safe moments by construction)."""
    seen_results: set[str] = set()
    pending: set[str] = set()
    for m in history:
        if isinstance(m, ToolCall):
            pending.add(m.id)
        elif isinstance(m, ToolResult):
            seen_results.add(m.call_id)
    return bool(pending - seen_results)


def _should_compact_proactive(
    history: list[Message], threshold: float, context_window: int | None
) -> tuple[bool, int | None]:
    """Decide if we should proactively compact before the next turn.

    Returns (should_compact, last_input_tokens). Uses the last observed
    TurnMetrics as the fill gauge — a slight undercount since new messages
    have arrived since, which is fine (the threshold sits below the true
    ceiling anyway).

    Skips when:
    - context_window is unknown (no denominator)
    - no TurnMetrics observed yet (first turn)
    - latest TurnMetrics predates the latest CompactionSummary (stale — we
      compacted since observing, so we don't know the current fill)
    - fewer than 6 messages have accumulated since the last compaction
      (compacting a tiny history is silly)
    """
    if context_window is None or context_window <= 0:
        return False, None
    last_metrics_idx: int | None = None
    last_metrics: TurnMetrics | None = None
    for i in range(len(history) - 1, -1, -1):
        if isinstance(history[i], TurnMetrics):
            last_metrics_idx, last_metrics = i, history[i]
            break
    if last_metrics is None:
        return False, None
    latest = _latest_compaction(history)
    if latest is not None and last_metrics_idx is not None and last_metrics_idx < latest[0]:
        return False, last_metrics.input_tokens
    since_start = len(history) - (latest[0] + 1) if latest is not None else len(history)
    if since_start < 6:
        return False, last_metrics.input_tokens
    fraction = last_metrics.input_tokens / context_window
    if fraction < threshold:
        return False, last_metrics.input_tokens
    return True, last_metrics.input_tokens


async def compact_session(
    *,
    conn: sqlite3.Connection,
    config: Config,
    agent: AgentConfig,
    session_id: str,
    reason: str,
    exclude_last: int = 0,
    provider_factory=None,
) -> AsyncIterator[RuntimeEvent]:
    """Summarize prior conversation and persist a CompactionSummary row.

    Yields: CompactionStartedEvent, then either CompactionCompletedEvent
    or CompactionFailedEvent.

    `exclude_last` is the number of tail messages to hold out of the summary
    input — used by the reactive path to exclude the just-appended user
    message (which should show up in the retry, not in the summary).
    """
    context_window = models.context_window_for(agent.model, agent.max_context_tokens)
    yield CompactionStartedEvent(
        reason=reason, context_window=context_window, model=agent.model
    )

    history = load_history(conn, session_id)
    latest = _latest_compaction(history)
    prior_summary = latest[1].text if latest is not None else None
    slice_idx = latest[0] + 1 if latest is not None else 0

    # Post-slice content that will be summarized. Also strip LLM-invisible kinds
    # so the summarizer doesn't waste tokens on telemetry rows, and elide old
    # oversized tool results exactly as a turn would — the summarizer must not
    # overflow on the very payloads elision keeps out of the turn's view.
    post_slice = [m for m in history[slice_idx:] if not isinstance(m, _LLM_EXCLUDED)]
    if agent.tool_result_max_bytes:
        post_slice = elide_tool_results(
            post_slice,
            keep_turns=agent.tool_result_keep_turns,
            elide_over=agent.tool_result_elide_over,
            max_bytes=agent.tool_result_max_bytes,
        )
    to_summarize: list[Message] = _rewrite_for_llm(post_slice)
    if exclude_last > 0:
        to_summarize = to_summarize[:-exclude_last]

    if not to_summarize:
        yield CompactionFailedEvent(
            code="other", message="nothing to summarize", reason=reason
        )
        return

    system = _SUMMARIZER_SYSTEM_PROMPT
    if prior_summary:
        system += (
            "\n\nPrior summary of context before the excerpt below "
            "(preserve information from it in your new summary):\n"
            + prior_summary
        )

    # Append a synthetic user turn asking for the summary. Without this,
    # message lists that end with an AssistantText leave the model waiting
    # for the "next" user turn — Gemini in particular returns empty text
    # rather than treating the system prompt's instruction as the ask.
    to_summarize = to_summarize + [
        UserText(
            text="Produce the summary now, as instructed in your system prompt."
        )
    ]

    provider_cfg = config.providers[agent.provider]
    # Resolve lazily so monkeypatching runtime.make_provider from tests works
    # (the default-arg pattern would capture the original function at
    # definition time).
    factory = provider_factory or make_provider
    provider = factory(
        provider_cfg.provider_type,
        api_key=provider_cfg.api_key,
        base_url=provider_cfg.base_url,
        read_timeout_seconds=provider_cfg.read_timeout_seconds,
    )

    summary_text = ""
    try:
        async for evt in provider.stream_turn(
            model=agent.model,
            system=system,
            messages=to_summarize,
            tools=[],
        ):
            if isinstance(evt, TextDelta):
                summary_text += evt.text
            # We intentionally do not forward the summarizer's own token
            # metrics or turn-end events — they'd be confusing telemetry
            # attributed to a "turn" that doesn't exist from the user's
            # perspective.
    except Exception as exc:  # noqa: BLE001
        code, message = classify_provider_error(exc)
        _log_error_traceback(
            f"[runtime] compaction failed for session {session_id} (code={code}, reason={reason}):"
        )
        yield CompactionFailedEvent(code=code, message=message, reason=reason)
        return

    summary_text = summary_text.strip()
    if not summary_text:
        yield CompactionFailedEvent(
            code="other", message="summarizer returned empty text", reason=reason
        )
        return

    summary_row_id = append_message(
        conn, session_id, CompactionSummary(text=summary_text, reason=reason)
    )
    yield CompactionCompletedEvent(
        summary=summary_text, reason=reason, row_id=summary_row_id
    )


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


# ---------------------------------------------------------------------------
# Turn progress (mine-capstone#1426)
# ---------------------------------------------------------------------------

# A provider call with no stream chunk for this long still gets a
# `model_tick`; a running tool gets a `tool_tick` at the same cadence. These
# prove liveness — a client runs its own clock between frames.
PROGRESS_TICK_S = 5.0
# While output does arrive, `model_tick` frames go out at most this often.
PROGRESS_MIN_INTERVAL_S = 2.0

ProgressCallback = Callable[[ProgressEvent], None]

# Yielded by _paced when the stream stayed quiet for a whole tick.
_TICK = object()
_STREAM_END = object()


class _StreamFailure:
    """An exception the pump task caught, carried to the consumer."""

    __slots__ = ("exc",)

    def __init__(self, exc: Exception) -> None:
        self.exc = exc


async def _paced(stream: AsyncIterator[Any], interval: float) -> AsyncIterator[Any]:
    """`stream`'s items, plus `_TICK` whenever `interval` seconds pass with none.

    The stream runs to completion inside ONE pump task, so an SDK's
    `async with` blocks and cancel scopes open and close in the same task.
    An exception it raises is re-raised here unchanged, so the caller's
    retry/classify path sees exactly what it saw before. Closing this
    generator (normal end, error, stop) cancels the pump and lets the
    stream unwind."""
    queue: asyncio.Queue = asyncio.Queue()

    async def pump() -> None:
        try:
            async for item in stream:
                queue.put_nowait(item)
        except Exception as exc:  # noqa: BLE001 — handed to the consumer
            queue.put_nowait(_StreamFailure(exc))
        else:
            queue.put_nowait(_STREAM_END)

    task = asyncio.ensure_future(pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield _TICK
                continue
            if item is _STREAM_END:
                return
            if isinstance(item, _StreamFailure):
                raise item.exc
            yield item
    finally:
        if not task.done():
            task.cancel()
            # Let the stream close its connection, but never hang a stop on
            # a stuck SDK.
            await asyncio.wait({task}, timeout=5.0)


async def _await_with_ticks(
    coro: Any, interval: float, on_tick: Callable[[], None]
) -> Any:
    """Await `coro` in its own task, calling `on_tick` every `interval`
    seconds until it finishes. Cancelling the caller (a `stop`) cancels it,
    exactly as awaiting it directly would."""
    task = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=interval)
            if done:
                return task.result()
            on_tick()
    finally:
        if not task.done():
            task.cancel()


class _ModelCallProgress:
    """Cumulative counters for one provider call, folded into `model_*`
    progress frames."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.sent = self.started
        self.reasoning_chars = 0
        self.text_chars = 0
        self.tool_args_chars = 0
        self.tool: str | None = None
        self.activity = "waiting"
        self.dirty = False

    def note(self, evt: Any) -> None:
        if isinstance(evt, TextDelta):
            self.text_chars += len(evt.text)
            self.activity = "writing"
        elif isinstance(evt, ThinkingDelta):
            self.reasoning_chars += len(evt.text)
            self.activity = "thinking"
        elif isinstance(evt, StreamActivity):
            if evt.kind == "reasoning":
                self.reasoning_chars += evt.chars
                self.activity = "thinking"
            elif evt.kind == "tool_args":
                self.tool_args_chars += evt.chars
                self.tool = evt.tool or self.tool
                self.activity = "tool_call"
            else:
                return
        elif isinstance(evt, ToolCallEvent):
            # Providers that deliver a call whole, with no argument stream.
            self.tool = evt.name or self.tool
            self.activity = "tool_call"
        else:
            return
        self.dirty = True

    def fields(self) -> dict[str, Any]:
        return {
            "activity": self.activity,
            "tool": self.tool if self.activity == "tool_call" else None,
            "reasoning_chars": self.reasoning_chars,
            "text_chars": self.text_chars,
            "tool_args_chars": self.tool_args_chars,
        }

# Advisory per-session effort presets (mine-capstone#557/#568): clients may
# put `effort: "medium" | "high"` in session-create metadata. `medium` IS
# the baseline (listed so the accepted vocabulary is explicit); `high` buys
# deeper work per user turn — a larger output budget and a higher tool-loop
# ceiling. Presets only ever RAISE the agent's configured budgets (max(),
# below), and unknown/absent values fall through to the defaults, so a
# client that sends nothing gets exactly today's behavior.
EFFORT_PRESETS: dict[str, dict[str, int]] = {
    "medium": {},
    "high": {"max_output_tokens": 8192, "max_iterations": 32},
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
    max_tokens: int | None = None,
    client_timezone: str | None = None,
    speed: str | None = None,
    client_message_id: str | None = None,
    progress: ProgressCallback | None = None,
) -> AsyncIterator[RuntimeEvent]:
    """Persist the user message, then drive the model → tools → model loop.

    The loop terminates when the model stops calling tools (natural end),
    when it has made `max_iterations` provider calls (`stop_reason
    "max_iterations"`), or when the cumulative token budget (input + output
    summed across iterations of THIS turn — compaction is not counted)
    exceeds `max_tokens` — whichever comes first.

    `max_iterations=None` (every production caller) means the agent's
    configured `max_iterations`; see `_resolve_max_iterations` for how a
    session may raise it. Budget precedence: explicit `max_tokens` arg >
    agent.max_turn_tokens > DEFAULT_TURN_TOKEN_BUDGET.

    `client_timezone` is the IANA zone name the client supplied on this
    turn's `user_message` frame (or None/invalid → UTC). Used for the
    DateMarker comparison and the Environment stanza's "today's date"
    line. Falls back to UTC via `_coerce_tz`.

    `client_message_id` is the client's id for this user message (the
    `user_message` command's field); it is stored on the `UserText` row so
    the client can later name this turn to `rewind` or `fork`.

    `progress`, when given, receives a `ProgressEvent` whenever a provider
    call or tool starts, ticks or ends (mine-capstone#1426) — a side
    channel, so the yielded event sequence is the same with or without it.
    A callback that raises is logged and ignored.
    """

    # Late-bound default: resolve the module attribute at call time so tests
    # can inject a stub via `runtime.make_provider` (the def-time default
    # captured the original function and silently ignored that patch).
    if provider_factory is None:
        provider_factory = make_provider

    # Advisory per-session model/effort (mine-capstone#568): overrides come
    # from session-create metadata; the effort preset only ever raises the
    # configured budgets. The agent's max_context_tokens override describes
    # its CONFIGURED model — for a session-overridden model, fall back to
    # the table. Resolved BEFORE the compaction check so the threshold uses
    # the context window of the model this turn will actually call.
    model, effort_preset = _session_overrides(conn, session_id, agent)
    max_output_tokens = max(
        agent.max_output_tokens or 4096, effort_preset.get("max_output_tokens", 0)
    )
    max_iterations = _resolve_max_iterations(agent, max_iterations, effort_preset)
    context_window = models.context_window_for(
        model, agent.max_context_tokens if model == agent.model else None
    )

    # Resolve the effective budget once at turn start.
    effective_budget = (
        max_tokens
        if max_tokens is not None
        else (agent.max_turn_tokens if agent.max_turn_tokens is not None else DEFAULT_TURN_TOKEN_BUDGET)
    )

    # Proactive compaction: check before persisting the user message so that
    # message ends up as the FIRST post-compaction turn — cleaner semantics
    # than "user message, intervening compaction, then a turn."
    compaction_used = False
    pre_history = load_history(conn, session_id)
    should_compact, last_input_tokens = _should_compact_proactive(
        pre_history, agent.compaction_threshold, context_window
    )
    if should_compact:
        reason = f"auto:threshold({last_input_tokens}/{context_window})"
        if agent.compaction_enabled:
            success = False
            async for evt in compact_session(
                conn=conn, config=config, agent=agent, session_id=session_id,
                reason=reason, provider_factory=provider_factory,
            ):
                yield evt
                if isinstance(evt, CompactionCompletedEvent):
                    success = True
            if success:
                compaction_used = True
        else:
            yield CompactionSkippedEvent(
                reason=f"disabled:{reason}",
                input_tokens=last_input_tokens,
                context_window=context_window,
            )

    # Date-change marker: if this is a conversational session and the
    # calendar date (in the client's zone) differs from the previous
    # UserText's date, insert a DateMarker before the new user turn.
    # Model sees "[system notification: time has passed…]" via
    # `_rewrite_for_llm`; clients see a `DateMarker` row in history + a
    # `date_marker` wire event. See docs/sessions.md.
    date_marker_evt = _maybe_insert_date_marker(
        conn, session_id, client_tz=client_timezone
    )
    if date_marker_evt is not None:
        yield date_marker_evt

    append_message(
        conn, session_id, UserText(text=user_text, client_message_id=client_message_id)
    )

    provider_cfg = config.providers[agent.provider]
    provider = provider_factory(
        provider_cfg.provider_type,
        api_key=provider_cfg.api_key,
        base_url=provider_cfg.base_url,
        read_timeout_seconds=provider_cfg.read_timeout_seconds,
    )
    speed_options = resolve_speed_options(
        agent, provider_cfg.provider_type, speed
    )
    skills_for_session = loaded_skills(session_id)
    # The session's tool policy (create metadata `tool_policy`, see
    # ark/tools.py): the built-ins it may be offered, or None for all of
    # them. Fixed at creation, so one read covers the turn; tools.execute
    # checks it again from ToolContext.metadata on every call.
    session_builtins = tools.session_builtins(session_metadata(conn, session_id))
    project = session_project(conn, session_id)

    last_stop_reason: str | None = None
    turn_started = time.monotonic()

    def _progress(phase: str, step: int, started: float, **fields: Any) -> None:
        if progress is None:
            return
        now = time.monotonic()
        try:
            progress(
                ProgressEvent(
                    phase=phase,
                    iteration=step,
                    max_iterations=max_iterations,
                    elapsed_ms=int((now - started) * 1000),
                    turn_elapsed_ms=int((now - turn_started) * 1000),
                    **fields,
                )
            )
        except Exception:  # noqa: BLE001 — a liveness frame never ends a turn
            _log_error_traceback(
                f"[runtime] progress callback failed in session {session_id}:"
            )

    def _model_tick(step: int, call: _ModelCallProgress) -> None:
        call.sent = time.monotonic()
        call.dirty = False
        _progress("model_tick", step, call.started, **call.fields())

    def _llm_request() -> tuple[list[Message], str]:
        """(messages, system prompt) for the next provider call, rebuilt from
        durable history every time so injected mid-turn input and a
        just-written CompactionSummary are both picked up."""
        history = load_history(conn, session_id)
        # Slice for the LLM's message list at the latest CompactionSummary:
        # everything before it has been summarized and folded into the system
        # prompt below. SessionContext is timeless (persona-layer) and drawn
        # from the FULL history, not the slice.
        contexts = [m for m in history if isinstance(m, SessionContext)]
        latest = _latest_compaction(history)
        compaction_text: str | None = None
        if latest is not None:
            compaction_text = latest[1].text
            slice_history = history[latest[0] + 1:]
        else:
            slice_history = history
        messages = [m for m in slice_history if not isinstance(m, _LLM_EXCLUDED)]
        # Elide BEFORE the DateMarker/project rewrite: elision counts user
        # turns, and the rewrite's synthetic UserTexts must not count as turn
        # boundaries.
        if agent.tool_result_max_bytes:
            messages = elide_tool_results(
                messages,
                keep_turns=agent.tool_result_keep_turns,
                elide_over=agent.tool_result_elide_over,
                max_bytes=agent.tool_result_max_bytes,
            )
        messages = _rewrite_for_llm(messages)
        system = system_prompt(
            agent, contexts, project=project, compaction_summary=compaction_text,
            client_timezone=client_timezone,
        )
        return messages, system

    tokens_used = 0  # cumulative input+output across THIS turn's iterations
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
                injected_id = append_message(
                    conn,
                    session_id,
                    UserText(
                        text=queued["text"],
                        mid_turn=True,
                        client_message_id=queued["client_message_id"],
                    ),
                )
                yield UserMessageInjected(
                    text=queued["text"],
                    client_message_id=queued["client_message_id"],
                    row_id=injected_id,
                )
        turn_messages, system = _llm_request()
        active = tools.active_schemas(agent, skills_for_session, session_builtins)
        pending_tool_calls: list[ToolCallEvent] = []
        turn_text = ""

        attempt = 0
        emitted_any = False
        text_saved = False
        step = iteration + 1
        call = _ModelCallProgress()
        _progress("model_start", step, call.started)
        while True:
            events = None
            try:
                # Paced (mine-capstone#1426): a quiet stream still yields a
                # _TICK every PROGRESS_TICK_S, so a long think or a long
                # tool-call write is visible as progress.
                events = _paced(
                    provider.stream_turn(
                        model=model,
                        system=system,
                        messages=turn_messages,
                        tools=active,
                        # Per-response output cap the provider gets on THIS
                        # call (SDK-level `max_tokens` kwarg). Distinct from
                        # `max_tokens` on run_user_turn (whole-turn budget).
                        max_tokens=max_output_tokens,
                        prompt_caching=agent.prompt_caching,
                        speed_options=speed_options,
                    ),
                    PROGRESS_TICK_S,
                )
                async for evt in events:
                    if evt is _TICK:
                        _model_tick(step, call)
                        continue
                    call.note(evt)
                    if (
                        call.dirty
                        and time.monotonic() - call.sent >= PROGRESS_MIN_INTERVAL_S
                    ):
                        _model_tick(step, call)
                    if isinstance(evt, StreamActivity):
                        # Not client-visible output: never yielded, and it
                        # must not block the retry below.
                        continue
                    emitted_any = True
                    if isinstance(evt, TextDelta):
                        turn_text += evt.text
                        yield evt
                    elif isinstance(evt, ThinkingDelta):
                        yield evt
                    elif isinstance(evt, ToolCallEvent):
                        # Live tool_call events go out without row_id: the row
                        # is persisted at TurnEnd (below), preserving the DB
                        # ordering (AssistantText before ToolCall in `seq`)
                        # provider adapters rely on. Clients dedupe against the
                        # persisted-row events (assistant_message, tool_result).
                        pending_tool_calls.append(evt)
                        yield evt
                    elif isinstance(evt, TurnUsageEvent):
                        metrics_id = append_message(
                            conn,
                            session_id,
                            TurnMetrics(
                                input_tokens=evt.input_tokens,
                                output_tokens=evt.output_tokens,
                                model=evt.model or model,
                                cached_input_tokens=evt.cached_input_tokens,
                                cache_write_tokens=evt.cache_write_tokens,
                                ttft_ms=evt.ttft_ms,
                                duration_ms=evt.duration_ms,
                            ),
                        )
                        tokens_used += evt.input_tokens + evt.output_tokens
                        # Re-emit with the known context_window so the client
                        # can show a percentage. row_id lets clients advance
                        # their durable cursor from the live stream.
                        yield TurnUsageEvent(
                            input_tokens=evt.input_tokens,
                            output_tokens=evt.output_tokens,
                            model=evt.model or model,
                            context_window=context_window,
                            cached_input_tokens=evt.cached_input_tokens,
                            cache_write_tokens=evt.cache_write_tokens,
                            row_id=metrics_id,
                            ttft_ms=evt.ttft_ms,
                            duration_ms=evt.duration_ms,
                        )
                    elif isinstance(evt, AssistantTurnEnd):
                        last_stop_reason = evt.stop_reason
                        text_id: int | None = None
                        if turn_text:
                            text_id = append_message(
                                conn, session_id, AssistantText(text=turn_text)
                            )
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
                        yield AssistantTurnEnd(
                            text=turn_text,
                            stop_reason=evt.stop_reason,
                            row_id=text_id,
                        )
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
                    call = _ModelCallProgress()
                    _progress("model_start", step, call.started, attempt=attempt + 1)
                    await asyncio.sleep(RATE_LIMIT_BACKOFF_SECONDS[attempt])
                    attempt += 1
                    continue
                if (
                    code == "context_too_long"
                    and not compaction_used
                    and agent.compaction_enabled
                    and iteration == 0
                    and not emitted_any
                ):
                    # Reactive compaction: only at turn start, where the last
                    # row is this turn's own UserText. Mid-tool-loop
                    # compaction would cut across an unmatched
                    # ToolCall/ToolResult boundary, and a mid-turn injected
                    # message is not the turn's opening row.
                    rows = load_history(conn, session_id)
                    last = rows[-1] if rows else None
                    if isinstance(last, UserText) and not last.mid_turn:
                        # Rewind the user message so the CompactionSummary
                        # lands BEFORE it (the retry's slice must still see
                        # it), then re-append it as the first post-summary
                        # turn — whether or not compaction succeeded, so the
                        # session stays consistent for the RunError below.
                        conn.execute(
                            "DELETE FROM messages WHERE session_id = ? AND seq = "
                            "(SELECT MAX(seq) FROM messages WHERE session_id = ?)",
                            (session_id, session_id),
                        )
                        compaction_used = True
                        success = False
                        async for c_evt in compact_session(
                            conn=conn, config=config, agent=agent,
                            session_id=session_id,
                            reason="reactive:context_too_long",
                            provider_factory=provider_factory,
                        ):
                            yield c_evt
                            if isinstance(c_evt, CompactionCompletedEvent):
                                success = True
                        append_message(
                            conn,
                            session_id,
                            UserText(
                                text=last.text,
                                client_message_id=last.client_message_id,
                            ),
                        )
                        if success:
                            # Retry this same iteration with the compacted
                            # history.
                            turn_messages, system = _llm_request()
                            call = _ModelCallProgress()
                            _progress("model_start", step, call.started)
                            continue
                if turn_text and not text_saved:
                    # Mid-stream failure: the client already rendered this
                    # text delta by delta. Persist it BEFORE the error row so
                    # history (and the model's next turn) holds what the user
                    # saw instead of losing it (mine-capstone#1413). Tool
                    # calls from the broken stream are NOT kept — a ToolCall
                    # without its ToolResult would poison the history.
                    append_message(conn, session_id, AssistantText(text=turn_text))
                _log_error_traceback(
                    f"[runtime] turn error in session {session_id} (code={code}):"
                )
                err_id = append_message(
                    conn, session_id, RunError(code=code, message=message)
                )
                yield RunErrorEvent(code=code, message=message, row_id=err_id)
                yield RunEnd(
                    stop_reason=f"error:{code}",
                    iterations=iteration + 1,
                    max_iterations=max_iterations,
                )
                return
            finally:
                if events is not None:
                    await events.aclose()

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
        for index, tc in enumerate(pending_tool_calls, start=1):
            # Clear any stale attachments before dispatch; the tool may append
            # fresh entries via `current_context().pending_attachments` (see
            # the view_media built-in). We drain after execute returns.
            ctx.pending_attachments = []
            if tc.truncated:
                # The output limit cut the argument JSON (mine-capstone#1413).
                # Running the tool with `{}` fails confusingly and the model
                # retries the same oversized call, burning iterations — say
                # what happened instead, and never execute.
                output, is_error = TRUNCATED_TOOL_CALL_MESSAGE, True
            elif progress is None:
                output, is_error = await tools.execute(tc.name, tc.input, ctx=ctx)
            else:
                tool_started = time.monotonic()
                tool_fields = {
                    "tool": tc.name,
                    "call_id": tc.id,
                    "tool_index": index,
                    "tool_count": len(pending_tool_calls),
                }
                _progress("tool_start", step, tool_started, **tool_fields)
                output, is_error = await _await_with_ticks(
                    tools.execute(tc.name, tc.input, ctx=ctx),
                    PROGRESS_TICK_S,
                    lambda: _progress("tool_tick", step, tool_started, **tool_fields),
                )
                _progress(
                    "tool_end", step, tool_started,
                    duration_ms=int((time.monotonic() - tool_started) * 1000),
                    error=bool(is_error),
                    **tool_fields,
                )
            attachments = list(ctx.pending_attachments or [])
            ctx.pending_attachments = []
            result_id = append_message(
                conn,
                session_id,
                ToolResult(
                    call_id=tc.id, output=output, is_error=is_error,
                    name=tc.name, attachments=attachments,
                ),
            )
            yield ToolResultEvent(
                call_id=tc.id, output=output, is_error=is_error, row_id=result_id
            )

        # Budget check between iterations. At least one iteration always runs
        # (the check happens AFTER the first iteration's TurnMetrics lands);
        # runaway loops are cut off at the boundary between iterations. Runs
        # alongside the max_iterations ceiling — whichever trips first.
        if tokens_used >= effective_budget:
            message = (
                f"turn used {tokens_used} cumulative input+output tokens; "
                f"budget was {effective_budget}"
            )
            budget_err_id = append_message(
                conn, session_id,
                RunError(code="token_budget_exceeded", message=message),
            )
            yield RunErrorEvent(
                code="token_budget_exceeded",
                message=message,
                row_id=budget_err_id,
            )
            yield RunEnd(
                stop_reason="error:token_budget_exceeded",
                iterations=iteration + 1,
                max_iterations=max_iterations,
            )
            return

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

    Events corresponding to a persisted `messages` row carry `event_id`
    (matching `messages.id`) so downstream clients can maintain a durable
    cursor across the live WS and REST catch-up paths. Ephemeral events
    (TextDelta, ThinkingDelta, RunEnd, lifecycle-only compaction frames,
    the outer-catch error path) omit `event_id` — the client contract is
    "no event_id → don't advance cursor."
    """

    if isinstance(evt, TextDelta):
        return {"type": "assistant_delta", "text": evt.text}
    if isinstance(evt, ThinkingDelta):
        return {"type": "thinking", "delta": evt.text}
    if isinstance(evt, AssistantTurnEnd):
        out = {"type": "assistant_message", "text": evt.text}
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        return out
    if isinstance(evt, ToolCallEvent):
        # Live tool_call frames are persisted at TurnEnd, so no event_id at
        # the point they go out. Clients dedupe on the tool-call correlation
        # id (`id`, matching the eventual tool_result frame's `id`), or fall
        # back to catch-up for the durable identity.
        wire = {"type": "tool_call", "id": evt.id, "name": evt.name, "input": evt.input}
        if evt.truncated:
            # Additive: only present on a call the loop refused to execute.
            wire["truncated"] = True
        return wire
    if isinstance(evt, ToolResultEvent):
        out = {
            "type": "tool_result",
            "id": evt.call_id,
            "output": evt.output,
            "error": evt.is_error,
        }
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        return out
    if isinstance(evt, TurnUsageEvent):
        out = {
            "type": "turn_usage",
            "input_tokens": evt.input_tokens,
            "output_tokens": evt.output_tokens,
            "model": evt.model,
            "context_window": evt.context_window,
            "cached_input_tokens": evt.cached_input_tokens,
            "cache_write_tokens": evt.cache_write_tokens,
        }
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        if evt.ttft_ms is not None:
            out["ttft_ms"] = evt.ttft_ms
        if evt.duration_ms is not None:
            out["duration_ms"] = evt.duration_ms
        return out
    if isinstance(evt, RunErrorEvent):
        out = {"type": "error", "code": evt.code, "message": evt.message}
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        return out
    if isinstance(evt, CompactionStartedEvent):
        return {
            "type": "compaction_started",
            "reason": evt.reason,
            "input_tokens": evt.input_tokens,
            "context_window": evt.context_window,
            "model": evt.model,
        }
    if isinstance(evt, CompactionCompletedEvent):
        out = {
            "type": "compaction_completed",
            "summary": evt.summary,
            "reason": evt.reason,
        }
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        return out
    if isinstance(evt, CompactionFailedEvent):
        return {
            "type": "compaction_failed",
            "code": evt.code,
            "message": evt.message,
            "reason": evt.reason,
        }
    if isinstance(evt, CompactionSkippedEvent):
        return {
            "type": "compaction_skipped",
            "reason": evt.reason,
            "input_tokens": evt.input_tokens,
            "context_window": evt.context_window,
        }
    if isinstance(evt, DateMarkerEvent):
        out = {
            "type": "date_marker",
            "from_date": evt.from_date,
            "to_date": evt.to_date,
            "elapsed_days": evt.elapsed_days,
            "timezone": evt.timezone,
        }
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        return out
    if isinstance(evt, RunEnd):
        wire: dict = {"type": "done", "stop_reason": evt.stop_reason}
        # Additive (mine-capstone#1423): present whenever the loop knows them.
        if evt.iterations is not None:
            wire["iterations"] = evt.iterations
        if evt.max_iterations is not None:
            wire["max_iterations"] = evt.max_iterations
        return wire
    if isinstance(evt, ProgressEvent):
        # Ephemeral (mine-capstone#1426): no event_id; unset fields omitted.
        progress_wire: dict = {"type": "progress"}
        for key, value in asdict(evt).items():
            if value is not None:
                progress_wire[key] = value
        return progress_wire
    if isinstance(evt, UserMessageInjected):
        out = {
            "type": "user_message_injected",
            "client_message_id": evt.client_message_id,
            "text": evt.text,
        }
        if evt.row_id is not None:
            out["event_id"] = evt.row_id
        return out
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
    max_tokens: int | None = None,
    client_timezone: str | None = None,
    speed: str | None = None,
    client_message_id: str | None = None,
) -> None:
    """Drive a user turn and publish each event to the broker.

    Every event is tagged with `session_id` and `agent_name` so subscribers
    (per-session or global) can route. Use this from any code path that wants
    a turn's events visible to connected clients — the unified WS handler,
    the scheduler, etc.

    `max_tokens` overrides the per-turn token budget for this call. When None
    (the default), the resolution falls back to agent.max_turn_tokens, then
    DEFAULT_TURN_TOKEN_BUDGET.

    `client_timezone` is the IANA zone the client supplied on the
    `user_message` frame (or None → UTC fallback); `client_message_id` is the
    frame's id for this message, stored on its `UserText`. See
    `run_user_turn`.
    """

    task = asyncio.current_task()
    if task is not None:
        _active_turns[session_id] = task

    def publish_progress(evt: ProgressEvent) -> None:
        frame = event_to_wire(evt)
        frame["session_id"] = session_id
        frame["agent_name"] = agent.name
        broker.publish(session_id, frame)

    try:
        async for evt in run_user_turn(
            conn=conn,
            config=config,
            agent=agent,
            session_id=session_id,
            user_text=user_text,
            max_tokens=max_tokens,
            client_timezone=client_timezone,
            speed=speed,
            client_message_id=client_message_id,
            progress=publish_progress,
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
        # that escapes (programming errors, broker failures, etc.). We persist
        # this as a RunError too — same shape as the in-turn error path — so
        # the error carries a durable event_id and shows up in /history and
        # catch-up. Closes the "no event_id → cursor stalls" gap for the
        # rare-but-real class of unhandled escapes.
        _log_error_traceback(
            f"[runtime] unhandled error in run_and_publish for session {session_id}:"
        )
        wire_msg = _format_provider_error_message(e, type(e).__name__, str(e))
        try:
            err_id = append_message(
                conn, session_id, RunError(code="other", message=wire_msg)
            )
        except Exception:  # noqa: BLE001
            # Best-effort: if even the DB write fails, publish without an id
            # rather than dropping the error frame entirely.
            err_id = None
        frame = {
            "type": "error",
            "session_id": session_id,
            "agent_name": agent.name,
            "code": "other",
            "message": wire_msg,
        }
        if err_id is not None:
            frame["event_id"] = err_id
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
