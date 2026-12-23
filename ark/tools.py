"""Built-in tools available to every agent, plus the tool-execution machinery.

Tools are kwargs-style callables. Anything they need from the runtime (the agent
they're running for, the session id, the DB connection, the live broker) comes
via `current_context()` — a contextvar set by the runtime just before dispatch.

A session may carry a tool policy (create-session metadata `tool_policy`) that
turns built-ins off for its whole life — see "Per-session tool policy" below.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import signal
import sqlite3
import subprocess
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .shell_guard import detach_reason
from .types import ToolSchema

if TYPE_CHECKING:
    from .config import AgentConfig, Config


# ---------------------------------------------------------------------------
# Tool context (set by the runtime before dispatch; read by tools that need it)
# ---------------------------------------------------------------------------


@dataclass
class ToolContext:
    conn: sqlite3.Connection
    config: "Config"
    agent: "AgentConfig"
    session_id: str
    cwd: Path
    loaded_skills: set[str]  # mutable set of skill names loaded for this session
    # Client-supplied session metadata (create_session `metadata`): the same
    # unforgeable server-side channel as session_id — never model-visible.
    # Skills read per-session capabilities from here (e.g. a callback pair).
    metadata: dict | None = None
    # Scratchpad a tool can append media attachments to during its invocation.
    # The runtime drains this list into the ToolResult's `attachments` field
    # after the tool returns, then clears it. See the view_media built-in.
    # Each entry: {"type": "image" | "pdf" | ..., "path": "...", "mime": "..."}.
    pending_attachments: list[dict] | None = None


_context: ContextVar[ToolContext] = ContextVar("ark_tool_context")


def current_context() -> ToolContext:
    return _context.get()


class ToolError(Exception):
    pass


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------


@dataclass
class BuiltinTool:
    schema: ToolSchema
    fn: Callable[..., Any]
    is_async: bool = False


BUILTINS: dict[str, BuiltinTool] = {}


def _register(schema: ToolSchema, fn: Callable[..., Any], is_async: bool = False) -> None:
    BUILTINS[schema.name] = BuiltinTool(schema=schema, fn=fn, is_async=is_async)


# ---------------------------------------------------------------------------
# File / shell tools
# ---------------------------------------------------------------------------


def _read_file(*, path: str) -> str:
    p = Path(path).expanduser()
    try:
        return p.read_text()
    except (FileNotFoundError, IsADirectoryError, PermissionError) as e:
        raise ToolError(str(e))


def _write_file(*, path: str, content: str) -> str:
    p = Path(path).expanduser().resolve()
    # An agent must not be able to scribble into *other* agents' workspaces.
    # (run_command is intentionally exempt — it's the shell escape hatch.)
    ctx = current_context()
    for other_name, other_agent in ctx.config.agents.items():
        if other_name == ctx.agent.name:
            continue
        other_ws = Path(other_agent.workspace).resolve()
        try:
            p.relative_to(other_ws)
        except ValueError:
            continue
        raise ToolError(
            f"refusing to write to another agent's workspace "
            f"({other_name!r} owns {other_ws})"
        )
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return f"wrote {len(content)} bytes to {p}"


def _list_files(*, path: str = ".", pattern: str | None = None) -> str:
    p = Path(path).expanduser()
    if not p.exists():
        raise ToolError(f"path not found: {p}")
    if p.is_file():
        return str(p)
    entries = sorted(p.iterdir())
    if pattern:
        entries = [e for e in entries if fnmatch.fnmatch(e.name, pattern)]
    if not entries:
        return "(empty)"
    return "\n".join(f"{e.name}{'/' if e.is_dir() else ''}" for e in entries)


# session_id -> in-flight run_command processes, so `stop` can terminate
# them (mine-capstone#485). Task cancellation alone cannot: the command runs
# in a to_thread worker, and cancelling the awaiting task leaves the thread
# — and the subprocess — running to its timeout.
_active_procs: dict[str, set[subprocess.Popen]] = {}
_KILL_GRACE_S = 5.0


def _kill_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass


def _escalate(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        _kill_group(proc, signal.SIGKILL)


def stop_session_commands(session_id: str) -> int:
    """SIGTERM the process group of every in-flight run_command for the
    session, escalating to SIGKILL after a grace period (the design note's
    kill discipline). Returns the number of processes signalled. Safe from
    the event loop: signalling is instant, escalation rides a timer thread.
    """

    procs = [p for p in _active_procs.get(session_id, set()) if p.poll() is None]
    for proc in procs:
        _kill_group(proc, signal.SIGTERM)
        timer = threading.Timer(_KILL_GRACE_S, _escalate, args=(proc,))
        timer.daemon = True
        timer.start()
    return len(procs)


_DETACH_TEACHING = (
    "run_command runs in the foreground for up to 600 s and may not leave a "
    "process behind: {reason} would detach it, so it would outlive the turn "
    "and ignore Stop. Nothing was started. For long jobs, chunk the work into "
    "commands that each finish (raise timeout_seconds up to 600), run parallel "
    "steps as `a & b & wait`, or ask MineAI for a bulk tool. If the `&` is part "
    "of a URL or an argument, quote it."
)


def _run_command(*, command: str, timeout_seconds: float = 60) -> str:
    # Refuse before spawning (mine-capstone#1418): `stop` and the timeout
    # kill the process group, which setsid/nohup/a background `&` escape.
    reason = detach_reason(command)
    if reason:
        raise ToolError(_DETACH_TEACHING.format(reason=reason))
    timeout = min(float(timeout_seconds), 600)
    ctx = _context.get(None)
    session_id = ctx.session_id if ctx is not None else None
    # start_new_session: own process group, so stop/timeout kills the whole
    # tree (shell + children), not just the shell.
    proc = subprocess.Popen(
        command,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if session_id is not None:
        _active_procs.setdefault(session_id, set()).add(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        _kill_group(proc, signal.SIGTERM)
        try:
            proc.communicate(timeout=_KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            _kill_group(proc, signal.SIGKILL)
            proc.communicate()
        raise ToolError(f"command timed out after {timeout}s") from e
    finally:
        if session_id is not None:
            _active_procs.get(session_id, set()).discard(proc)
    parts = []
    if stdout:
        parts.append(f"--- stdout ---\n{stdout.rstrip()}")
    if stderr:
        parts.append(f"--- stderr ---\n{stderr.rstrip()}")
    parts.append(f"exit code: {proc.returncode}")
    return "\n".join(parts)


_register(
    ToolSchema(
        name="read_file",
        description="Read the full contents of a file from disk.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    ),
    _read_file,
)

_register(
    ToolSchema(
        name="write_file",
        description="Write content to a file (overwrites existing). Creates parent dirs.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    ),
    _write_file,
)

_register(
    ToolSchema(
        name="list_files",
        description="List files and directories at the given path. Optional glob pattern filters by name.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "."},
                "pattern": {"type": "string"},
            },
        },
    ),
    _list_files,
)

_register(
    ToolSchema(
        name="run_command",
        description=(
            "Run a shell command and return stdout, stderr, and exit code. "
            "Runs in the foreground (default 60 s, max 600 s): detaching "
            "(setsid, nohup, disown, screen, tmux, systemd-run, crontab, at, "
            "a background `&` without `wait`) is rejected."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_seconds": {"type": "number", "default": 60},
            },
            "required": ["command"],
        },
    ),
    _run_command,
)


# ---------------------------------------------------------------------------
# Internet: search + URL fetch
# ---------------------------------------------------------------------------


# search_web provider -> the vendor block that holds its API key.
_SEARCH_VENDOR_BLOCKS = {"brave": "brave_search", "tavily": "tavily"}


def _search_web_provider(tools_cfg: dict) -> str:
    search_cfg = tools_cfg.get("search_web") or {}
    return (search_cfg.get("provider") or "brave").lower()


def search_web_readiness(tools_cfg: dict | None) -> dict:
    """Operator-facing readiness of `search_web` (GET /tools/readiness).

    Config only — no network call, no credit spend, and never the key
    itself: `configured` is true when the selected provider's vendor block
    carries a non-empty `api_key`.
    """
    tools_cfg = tools_cfg or {}
    provider = _search_web_provider(tools_cfg)
    block = _SEARCH_VENDOR_BLOCKS.get(provider)
    api_key = (tools_cfg.get(block) or {}).get("api_key") if block else None
    return {"configured": bool(api_key), "provider": provider}


# --- search_web call policy (opt-in; all default off) ------------------------
#
# tools.search_web.min_interval_seconds  process-wide spacing between provider
#                                        calls (Brave's free plan: 1 req/s)
# tools.search_web.max_retries           retries of an HTTP 429 that is a RATE
#                                        limit (never a used-up quota)
# tools.search_web.max_retry_wait_seconds  longest Retry-After honoured (10)
# tools.search_web.cache_ttl_seconds     identical (provider, query, count)
#                                        searches answered from memory

_SEARCH_CACHE_MAX = 256
_search_cache: "dict[tuple, tuple[float, str]]" = {}
_search_slot_lock = threading.Lock()
_search_next_slot = 0.0
# Indirection so tests can observe waits without sleeping.
_search_sleep = asyncio.sleep
_search_clock = None  # None → time.monotonic


def _search_now() -> float:
    import time as _time

    return (_search_clock or _time.monotonic)()


def _reset_search_state() -> None:
    """Forget cached results and the spacing slot (tests, config reloads)."""
    global _search_next_slot
    _search_cache.clear()
    with _search_slot_lock:
        _search_next_slot = 0.0


@dataclass
class _SearchPolicy:
    min_interval: float = 0.0
    max_retries: int = 0
    max_retry_wait: float = 10.0
    cache_ttl: float = 0.0


def _search_policy(tools_cfg: dict) -> _SearchPolicy:
    cfg = tools_cfg.get("search_web") or {}
    try:
        return _SearchPolicy(
            min_interval=max(0.0, float(cfg.get("min_interval_seconds") or 0)),
            max_retries=max(0, int(cfg.get("max_retries") or 0)),
            max_retry_wait=max(0.0, float(cfg.get("max_retry_wait_seconds", 10) or 0)),
            cache_ttl=max(0.0, float(cfg.get("cache_ttl_seconds") or 0)),
        )
    except (TypeError, ValueError) as e:
        raise ToolError(f"search_web misconfigured: {e}")


async def _search_wait_turn(policy: _SearchPolicy) -> None:
    """Reserve the next provider slot (process-wide) and sleep until it."""
    global _search_next_slot
    if policy.min_interval <= 0:
        return
    with _search_slot_lock:
        now = _search_now()
        slot = max(now, _search_next_slot)
        _search_next_slot = slot + policy.min_interval
    wait = slot - now
    if wait > 0:
        await _search_sleep(wait)


def _search_cache_key(provider: str, query: str, count: int) -> tuple:
    return (provider, " ".join(query.split()).casefold(), count)


def _search_cache_get(key: tuple) -> str | None:
    hit = _search_cache.get(key)
    if hit is None:
        return None
    expires, text = hit
    if expires <= _search_now():
        _search_cache.pop(key, None)
        return None
    return text


def _search_cache_put(key: tuple, text: str, ttl: float) -> None:
    if len(_search_cache) >= _SEARCH_CACHE_MAX:
        # Oldest insertion first (dicts keep insertion order).
        _search_cache.pop(next(iter(_search_cache)))
    _search_cache[key] = (_search_now() + ttl, text)


def _header_seconds(value: str | None) -> float | None:
    """Seconds from a Retry-After / first X-RateLimit-Reset value (delta form
    only — an HTTP-date is ignored)."""
    if not value:
        return None
    first = value.split(",")[0].strip()
    try:
        return max(0.0, float(first))
    except ValueError:
        return None


def _json_or_none(r) -> dict | None:
    try:
        data = r.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _search_quota(provider: str, r) -> dict | None:
    """Facts about a used-up plan quota, or None when the error is not one.
    A quota is never retried: it does not come back for hours or days."""
    if provider == "tavily":
        # Tavily: 432 plan limit, 433 pay-as-you-go limit.
        return {} if r.status_code in (432, 433) else None
    if r.status_code not in (402, 429):
        return None
    facts: dict = {}
    remaining = [p.strip() for p in (r.headers.get("x-ratelimit-remaining") or "").split(",") if p.strip()]
    resets = [p.strip() for p in (r.headers.get("x-ratelimit-reset") or "").split(",") if p.strip()]
    exhausted = r.status_code == 402
    # Brave: "<per-second>, <per-month>" — the last window is the quota.
    if len(remaining) >= 2 and remaining[-1] == "0":
        exhausted = True
        if len(resets) >= 2:
            facts["reset_seconds"] = _header_seconds(resets[-1])
    err = ((_json_or_none(r) or {}).get("error")) or {}
    if isinstance(err, dict):
        if "QUOTA" in str(err.get("code") or "").upper():
            exhausted = True
        meta = err.get("meta") or {}
        if isinstance(meta, dict):
            limit, current = meta.get("quota_limit"), meta.get("quota_current")
            if isinstance(limit, int) and isinstance(current, int) and limit > 0:
                facts.update(limit=limit, used=current)
                if current >= limit:
                    exhausted = True
            if meta.get("plan"):
                facts["plan"] = str(meta["plan"])
    return facts if exhausted else None


def _search_quota_message(label: str, facts: dict) -> str:
    detail = []
    if facts.get("plan"):
        detail.append(f"{facts['plan']} plan")
    if "used" in facts and "limit" in facts:
        detail.append(f"{facts['used']} of {facts['limit']} requests used")
    reset = facts.get("reset_seconds")
    if reset:
        days = reset / 86400
        detail.append(f"resets in about {days:.0f} days" if days >= 1.5 else f"resets in about {max(1, round(reset / 3600))} h")
    extra = f" ({'; '.join(detail)})" if detail else ""
    return (
        f"search_web unavailable: the {label} quota for this plan is used up{extra}. "
        "Do not call search_web again in this session — work from fetch_url on "
        "sources you already know, or tell the user web search is unavailable "
        "until the quota resets."
    )


async def _search_send(provider: str, label: str, send, policy: _SearchPolicy):
    """One provider request under the policy: spacing before every attempt,
    429 rate limits retried (Retry-After honoured, capped), quotas not."""
    import httpx as _httpx

    attempt = 0
    while True:
        await _search_wait_turn(policy)
        try:
            r = await send()
        except (_httpx.NetworkError, _httpx.TimeoutException, _httpx.HTTPError) as e:
            raise ToolError(f"{label} request failed: {type(e).__name__}: {e}")
        if r.status_code != 429 or attempt >= policy.max_retries:
            return r, attempt
        if _search_quota(provider, r) is not None:
            return r, attempt
        wait = _header_seconds(r.headers.get("retry-after"))
        if wait is None:
            wait = _header_seconds(r.headers.get("x-ratelimit-reset"))
        if wait is None:
            wait = max(policy.min_interval, 1.0)
        if wait > policy.max_retry_wait:
            return r, attempt
        attempt += 1
        await _search_sleep(wait)


def _search_http_error(provider: str, label: str, r, retries: int) -> ToolError:
    quota = _search_quota(provider, r)
    if quota is not None:
        return ToolError(_search_quota_message(
            "Brave Search" if provider == "brave" else "Tavily", quota
        ))
    msg = f"{label} HTTP {r.status_code}: {r.text[:300]}"
    if r.status_code == 429:
        tried = f" after {retries} retr{'y' if retries == 1 else 'ies'}" if retries else ""
        msg += (
            f"\n\nRate limited{tried}: run searches one at a time, not in "
            "parallel, and wait a few seconds before the next one."
        )
    return ToolError(msg)


async def _search_web(*, query: str, count: int = 10) -> str:
    ctx = current_context()
    tools_cfg = ctx.config.tools or {}
    provider = _search_web_provider(tools_cfg)
    if provider == "brave":
        run = _search_web_brave
    elif provider == "tavily":
        run = _search_web_tavily
    else:
        raise ToolError(
            f"unknown search_web provider {provider!r}. Configure tools.search_web.provider "
            "to one of: 'brave', 'tavily'."
        )
    policy = _search_policy(tools_cfg)
    count = max(1, min(int(count), 20))
    key = _search_cache_key(provider, query, count)
    if policy.cache_ttl > 0:
        cached = _search_cache_get(key)
        if cached is not None:
            return cached
    text = await run(tools_cfg, query, count, policy)
    if policy.cache_ttl > 0:
        _search_cache_put(key, text, policy.cache_ttl)
    return text


async def _search_web_brave(tools_cfg: dict, query: str, count: int, policy: _SearchPolicy | None = None) -> str:
    import re as _re

    import httpx as _httpx

    cfg = tools_cfg.get("brave_search") or {}
    api_key = cfg.get("api_key")
    if not api_key:
        raise ToolError(
            "search_web (brave) requires `tools.brave_search.api_key` to be set in config.json"
        )
    count = max(1, min(int(count), 20))

    async def send():
        async with _httpx.AsyncClient(timeout=15) as client:
            return await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={
                    "X-Subscription-Token": api_key,
                    "Accept": "application/json",
                },
                params={"q": query, "count": count},
            )

    r, retries = await _search_send("brave", "brave_search", send, policy or _SearchPolicy())
    if r.status_code >= 400:
        raise _search_http_error("brave", "brave_search", r, retries)
    data = r.json()
    results = ((data.get("web") or {}).get("results") or [])[:count]
    if not results:
        return "(no results)"
    lines = []
    for item in results:
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        desc = _re.sub(r"<[^>]+>", "", item.get("description") or "").strip()
        lines.append(f"- {title}\n  {url}\n  {desc}")
    return "\n".join(lines)


async def _search_web_tavily(tools_cfg: dict, query: str, count: int, policy: _SearchPolicy | None = None) -> str:
    import httpx as _httpx

    vendor = tools_cfg.get("tavily") or {}
    api_key = vendor.get("api_key")
    if not api_key:
        raise ToolError(
            "search_web (tavily) requires `tools.tavily.api_key` to be set in config.json"
        )
    search_depth = vendor.get("search_depth", "basic")
    count = max(1, min(int(count), 20))
    body = {
        "api_key": api_key,
        "query": query,
        "search_depth": search_depth,
        "max_results": count,
    }

    async def send():
        async with _httpx.AsyncClient(timeout=20) as client:
            return await client.post("https://api.tavily.com/search", json=body)

    r, retries = await _search_send("tavily", "tavily_search", send, policy or _SearchPolicy())
    if r.status_code >= 400:
        raise _search_http_error("tavily", "tavily_search", r, retries)
    data = r.json()
    results = (data.get("results") or [])[:count]
    if not results:
        return "(no results)"
    lines = []
    for item in results:
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        # Tavily's `content` is already cleaned text; truncate for digestibility.
        snippet = (item.get("content") or "").strip()
        if len(snippet) > 400:
            snippet = snippet[:400] + "…"
        lines.append(f"- {title}\n  {url}\n  {snippet}")
    return "\n".join(lines)


async def _fetch_url(*, url: str, timeout_seconds: float = 15) -> str:
    from . import resolvers

    ctx = current_context()
    tools_cfg = ctx.config.tools or {}
    cfg = tools_cfg.get("fetch_url") or {}
    spec = cfg.get("resolver_sequence")
    try:
        # `tools_cfg` doubles as vendor blocks: e.g. `tools.tavily.api_key` is
        # picked up by a `{"provider": "tavily"}` resolver entry that doesn't
        # specify its own api_key. Per-entry config still wins on conflict.
        chain = resolvers.build_chain(spec, vendor_blocks=tools_cfg, defaults=cfg)
    except resolvers.ResolverConfigError as e:
        raise ToolError(f"fetch_url misconfigured: {e}")
    # Per-resolver timeout; whole-chain budget is bounded since each resolver
    # uses its own AsyncClient timeout, so the worst-case wall clock is
    # roughly len(chain) * timeout.
    result = await resolvers.fetch_with_chain(
        url, chain, timeout=float(timeout_seconds)
    )
    if not result.ok:
        raise ToolError(result.content)
    return result.content


_register(
    ToolSchema(
        name="search_web",
        description="Run an internet search via the Brave Search API. Returns the top results as title/URL/snippet triples — follow up on anything that looks relevant with `fetch_url`.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "count": {
                    "type": "integer",
                    "default": 10,
                    "description": "Number of results to return (1–20).",
                },
            },
            "required": ["query"],
        },
    ),
    _search_web,
    is_async=True,
)

_register(
    ToolSchema(
        name="fetch_url",
        description="Fetch a URL and return its readable content. Tries a configured chain of resolvers (e.g. plain httpx first, then Jina Reader for JS-heavy pages). Returns markdown or extracted text; truncates at 1 MB.",
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "timeout_seconds": {"type": "number", "default": 15},
            },
            "required": ["url"],
        },
    ),
    _fetch_url,
    is_async=True,
)


# ---------------------------------------------------------------------------
# Schedule meta-tools — manage the current agent's heartbeat and crons
# ---------------------------------------------------------------------------


def _set_heartbeat(*, seconds: float | None) -> str:
    ctx = current_context()
    if seconds is None or float(seconds) <= 0:
        ctx.conn.execute(
            "INSERT INTO agent_state(agent_name, heartbeat_seconds, heartbeat_tool_policy_json) "
            "VALUES (?, NULL, NULL) "
            "ON CONFLICT(agent_name) DO UPDATE SET heartbeat_seconds = NULL, "
            "heartbeat_tool_policy_json = NULL",
            (ctx.agent.name,),
        )
        return f"heartbeat disabled for {ctx.agent.name}"
    s = int(seconds)
    # The heartbeat this call turns on starts sessions under the calling
    # session's tool policy (NULL = none), so a session with a policy cannot
    # schedule its way out of it.
    ctx.conn.execute(
        "INSERT INTO agent_state(agent_name, heartbeat_seconds, heartbeat_tool_policy_json) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(agent_name) DO UPDATE SET heartbeat_seconds = excluded.heartbeat_seconds, "
        "heartbeat_tool_policy_json = excluded.heartbeat_tool_policy_json",
        (ctx.agent.name, s, schedule_policy_json(ctx.metadata)),
    )
    return f"heartbeat set to {s}s for {ctx.agent.name}"


def _add_cron(
    *, id: str, expr: str, prompt: str,
    project_id: str | None = None,
    max_tokens: int | None = None,
) -> str:
    # Validate cron expression
    try:
        from croniter import croniter

        croniter(expr)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"invalid cron expression {expr!r}: {e}")
    ctx = current_context()
    if project_id is not None:
        from . import projects as _projects

        p = _projects.get(ctx.conn, project_id)
        if p is None or p.deleted_at is not None:
            raise ToolError(
                f"unknown project {project_id!r}. Call list_projects to see "
                "available projects, or get_current_session_info to use the "
                "project of the current session."
            )
    if max_tokens is not None and (not isinstance(max_tokens, int) or max_tokens <= 0):
        raise ToolError("max_tokens must be a positive integer if set")
    # The cron carries the calling session's tool policy (NULL = none): every
    # fire starts its session under it, so the prompt a restricted session
    # wrote never runs with more built-ins than that session had.
    ctx.conn.execute(
        "INSERT INTO crons(agent_name, id, expr, prompt, enabled, project_id, max_tokens, "
        "tool_policy_json) VALUES (?,?,?,?,1,?,?,?) "
        "ON CONFLICT(agent_name, id) DO UPDATE SET "
        "expr=excluded.expr, prompt=excluded.prompt, enabled=1, "
        "project_id=excluded.project_id, max_tokens=excluded.max_tokens, "
        "tool_policy_json=excluded.tool_policy_json",
        (
            ctx.agent.name, id, expr, prompt, project_id, max_tokens,
            schedule_policy_json(ctx.metadata),
        ),
    )
    proj_suffix = f" (project={project_id})" if project_id else ""
    budget_suffix = f" (max_tokens={max_tokens})" if max_tokens else ""
    return f"cron '{id}' set: {expr}{proj_suffix}{budget_suffix}"


def _remove_cron(*, id: str) -> str:
    ctx = current_context()
    cur = ctx.conn.execute(
        "DELETE FROM crons WHERE agent_name = ? AND id = ?", (ctx.agent.name, id)
    )
    if cur.rowcount == 0:
        raise ToolError(f"no cron with id '{id}'")
    return f"cron '{id}' removed"


def _list_crons() -> str:
    from . import projects as _projects

    ctx = current_context()
    rows = ctx.conn.execute(
        "SELECT id, expr, prompt, project_id, max_tokens, tool_policy_json "
        "FROM crons WHERE agent_name = ? AND enabled = 1 ORDER BY id",
        (ctx.agent.name,),
    ).fetchall()
    if not rows:
        return "(no crons)"
    lines = []
    for r in rows:
        proj_label = ""
        if r["project_id"]:
            p = _projects.get(ctx.conn, r["project_id"])
            if p is not None and p.deleted_at is None:
                proj_label = f" [project={p.name}]"
            else:
                proj_label = f" [project={r['project_id']} DELETED]"
        budget_label = f" [max_tokens={r['max_tokens']}]" if r["max_tokens"] else ""
        policy = session_tool_policy(schedule_policy_metadata(r["tool_policy_json"]))
        policy_label = (
            f" [tool policy: {len(policy['builtins'])} built-in tools]"
            if policy is not None else ""
        )
        lines.append(
            f"{r['id']}: {r['expr']}{proj_label}{budget_label}{policy_label} — {r['prompt'][:60]}"
        )
    return "\n".join(lines)


_register(
    ToolSchema(
        name="set_heartbeat",
        description="Set this agent's heartbeat interval in seconds. Pass null or 0 to disable.",
        input_schema={
            "type": "object",
            "properties": {"seconds": {"type": ["number", "null"]}},
            "required": ["seconds"],
        },
    ),
    _set_heartbeat,
)

_register(
    ToolSchema(
        name="add_cron",
        description=(
            "Create or update a cron entry for this agent. `expr` is a 5-field "
            "UNIX cron expression; `prompt` is the starting message when the "
            "cron fires. Optional `project_id` binds each fire's session to a "
            "project (use `list_projects` to see available projects, or "
            "`get_current_session_info` for the current session's project). "
            "Omit or pass null for a project-less cron. Bound sessions inherit "
            "the project's system-prompt stanza from turn 1 and their uploads "
            "land in the project's uploads dir. Optional `max_tokens` is the "
            "per-turn token budget (cumulative input+output across iterations) "
            "for each fire; overrides the agent's setting and the global "
            "default. Use when this specific cron needs a larger or smaller "
            "budget than the agent's default."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "expr": {"type": "string"},
                "prompt": {"type": "string"},
                "project_id": {
                    "type": ["string", "null"],
                    "description": "Optional project uuid to bind each fire to.",
                },
                "max_tokens": {
                    "type": ["integer", "null"],
                    "description": (
                        "Optional per-turn token budget for each fire "
                        "(cumulative input+output across iterations)."
                    ),
                },
            },
            "required": ["id", "expr", "prompt"],
        },
    ),
    _add_cron,
)

_register(
    ToolSchema(
        name="remove_cron",
        description="Remove a cron entry by id.",
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    ),
    _remove_cron,
)

_register(
    ToolSchema(
        name="list_crons",
        description="List this agent's cron entries.",
        input_schema={"type": "object", "properties": {}},
    ),
    _list_crons,
)


# ---------------------------------------------------------------------------
# Cross-session messaging
# ---------------------------------------------------------------------------


def _list_my_sessions(*, kind: str | None = None, limit: int = 20) -> str:
    from . import runtime  # local import to avoid cycle

    ctx = current_context()
    rows = runtime.list_sessions(ctx.conn, ctx.agent.name, kind=kind, limit=int(limit))
    if not rows:
        return "(no sessions)"
    out = []
    for r in rows:
        out.append(f"{r['id']}  {r['kind']:14s}  created_at={r['created_at']}")
    return "\n".join(out)


def _post_to_session(*, session_id: str, body: str) -> str:
    from . import broker, runtime
    from .types import AssistantText

    ctx = current_context()
    if not runtime.session_exists(ctx.conn, session_id, ctx.agent.name):
        raise ToolError(
            f"session {session_id} not found, or not owned by agent {ctx.agent.name}"
        )
    # A session with a tool policy may write only into a session that can do
    # no more than it can: the injected text lands in the target's history
    # as an assistant turn, so posting into a wider session would let a
    # restricted session steer tools it was denied.
    own = session_builtins(ctx.metadata)
    if own is not None:
        target = session_builtins(runtime.session_metadata(ctx.conn, session_id))
        if target is None or not target <= own:
            raise ToolError(
                "this session has a tool policy and can post only into a session "
                f"whose built-in tools are no wider than its own; session {session_id} "
                "is wider. Nothing was posted."
            )
    msg = AssistantText(text=body, injected_from=ctx.session_id)
    row_id = runtime.append_message(ctx.conn, session_id, msg)
    broker.publish(
        session_id,
        {
            "type": "injected_message",
            "session_id": session_id,          # target session (where this lands)
            "agent_name": ctx.agent.name,
            "from_session_id": ctx.session_id,  # source session (where this came from)
            "text": body,
            "event_id": row_id,                 # messages.id — cursor advances here too
        },
    )
    return f"posted to session {session_id}"


_register(
    ToolSchema(
        name="list_my_sessions",
        description="List sessions owned by the current agent, most recent first.",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "Optional filter: 'conversational', 'heartbeat', or 'cron'."},
                "limit": {"type": "integer", "default": 20},
            },
        },
    ),
    _list_my_sessions,
)

_register(
    ToolSchema(
        name="post_to_session",
        description="Inject a message into another session owned by the same agent. The message is recorded as an assistant turn in the target session's history. Use list_my_sessions to find target session ids.",
        input_schema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["session_id", "body"],
        },
    ),
    _post_to_session,
)


# ---------------------------------------------------------------------------
# Self-introspection: current time + current session info
# ---------------------------------------------------------------------------


def _get_current_time() -> dict:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return {
        "iso": now.isoformat(),
        "unix_ms": int(now.timestamp() * 1000),
        "weekday": now.strftime("%A"),
        "tz": "UTC",
    }


def _get_current_session_info() -> dict:
    import json as _json

    from . import models, runtime

    ctx = current_context()
    row = ctx.conn.execute(
        "SELECT kind, created_at, project_id FROM sessions WHERE id = ?",
        (ctx.session_id,),
    ).fetchone()
    if row is None:
        raise ToolError(f"session {ctx.session_id} not found")
    message_count = ctx.conn.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ?",
        (ctx.session_id,),
    ).fetchone()[0]
    # Latest TurnMetrics row is the best proxy for "current context fill" —
    # input_tokens is what the model saw on the most recent call.
    last_metrics = ctx.conn.execute(
        "SELECT content_json FROM messages "
        "WHERE session_id = ? AND role = 'turn_metrics' "
        "ORDER BY id DESC LIMIT 1",
        (ctx.session_id,),
    ).fetchone()
    last_input_tokens = None
    last_output_tokens = None
    if last_metrics is not None:
        m = _json.loads(last_metrics["content_json"])
        last_input_tokens = m.get("input_tokens")
        last_output_tokens = m.get("output_tokens")
    context_window = models.context_window_for(
        ctx.agent.model, ctx.agent.max_context_tokens
    )
    project = runtime.session_project(ctx.conn, ctx.session_id)
    return {
        "session_id": ctx.session_id,
        "agent_name": ctx.agent.name,
        "model": ctx.agent.model,
        "kind": row["kind"],
        "created_at": row["created_at"],
        "message_count": message_count,
        "last_input_tokens": last_input_tokens,
        "last_output_tokens": last_output_tokens,
        "context_window": context_window,
        # null when the session isn't bound to a project
        "project_id": project.id if project is not None else None,
        "project_name": project.name if project is not None else None,
        "project_root": project.root if project is not None else None,
    }


def _get_project_info() -> dict | None:
    """Return the project record for the current session, or None if the
    session isn't in a project."""
    from . import runtime

    ctx = current_context()
    project = runtime.session_project(ctx.conn, ctx.session_id)
    if project is None:
        return None
    return {
        "id": project.id,
        "name": project.name,
        "root": project.root,
        "description": project.description,
        "project_context": project.project_context,
        "created_at": project.created_at,
    }


def _list_projects() -> list[dict]:
    """List active projects on the server."""
    from . import projects as _projects

    ctx = current_context()
    return [
        {
            "id": p.id,
            "name": p.name,
            "root": p.root,
            "description": p.description,
        }
        for p in _projects.list_projects(ctx.conn)
    ]


_register(
    ToolSchema(
        name="get_current_time",
        description=(
            "Return the current wall-clock time. Use this whenever you need to "
            "know the actual date or time — your training data has a cutoff and "
            "may not reflect today. Returns an object with `iso` (ISO 8601 UTC), "
            "`unix_ms`, `weekday`, and `tz` fields."
        ),
        input_schema={"type": "object", "properties": {}},
    ),
    _get_current_time,
)

_register(
    ToolSchema(
        name="get_current_session_info",
        description=(
            "Return metadata about the current session: session_id, agent name, "
            "model, session kind (`conversational`/`heartbeat`/`cron`), creation "
            "time, message count, the most recent input/output token counts "
            "alongside the model's context_window, and the project this session "
            "is bound to (`project_id`/`project_name`/`project_root`, or null "
            "for non-project sessions). Useful for self-monitoring (context "
            "fill) and for knowing which project root to operate against."
        ),
        input_schema={"type": "object", "properties": {}},
    ),
    _get_current_session_info,
)

_register(
    ToolSchema(
        name="get_project_info",
        description=(
            "Return the project record for the current session, or null if "
            "this session isn't bound to a project. Includes id, name, root "
            "path, description, and the project's context (system-prompt "
            "extension). Use this when you need richer project metadata than "
            "`get_current_session_info` exposes."
        ),
        input_schema={"type": "object", "properties": {}},
    ),
    _get_project_info,
)

_register(
    ToolSchema(
        name="list_projects",
        description=(
            "List all active (non-deleted) projects on the server, with id, "
            "name, root path, and description. Useful for finding a project's "
            "id when the user names one you're not currently in (e.g. to bind "
            "a cron to it via `add_cron(project_id=...)`)."
        ),
        input_schema={"type": "object", "properties": {}},
    ),
    _list_projects,
)


# ---------------------------------------------------------------------------
# File transfer to/from the client
# ---------------------------------------------------------------------------


def _list_uploads() -> str:
    from pathlib import Path

    from . import runtime, workspace as ws

    ctx = current_context()
    # Uploads land in the project root when the session is bound to a project;
    # otherwise in the agent's workspace. Mirror that here.
    proj = runtime.session_project(ctx.conn, ctx.session_id)
    base = Path(proj.root) if proj is not None else ctx.agent.workspace
    uploads = ws.uploads_dir(base)
    if not uploads.is_dir():
        return "(no uploads)"
    entries = sorted(
        (p for p in uploads.iterdir() if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not entries:
        return "(no uploads)"
    lines = []
    for p in entries:
        stat = p.stat()
        lines.append(f"uploads/{p.name}  ({stat.st_size} bytes)")
    return "\n".join(lines)


def _shared_file_roots(ctx: "ToolContext") -> list[tuple[str, Path]]:
    """Roots `share_with_client` resolves against, in preference order.

    Project-bound sessions publish PROJECT-ROOT-relative paths — that is the
    root the MineAI download proxy reads for bound sessions, and the root
    uploads and the file tools now use (mine-capstone#602). The other root is
    kept as a fallback so paths written before the cwd fix (or by a model
    still reaching into the agent workspace) still resolve instead of 404ing
    downstream.
    """

    from . import runtime

    proj = runtime.session_project(ctx.conn, ctx.session_id)
    workspace = ("workspace", ctx.agent.workspace)
    if proj is None:
        return [workspace]
    return [("project", Path(proj.root)), workspace]


def _find_relative_file(ctx: "ToolContext", path: str) -> tuple[Path, str]:
    """Resolve a RELATIVE path the way the agent sees its files: against
    `_shared_file_roots` in order (the project root first in a project-bound
    session — the agent's cwd and where uploads land — then the workspace).
    Returns (absolute path, root kind). Traversal outside every root is
    reported as such, not as a misleading "missing file"."""
    from . import workspace as ws

    path_error: str | None = None
    resolved_any = False
    for kind, root in _shared_file_roots(ctx):
        try:
            candidate = ws.resolve(root, path)
        except ws.WorkspaceError as e:
            if path_error is None:
                path_error = str(e)
            continue
        resolved_any = True
        if candidate.is_file():
            return candidate, kind
    raise ToolError(path_error if not resolved_any and path_error else f"not a file: {path}")


def _share_with_client(*, path: str, description: str = "") -> str:
    """Make a file in this agent's workspace OR this session's project
    root available to the client. Resolves `path` as:

    - Relative (e.g. "report.pdf", "sub/x.txt") → resolved against
      `_shared_file_roots`: the project root first in a project-bound
      session (the agent's cwd there), then the agent's workspace.
    - Absolute (e.g. "/root/.ark/agents/scribe/workspace/report.pdf" or
      "/var/projects/foo/report.pdf") → resolved against both the agent's
      workspace and the current session's project root (if any). The
      first that contains the file wins; otherwise ToolError.

    This lets agents share project-root files without an intermediate
    copy into workspace. Clients receive the file_available event with
    a `root` discriminator ("workspace" | "project") plus `project_id`
    when applicable, so they know which download endpoint to hit.
    """
    from . import broker, projects as _projects, runtime, workspace as ws
    from .types import SharedFile

    ctx = current_context()
    candidate = Path(path).expanduser()
    workspace_real = Path(ctx.agent.workspace).resolve()

    full: Path | None = None
    root_kind = "workspace"
    project_id: str | None = None

    if candidate.is_absolute():
        # Absolute paths get a dual-root check: workspace first, then the
        # session's project root.
        resolved = candidate.resolve()
        try:
            resolved.relative_to(workspace_real)
            full = resolved
            root_kind = "workspace"
        except ValueError:
            project = runtime.session_project(ctx.conn, ctx.session_id)
            if project is None:
                raise ToolError(
                    f"path is outside the agent's workspace and this session "
                    f"has no project binding: {path!r}"
                )
            project_root_real = Path(project.root).resolve()
            try:
                resolved.relative_to(project_root_real)
                full = resolved
                root_kind = "project"
                project_id = project.id
            except ValueError:
                raise ToolError(
                    f"path is outside both this agent's workspace "
                    f"({workspace_real}) and the current session's project "
                    f"root ({project_root_real}): {path!r}"
                )
        if not full.is_file():
            raise ToolError(f"not a file: {path}")
    else:
        # Relative paths resolve against the agent's cwd first — the project
        # root in a project-bound session — then the workspace (fallback for
        # paths written before the cwd fix, mine-capstone#602).
        full, root_kind = _find_relative_file(ctx, path)

    # Compute the root-relative path for the SharedFile row + wire frame.
    if root_kind == "workspace":
        rel = ws.relative_to_workspace(ctx.agent.workspace, full)
    else:
        project = runtime.session_project(ctx.conn, ctx.session_id)
        assert project is not None  # a project root only matches when bound
        project_id = project.id
        rel = _projects.relative_to_root(project, full)

    size = full.stat().st_size
    row_id = runtime.append_message(
        ctx.conn, ctx.session_id,
        SharedFile(
            path=rel, description=description, size=size,
            root=root_kind, project_id=project_id,
        ),
    )
    payload: dict[str, Any] = {
        "type": "file_available",
        "session_id": ctx.session_id,
        "agent_name": ctx.agent.name,
        "path": rel,
        "description": description,
        "size": size,
        "event_id": row_id,
        "root": root_kind,
    }
    if project_id is not None:
        payload["project_id"] = project_id
    broker.publish(ctx.session_id, payload)
    where = f"workspace:{rel}" if root_kind == "workspace" else f"project:{rel}"
    return f"shared {where} with the client ({size} bytes)"


_register(
    ToolSchema(
        name="list_uploads",
        description="List files the user has uploaded into this agent's workspace, newest first. Uploads land in `uploads/<filename>`. If two files were uploaded with the same name, the newer one is suffixed (e.g. `report-2.pdf`).",
        input_schema={"type": "object", "properties": {}},
    ),
    _list_uploads,
)

_register(
    ToolSchema(
        name="share_with_client",
        description=(
            "Make a file available to the user as a downloadable artifact. "
            "`path` can be either (a) relative to your current working "
            "directory (the project root in a project session, your agent "
            "workspace otherwise) — e.g. `report.pdf` or `sub/draft.md` — or "
            "(b) an absolute path, which may point into this agent's "
            "workspace OR into the current session's bound project root. The "
            "file is NOT copied; it stays where it is and the client fetches "
            "it directly. `description` is an optional short note shown "
            "alongside. Attempts to share paths outside both locations fail "
            "with ToolError."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["path"],
        },
    ),
    _share_with_client,
)


# ---------------------------------------------------------------------------
# Multi-modal input: attach a media file to this tool call's result so the
# model perceives it on the next iteration (via the provider's native
# multimodal content block — image_block for Anthropic, image_url for OpenAI
# etc.). Images, and PDF pages rendered to images (ark/pdf_pages.py, opt-in).
# ---------------------------------------------------------------------------

# Media types v1 can route to a provider. The runtime doesn't check the
# model's actual capability here — if the provider rejects the next call
# because the model doesn't accept this media type, that error bubbles up
# as a normal provider error with the provider's own message. Dynamic
# capability signaling without a hardcoded capability table.
_SUPPORTED_MEDIA_MIMES_V1 = {
    "image/png": "image",
    "image/jpeg": "image",
    "image/webp": "image",
    "image/gif": "image",
}


def _detect_mime(path: Path) -> str:
    """Best-effort mime from magic bytes, falling back to extension. Standard
    library `mimetypes` works for extensions; we check magic bytes for a few
    common image formats to catch misnamed files."""
    import mimetypes

    try:
        with path.open("rb") as f:
            head = f.read(16)
    except OSError:
        head = b""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"RIFF") and len(head) >= 12 and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def _view_media_pdf_enabled(ctx: "ToolContext") -> bool:
    """`tools.view_media.pdf` (default off): render PDF pages as images."""
    tools_cfg = getattr(ctx.config, "tools", None)
    if not isinstance(tools_cfg, dict):
        return False
    cfg = tools_cfg.get("view_media") or {}
    return isinstance(cfg, dict) and cfg.get("pdf") is True


def view_media_readiness(tools_cfg: dict | None) -> dict:
    """Operator-facing readiness of `view_media` (GET /tools/readiness)."""
    from . import pdf_pages

    cfg = (tools_cfg or {}).get("view_media") or {}
    enabled = isinstance(cfg, dict) and cfg.get("pdf") is True
    return {"pdf": enabled and pdf_pages.is_available(), "pdf_enabled": enabled}


def _view_pdf_pages(ctx: "ToolContext", full: Path, pages: object) -> str:
    from . import pdf_pages

    try:
        rendered = pdf_pages.render(full, pages)
    except pdf_pages.PdfPagesError as e:
        raise ToolError(str(e))
    if ctx.pending_attachments is None:
        ctx.pending_attachments = []
    for image in rendered.images:
        ctx.pending_attachments.append(
            {"type": "image", "path": str(image), "mime": "image/png"}
        )
    shown = pdf_pages.format_pages(rendered.pages)
    noun = "page" if len(rendered.pages) == 1 else "pages"
    ack = (
        f"attached {noun} {shown} of {rendered.total} of {full.name!r} as images "
        f"(PNG, long edge <= {pdf_pages.MAX_EDGE_PX} px) to this tool call's "
        "result; the model will see them on the next iteration."
    )
    if rendered.skipped:
        ack += (
            f" Pages {pdf_pages.format_pages(rendered.skipped)} were not attached "
            f"(at most {pdf_pages.MAX_PAGES_PER_CALL} per call) — call view_media "
            "again with those pages."
        )
    else:
        nxt = rendered.pages[-1] + 1
        if nxt <= rendered.total:
            last = min(rendered.total, nxt + pdf_pages.MAX_PAGES_PER_CALL - 1)
            more = f"{nxt}" if nxt == last else f"{nxt}-{last}"
            ack += f' More: view_media(path, pages="{more}").'
    return ack


def _view_media(*, path: str, pages: str | None = None) -> str:
    """Attach a media file to this tool call's result so the model perceives
    it on the next iteration. Images (PNG/JPEG/WebP/GIF), and PDF pages
    rendered to images when `tools.view_media.pdf` is on.

    Appends to `current_context().pending_attachments`; the runtime drains
    that list into the ToolResult's `attachments` field after the tool
    returns. Returns a short text ack describing what was attached.
    """
    ctx = current_context()
    full = Path(path).expanduser()
    if not full.is_absolute():
        # Relative paths resolve like every other file tool sees them — the
        # project root first in a project-bound session (where uploads land),
        # then the workspace — never against the server process's cwd.
        full, _kind = _find_relative_file(ctx, path)
    if not full.is_file():
        raise ToolError(f"not a file: {path}")
    mime = _detect_mime(full)
    if mime == "application/pdf":
        if _view_media_pdf_enabled(ctx):
            return _view_pdf_pages(ctx, full, pages)
        raise ToolError(
            "unsupported media type 'application/pdf' on this deployment — PDF "
            "pages are off (tools.view_media.pdf). Extract the text with "
            "run_command (pypdf) instead."
        )
    if pages is not None:
        raise ToolError("`pages` applies to PDFs only — omit it for an image")
    kind = _SUPPORTED_MEDIA_MIMES_V1.get(mime)
    if kind is None:
        raise ToolError(
            f"unsupported media type {mime!r} — view_media takes images "
            "(PNG/JPEG/WebP/GIF) and, where enabled, PDFs; not audio or video."
        )
    # Register the attachment on the context — the runtime will fold it
    # into the ToolResult the provider sees on the next iteration.
    if ctx.pending_attachments is None:
        ctx.pending_attachments = []
    ctx.pending_attachments.append(
        {"type": kind, "path": str(full.resolve()), "mime": mime}
    )
    size = full.stat().st_size
    return (
        f"attached {kind} {full.name!r} ({mime}, {size} bytes) to this "
        "tool call's result; the model will see it on the next iteration"
    )


_register(
    ToolSchema(
        name="view_media",
        description=(
            "Load a media file and attach it to this tool call's result so "
            "the model perceives it on the next iteration. Use this when you "
            "need the model to actually SEE an image (rather than just "
            "reading its path or filename) — e.g. an image the user uploaded "
            "(`uploads/<name>`). `path` can be absolute or relative to your "
            "current working directory (the project root in a project "
            "session, your workspace otherwise). Supports images (PNG, JPEG, "
            "WebP, GIF) and, where the deployment enables it, PDFs: each "
            "requested page arrives as an image (default the first 3 pages, "
            "at most 5 per call; ask for more with `pages`). Use it for a "
            "scanned or visual PDF (stamps, signatures, tables, plats) "
            "instead of scraping the file's internals. If the model your "
            "agent is running on can't process this media type, the next "
            "provider call will error — don't retry with the same media; "
            "find a text-based alternative."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "pages": {
                    "type": "string",
                    "description": (
                        "PDF only: 1-based pages, e.g. \"1-3\", \"7\", "
                        "\"2,5-6\" or \"10-\" (to the end). Default: the "
                        "first 3. At most 5 are attached per call."
                    ),
                },
            },
            "required": ["path"],
        },
    ),
    _view_media,
)


# ---------------------------------------------------------------------------
# Skill meta-tools
# ---------------------------------------------------------------------------


def _list_skills() -> str:
    from . import mcp, skills

    ctx = current_context()
    always_loaded = set(ctx.agent.always_loaded_skills) | set(
        ctx.agent.always_loaded_mcp_servers
    )
    loaded = always_loaded | ctx.loaded_skills

    lines: list[str] = []
    # Python skills first.
    for name, desc in skills.manifest():
        marker = " [loaded]" if name in loaded else ""
        lines.append(f"{name}{marker} — {desc}")
    # MCP servers this agent may access.
    manager = mcp.get_manager()
    for server_name in ctx.agent.mcp_servers:
        srv = manager.get(server_name)
        if srv is None:
            lines.append(f"{server_name} (mcp) — not started")
            continue
        marker = " [loaded]" if server_name in loaded else ""
        status = "" if srv.error is None else f" [unavailable: {srv.error}]"
        desc = srv.description or f"{len(srv.tools)} tools"
        lines.append(f"{server_name} (mcp){marker}{status} — {desc}")

    if not lines:
        return "(no skills installed)"
    return "\n".join(lines)


def _load_skill(*, name: str) -> str:
    """Load a Python skill *or* an MCP server (unified surface)."""
    from . import mcp, skills

    ctx = current_context()
    skill = skills.get(name)
    if skill is not None:
        ctx.loaded_skills.add(name)
        tool_names = ", ".join(t.schema.name for t in skill.tools)
        return f"loaded skill '{name}'. tools available: {tool_names or '(none)'}"

    # Try MCP.
    if name in ctx.agent.mcp_servers:
        srv = mcp.get_manager().get(name)
        if srv is None:
            raise ToolError(f"MCP server {name!r} is configured but not started")
        if srv.error is not None:
            raise ToolError(f"MCP server {name!r} is unavailable: {srv.error}")
        ctx.loaded_skills.add(name)
        tool_names = ", ".join(t.name for t in srv.tools)
        return f"loaded MCP server '{name}'. tools available: {tool_names or '(none)'}"

    raise ToolError(f"unknown skill: {name}")


_register(
    ToolSchema(
        name="list_skills",
        description="List skills available to this agent. Each skill is a bundle of tools that can be loaded on demand.",
        input_schema={"type": "object", "properties": {}},
    ),
    _list_skills,
)

_register(
    ToolSchema(
        name="load_skill",
        description="Load a skill, making its tools available for the rest of this session.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    ),
    _load_skill,
)


# ---------------------------------------------------------------------------
# Per-session tool policy
# ---------------------------------------------------------------------------
#
# The creator of a session may restrict its BUILT-IN tools: create-session
# metadata `"tool_policy": {"builtins": ["<name>", ...]}` is the complete list
# of built-ins the session may use (an empty list = none). No `tool_policy`
# key = no policy = every built-in, exactly as before.
#
# Enforced for the session's whole life, in two places, because a model can
# call a tool it was never offered: `active_schemas` does not offer a
# built-in that is off, and `execute` refuses to run one.
#
# - Skill and MCP tools are the deployer's per-agent choice and are not
#   filtered — except that without `load_skill` nothing further can be
#   loaded: the session's loaded set is ignored, only the agent's
#   always-loaded skills / MCP servers stay.
# - A built-in that is off stays off under that name: a skill tool with the
#   same name does not take its place.
# - The policy lives in the session's metadata, which nothing rewrites after
#   creation. A fork copies it. A cron or heartbeat set by such a session
#   stores it and starts its sessions under it (`schedule_policy_json`), and
#   `post_to_session` refuses a target that can do more than the sender.
# - A stored `tool_policy` that is not well-formed (written by an older
#   harness, which stored metadata unchecked) allows NO built-in: the creator
#   asked for a restriction, so the doubt is resolved towards less.

TOOL_POLICY_KEY = "tool_policy"


class ToolPolicyError(ValueError):
    """A `tool_policy` the server refuses to store. The message is a plain
    sentence, returned as the HTTP 400 detail."""


def validate_tool_policy(raw: Any) -> dict:
    """Check a create-session `tool_policy`. Returns the policy to store and
    echo, `{"builtins": [...]}`, or raises ToolPolicyError. Nothing is
    ignored or corrected: an unknown name or key is refused, so a typo can
    neither widen nor narrow the session without the caller hearing of it."""
    if not isinstance(raw, dict):
        raise ToolPolicyError(
            'tool_policy must be a JSON object like {"builtins": ["read_file"]}.'
        )
    extra = sorted(str(k) for k in raw if k != "builtins")
    if extra:
        raise ToolPolicyError(
            f'tool_policy has an unknown key {extra[0]!r}; the only key is "builtins".'
        )
    if "builtins" not in raw:
        raise ToolPolicyError(
            'tool_policy needs a "builtins" list of the built-in tools this '
            "session may use (an empty list turns every built-in tool off)."
        )
    names = raw["builtins"]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ToolPolicyError(
            "tool_policy.builtins must be a list of built-in tool names."
        )
    unknown = sorted({n for n in names if n not in BUILTINS})
    if unknown:
        raise ToolPolicyError(
            "tool_policy.builtins names "
            + ("an unknown built-in tool: " if len(unknown) == 1 else "unknown built-in tools: ")
            + ", ".join(repr(n) for n in unknown)
            + ". The built-in tools are: " + ", ".join(BUILTINS) + "."
        )
    return {"builtins": list(names)}


def _policy_names(metadata: dict | None) -> list[str] | None:
    """The built-ins a session's stored metadata allows, in the creator's
    order. None = no policy. A malformed stored policy = [] (fail closed);
    a name this build does not have is dropped (it can match nothing)."""
    if not isinstance(metadata, dict) or TOOL_POLICY_KEY not in metadata:
        return None
    policy = metadata[TOOL_POLICY_KEY]
    if not isinstance(policy, dict) or set(policy) != {"builtins"}:
        return []
    names = policy["builtins"]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return []
    return [n for n in names if n in BUILTINS]


def session_builtins(metadata: dict | None) -> frozenset[str] | None:
    """The set of built-ins a session may use, from its metadata; None when
    the session has no tool policy (every built-in)."""
    names = _policy_names(metadata)
    return None if names is None else frozenset(names)


def session_tool_policy(metadata: dict | None) -> dict | None:
    """The policy as enforced, `{"builtins": [...]}`, for the create-session
    response and GET /sessions/{sid}; None when the session has none."""
    names = _policy_names(metadata)
    return None if names is None else {"builtins": names}


def schedule_policy_json(metadata: dict | None) -> str | None:
    """What a cron / heartbeat set by a session stores (`crons.
    tool_policy_json`, `agent_state.heartbeat_tool_policy_json`) so the
    sessions it starts run under that session's policy. None = no policy."""
    policy = session_tool_policy(metadata)
    return None if policy is None else json.dumps(policy)


def schedule_policy_metadata(raw: str | None) -> dict | None:
    """Create-session metadata for a session a schedule starts: the stored
    policy, or None when the schedule has none. An unreadable stored value
    allows no built-in."""
    if raw is None:
        return None
    try:
        policy = json.loads(raw)
    except ValueError:
        policy = None
    return {TOOL_POLICY_KEY: policy}


def _loaded_for(loaded_skills: set[str], builtins: frozenset[str] | None) -> set[str]:
    """The session-loaded skills / MCP servers that count: none when the
    policy leaves `load_skill` off."""
    if builtins is not None and "load_skill" not in builtins:
        return set()
    return loaded_skills


# ---------------------------------------------------------------------------
# Active-tool resolution + execution
# ---------------------------------------------------------------------------


def active_schemas(
    agent: "AgentConfig",
    loaded_skills: set[str],
    builtins: frozenset[str] | None = None,
) -> list[ToolSchema]:
    """The tools offered to the model. `builtins` is the session's tool
    policy (`session_builtins`): None offers every built-in."""
    from . import mcp, skills

    loaded_skills = _loaded_for(loaded_skills, builtins)
    schemas = [
        t.schema for name, t in BUILTINS.items()
        if builtins is None or name in builtins
    ]

    # Python skills — always-loaded + session-loaded.
    for skill_name in list(agent.always_loaded_skills) + sorted(loaded_skills):
        skill = skills.get(skill_name)
        if skill is None:
            continue
        schemas.extend(t.schema for t in skill.tools)

    # MCP servers — always-loaded + session-loaded (session-loaded may include
    # either Python skills OR MCP server names since load_skill unifies them).
    manager = mcp.get_manager()
    mcp_active = set(agent.always_loaded_mcp_servers) | (
        loaded_skills & set(agent.mcp_servers)
    )
    for server_name in mcp_active:
        srv = manager.get(server_name)
        if srv is None or srv.error is not None:
            continue
        schemas.extend(srv.tools)

    # Deduplicate by name, preserving first occurrence. A built-in the policy
    # turned off is not replaced by a skill tool of the same name.
    seen: set[str] = set()
    if builtins is not None:
        seen.update(name for name in BUILTINS if name not in builtins)
    out: list[ToolSchema] = []
    for s in schemas:
        if s.name in seen:
            continue
        seen.add(s.name)
        out.append(s)
    return out


def _resolve(name: str, agent: "AgentConfig", loaded_skills: set[str]):
    from . import skills

    if name in BUILTINS:
        return BUILTINS[name].fn, BUILTINS[name].is_async
    for skill_name in list(agent.always_loaded_skills) + sorted(loaded_skills):
        skill = skills.get(skill_name)
        if skill is None:
            continue
        for t in skill.tools:
            if t.schema.name == name:
                return t.fn, t.is_async
    return None, False


def _resolve_mcp(
    name: str, agent: "AgentConfig", loaded_skills: set[str]
) -> tuple[str, str] | None:
    """If `name` is an active MCP-backed tool for this agent, return
    (server_name, raw_tool_name). Otherwise None."""
    from . import mcp

    if NAMESPACE_SEP not in name:
        return None
    server_name, _ = name.split(NAMESPACE_SEP, 1)
    if server_name not in agent.mcp_servers:
        return None
    active = set(agent.always_loaded_mcp_servers) | (
        loaded_skills & set(agent.mcp_servers)
    )
    if server_name not in active:
        return None
    srv = mcp.get_manager().get(server_name)
    if srv is None or srv.error is not None:
        return None
    raw = srv.raw_tool_names.get(name)
    if raw is None:
        return None
    return server_name, raw


NAMESPACE_SEP = "__"


def schemas() -> list[ToolSchema]:
    """Backwards-compatible: schemas of the built-ins only."""
    return [t.schema for t in BUILTINS.values()]


async def execute(name: str, args: dict[str, Any], *, ctx: ToolContext) -> tuple[str, bool]:
    """Run a tool. Returns `(output_text, is_error)`.

    Media attachments the tool registered via `ctx.pending_attachments`
    (see view_media) are left on the context object for the caller to
    drain. Keeping the return signature 2-tuple preserves backwards
    compatibility with all existing callers (including every skill-
    testing seam).
    """
    # The session's tool policy, checked here as well as in active_schemas:
    # a model can call a tool it was not offered.
    builtins = session_builtins(ctx.metadata)
    if builtins is not None and name in BUILTINS and name not in builtins:
        return f"`{name}` is turned off for this session.", True
    loaded = _loaded_for(ctx.loaded_skills, builtins)

    # MCP-backed tools take a different path — no cwd change, no contextvar
    # (external process; no notion of Ark's current session).
    mcp_target = _resolve_mcp(name, ctx.agent, loaded)
    if mcp_target is not None:
        from . import mcp as mcp_module

        server_name, raw_name = mcp_target
        cfg = ctx.config.mcp_servers.get(server_name)
        timeout = cfg.timeout_seconds if cfg is not None else 30.0
        try:
            output = await mcp_module.get_manager().call_tool(
                server_name, raw_name, args, timeout=timeout
            )
            return output, False
        except mcp_module.MCPError as e:
            return str(e), True

    fn, is_async = _resolve(name, ctx.agent, loaded)
    if fn is None:
        return f"unknown tool: {name}", True

    def runner() -> str:
        import os

        token = _context.set(ctx)
        prev = os.getcwd()
        try:
            os.chdir(ctx.cwd)
        except FileNotFoundError:
            ctx.cwd.mkdir(parents=True, exist_ok=True)
            os.chdir(ctx.cwd)
        try:
            result = fn(**args)
        finally:
            os.chdir(prev)
            _context.reset(token)
        return _to_str(result)

    async def async_runner() -> str:
        token = _context.set(ctx)
        try:
            result = await fn(**args)
        finally:
            _context.reset(token)
        return _to_str(result)

    try:
        if is_async:
            output = await async_runner()
        else:
            output = await asyncio.to_thread(runner)
        return output, False
    except ToolError as e:
        return str(e), True
    except TypeError as e:
        return f"invalid arguments: {e}", True
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}", True


def _to_str(result: Any) -> str:
    if isinstance(result, str):
        return result
    if result is None:
        return ""
    import json as _json

    try:
        return _json.dumps(result)
    except (TypeError, ValueError):
        return repr(result)
