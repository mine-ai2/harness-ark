"""Session history surgery: rewind a session to before a turn, or fork a
session's history up to the end of a turn into a new session.

Both work on the append-only ``messages`` log and name a turn by its
*opener* — the ``UserText`` that started it (``mid_turn`` false). A client
names the opener with an **anchor**, exactly one of:

- ``{"client_message_id": "<id>"}`` — the id the client sent with the
  ``user_message`` command (stored on the ``UserText``). The robust form.
- ``{"message_id": <int>}`` — the opener row's global ``messages.id``
  (the ``id`` that ``GET /events`` reports for it).
- ``{"opener_from_end": <k>, "expect_text": "<text>"}`` — the k-th opener
  counting back from the latest (0 = latest), for messages stored before
  the client sent ids. The opener's text must equal ``expect_text`` or the
  call is refused, so a stale count can fail but never cut the wrong turn.

A turn runs from its opener to the last row the turn itself wrote
(assistant text, tool calls and results, turn metrics, run errors,
mid-turn user text, shared files) before the next opener. Rows written
between turns — uploads, context blocks, date markers, manual compaction
summaries, project changes — are not part of either turn.

**Rewind** forgets the anchored turn and everything after it: those rows
are deleted, together with a ``DateMarker`` written directly before the
opener (the next turn writes its own). Uploads, context blocks and project
changes after the cut stay — they describe files and bindings that still
exist — and keep their ids and their order. Loaded skills are reset.

**Fork** creates a new session (same agent, kind, project and metadata —
so the same tool policy, never a wider one) whose history is a copy of
every row up to the end of the anchored turn (or the whole session, with no
anchor), plus every context block written after that point (context is
timeless). Copies get new ids; ``seq`` is renumbered from 0; ``created_at``
is kept so date markers stay right.

Both refuse while the affected turn is running. The read and the writes run
in one ``BEGIN IMMEDIATE`` transaction with no ``await`` inside, so on the
event loop they can't interleave with a turn writing to the same
connection.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from . import runtime, tools

# Rows a turn writes after its opener. Everything else found between two
# openers was written between turns.
_TURN_ROLES = frozenset(
    {"assistant", "tool_call", "tool_result", "turn_metrics", "run_error", "shared_file"}
)
# Rows a rewind keeps even after the cut: they record state that still
# exists outside the conversation (a file on disk, a context block, the
# session's project binding).
_KEEP_ON_REWIND = frozenset({"upload", "session_context", "project_assignment_changed"})


class SessionOpError(Exception):
    """A refused rewind/fork: HTTP status, stable machine code, message."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class _Row:
    id: int
    seq: int
    role: str
    content_json: str
    content: dict[str, Any]
    created_at: int

    @property
    def is_opener(self) -> bool:
        return self.role == "user" and not self.content.get("mid_turn")

    @property
    def is_mid_turn_user(self) -> bool:
        return self.role == "user" and bool(self.content.get("mid_turn"))


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction on an autocommit (``isolation_level=None``)
    connection. BEGIN IMMEDIATE takes the write lock up front so the read
    that decides what to cut and the writes that cut it see one state."""

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _load_rows(conn: sqlite3.Connection, session_id: str) -> list[_Row]:
    rows = conn.execute(
        "SELECT id, seq, role, content_json, created_at FROM messages "
        "WHERE session_id = ? ORDER BY seq",
        (session_id,),
    ).fetchall()
    return [
        _Row(
            id=int(r["id"]),
            seq=int(r["seq"]),
            role=r["role"],
            content_json=r["content_json"],
            content=json.loads(r["content_json"]),
            created_at=int(r["created_at"]),
        )
        for r in rows
    ]


def parse_anchor(raw: Any) -> dict[str, Any]:
    """Validate an anchor object (see the module docstring). Raises a 400
    ``bad_anchor`` SessionOpError for anything malformed."""

    if not isinstance(raw, dict):
        raise SessionOpError(400, "bad_anchor", "'anchor' must be an object")
    forms = [k for k in ("client_message_id", "message_id", "opener_from_end") if k in raw]
    if len(forms) != 1:
        raise SessionOpError(
            400,
            "bad_anchor",
            "'anchor' needs exactly one of client_message_id, message_id, "
            "or opener_from_end (+ expect_text)",
        )
    form = forms[0]
    if form == "client_message_id":
        value = raw["client_message_id"]
        if not isinstance(value, str) or not value:
            raise SessionOpError(
                400, "bad_anchor", "'client_message_id' must be a non-empty string"
            )
        return {"client_message_id": value}
    if form == "message_id":
        value = raw["message_id"]
        if not isinstance(value, int) or isinstance(value, bool):
            raise SessionOpError(400, "bad_anchor", "'message_id' must be an integer")
        return {"message_id": value}
    k = raw["opener_from_end"]
    if not isinstance(k, int) or isinstance(k, bool) or k < 0:
        raise SessionOpError(
            400, "bad_anchor", "'opener_from_end' must be a non-negative integer"
        )
    expect = raw.get("expect_text")
    if not isinstance(expect, str):
        raise SessionOpError(
            400, "bad_anchor", "'opener_from_end' requires a string 'expect_text'"
        )
    return {"opener_from_end": k, "expect_text": expect}


def _resolve(rows: list[_Row], anchor: dict[str, Any]) -> int:
    """Index of the anchored opener in ``rows``. Raises 422 SessionOpErrors:
    ``anchor_not_found``, ``anchor_mid_turn``, ``anchor_mismatch``."""

    if "client_message_id" in anchor:
        cid = anchor["client_message_id"]
        hits = [
            i for i, r in enumerate(rows)
            if r.role == "user" and r.content.get("client_message_id") == cid
        ]
        if not hits:
            raise SessionOpError(
                422, "anchor_not_found", f"no user message with client_message_id {cid!r}"
            )
        openers = [i for i in hits if rows[i].is_opener]
        if not openers:
            raise SessionOpError(
                422,
                "anchor_mid_turn",
                "that message was sent during a running turn — name the turn's "
                "first message instead",
            )
        return openers[-1]
    if "message_id" in anchor:
        mid = anchor["message_id"]
        for i, r in enumerate(rows):
            if r.id == mid:
                if r.is_mid_turn_user:
                    raise SessionOpError(
                        422,
                        "anchor_mid_turn",
                        "that message was sent during a running turn — name the "
                        "turn's first message instead",
                    )
                if not r.is_opener:
                    raise SessionOpError(
                        422, "anchor_not_found", f"message {mid} is not a user message"
                    )
                return i
        raise SessionOpError(422, "anchor_not_found", f"no message {mid} in this session")
    openers = [i for i, r in enumerate(rows) if r.is_opener]
    k = anchor["opener_from_end"]
    if k >= len(openers):
        raise SessionOpError(
            422,
            "anchor_not_found",
            f"the session has {len(openers)} turn(s); opener_from_end={k} is out of range",
        )
    idx = openers[len(openers) - 1 - k]
    if rows[idx].content.get("text", "").strip() != anchor["expect_text"].strip():
        raise SessionOpError(
            422,
            "anchor_mismatch",
            "the turn at that position starts with different text — the client's "
            "view of the session is stale",
        )
    return idx


def _next_opener(rows: list[_Row], idx: int) -> int | None:
    for j in range(idx + 1, len(rows)):
        if rows[j].is_opener:
            return j
    return None


def _turn_end(rows: list[_Row], idx: int) -> int:
    """Index of the last row the turn opened at ``idx`` wrote (``idx`` itself
    when it wrote nothing yet)."""

    stop = _next_opener(rows, idx)
    end = idx
    for j in range(idx + 1, len(rows) if stop is None else stop):
        r = rows[j]
        if r.role in _TURN_ROLES or r.is_mid_turn_user:
            end = j
    return end


def rewind(
    conn: sqlite3.Connection,
    session_id: str,
    anchor: dict[str, Any],
    *,
    require_latest: bool = False,
    missing_ok: bool = False,
) -> dict[str, Any]:
    """Forget the anchored turn and everything after it. See the module
    docstring. Returns ``{ok, found, removed, kept, text, client_message_id,
    cut_seq}``; with ``missing_ok`` an unknown anchor returns ``found:
    false`` instead of a 422."""

    if runtime.turn_running(session_id):
        raise SessionOpError(
            409, "turn_running", "a turn is running in this session — stop it first"
        )
    with _immediate(conn):
        rows = _load_rows(conn, session_id)
        try:
            idx = _resolve(rows, anchor)
        except SessionOpError as exc:
            if missing_ok and exc.code == "anchor_not_found":
                return {
                    "ok": True, "found": False, "removed": 0, "kept": 0,
                    "text": None, "client_message_id": None, "cut_seq": None,
                }
            raise
        if require_latest and _next_opener(rows, idx) is not None:
            raise SessionOpError(
                409, "not_latest", "a later turn exists — only the latest turn can be rewound"
            )
        cut = idx
        while cut > 0 and rows[cut - 1].role == "date_marker":
            cut -= 1
        doomed = [r.id for r in rows[cut:] if r.role not in _KEEP_ON_REWIND]
        kept = sum(1 for r in rows[cut:] if r.role in _KEEP_ON_REWIND)
        conn.executemany("DELETE FROM messages WHERE id = ?", [(i,) for i in doomed])
    runtime.reset_session_state(session_id)
    opener = rows[idx]
    return {
        "ok": True,
        "found": True,
        "removed": len(doomed),
        "kept": kept,
        "text": opener.content.get("text", ""),
        "client_message_id": opener.content.get("client_message_id"),
        "cut_seq": rows[cut].seq,
    }


def fork(
    conn: sqlite3.Connection,
    session_id: str,
    anchor: dict[str, Any] | None = None,
    *,
    remap_client_message_ids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Copy the session's history through the end of the anchored turn (the
    whole session when ``anchor`` is None) into a new session. See the
    module docstring.

    ``remap_client_message_ids`` renames ``client_message_id`` on copied
    user rows (old → new), so a client that keeps its own copy of the
    transcript under new ids can anchor the fork's turns with them.

    Returns ``{id, forked_from, copied, first_id, last_id, through_seq}``,
    plus ``tool_policy`` (the policy the fork inherited, as enforced) when
    the source session has one.
    """

    remap = remap_client_message_ids or {}
    with _immediate(conn):
        src = conn.execute(
            "SELECT agent_name, kind, project_id, metadata_json FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if src is None:  # deleted while the request body was read
            raise SessionOpError(404, "unknown_session", "unknown session")
        rows = _load_rows(conn, session_id)
        if anchor is None:
            if runtime.turn_running(session_id):
                raise SessionOpError(
                    409,
                    "turn_running",
                    "a turn is running in this session — fork from a finished turn",
                )
            end = len(rows) - 1
        else:
            idx = _resolve(rows, anchor)
            if _next_opener(rows, idx) is None and runtime.turn_running(session_id):
                raise SessionOpError(
                    409,
                    "turn_running",
                    "that turn is still running — fork once it has finished",
                )
            end = _turn_end(rows, idx)
        picked = rows[: end + 1] + [r for r in rows[end + 1:] if r.role == "session_context"]

        # The whole metadata object is copied, tool policy included: there is
        # no way to pass a different one, so a fork is never wider.
        metadata = json.loads(src["metadata_json"]) if src["metadata_json"] else None
        new_id = runtime.create_session(
            conn,
            src["agent_name"],
            src["kind"],
            project_id=src["project_id"],
            metadata=metadata if isinstance(metadata, dict) else None,
        )
        tool_policy = tools.session_tool_policy(
            metadata if isinstance(metadata, dict) else None
        )
        ids: list[int] = []
        for seq, r in enumerate(picked):
            content_json = r.content_json
            if r.role == "user" and r.content.get("client_message_id") in remap:
                content = dict(r.content)
                content["client_message_id"] = remap[r.content["client_message_id"]]
                content_json = json.dumps(content)
            cur = conn.execute(
                "INSERT INTO messages(session_id, seq, role, content_json, created_at) "
                "VALUES (?,?,?,?,?)",
                (new_id, seq, r.role, content_json, r.created_at),
            )
            ids.append(int(cur.lastrowid))
    result = {
        "id": new_id,
        "forked_from": session_id,
        "copied": len(ids),
        "first_id": ids[0] if ids else None,
        "last_id": ids[-1] if ids else None,
        "through_seq": rows[end].seq if end >= 0 else None,
    }
    if tool_policy is not None:
        result["tool_policy"] = tool_policy
    return result
