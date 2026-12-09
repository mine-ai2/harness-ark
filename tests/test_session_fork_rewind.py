"""Session history surgery: POST /agents/{name}/sessions/{sid}/rewind and
/fork (ark/session_ops.py). A turn is named by its opener — a non-mid-turn
UserText — via client_message_id, message_id, or the legacy
opener_from_end + expect_text form."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from ark import broker, projects, runtime
from ark.config import AgentConfig, Config, ProviderConfig, ServerConfig
from ark.server import create_app
from ark.types import (
    AssistantText,
    CompactionSummary,
    DateMarker,
    ProjectAssignmentChanged,
    RunError,
    SessionContext,
    ToolCall,
    ToolResult,
    TurnMetrics,
    UploadMessage,
    UserText,
)

H = {"Authorization": "Bearer x"}


def make_config(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return Config(
        server=ServerConfig(host="127.0.0.1", port=7777, auth_secret="x"),
        providers={"a": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools={},
        agents={"scribe": AgentConfig(name="scribe", provider="a", model="m", workspace=ws)},
    )


@pytest.fixture(autouse=True)
def _clean_registries():
    runtime._active_turns.clear()
    runtime._session_loaded_skills.clear()
    yield
    runtime._active_turns.clear()
    runtime._session_loaded_skills.clear()


@pytest.fixture
def client(ark_home, tmp_path):
    return TestClient(create_app(make_config(tmp_path)))


def _session(client, **body) -> str:
    return client.post("/agents/scribe/sessions", headers=H, json=body or None).json()["id"]


def _add(client, sid, *msgs) -> list[int]:
    return [runtime.append_message(client.app.state.conn, sid, m) for m in msgs]


def _kinds(client, sid) -> list[str]:
    return [type(m).__name__ for m in runtime.load_history(client.app.state.conn, sid)]


def _two_turns(client, sid) -> dict[str, list[int]]:
    """Turn 1 (cid a) with a tool round trip, then turn 2 (cid b)."""
    t1 = _add(
        client, sid,
        UserText(text="first question", client_message_id="a"),
        ToolCall(id="t1", name="read", input={}),
        ToolResult(call_id="t1", output="r", name="read"),
        AssistantText(text="first answer"),
        TurnMetrics(input_tokens=10, output_tokens=5, model="m"),
    )
    t2 = _add(
        client, sid,
        UserText(text="second question", client_message_id="b"),
        AssistantText(text="second answer"),
        TurnMetrics(input_tokens=12, output_tokens=6, model="m"),
    )
    return {"t1": t1, "t2": t2}


class _Running:
    """Stands in for a live turn task in runtime._active_turns."""

    def done(self) -> bool:
        return False


def _rewind(client, sid, **body):
    return client.post(f"/agents/scribe/sessions/{sid}/rewind", headers=H, json=body)


def _fork(client, sid, body=None):
    return client.post(f"/agents/scribe/sessions/{sid}/fork", headers=H, json=body)


# ---------------------------------------------------------------------------
# rewind
# ---------------------------------------------------------------------------


def test_rewind_removes_the_anchored_turn_and_everything_after(client):
    sid = _session(client)
    _two_turns(client, sid)

    r = _rewind(client, sid, anchor={"client_message_id": "b"})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "ok": True, "found": True, "removed": 3, "kept": 0,
        "text": "second question", "client_message_id": "b", "cut_seq": 5,
    }
    assert _kinds(client, sid) == [
        "UserText", "ToolCall", "ToolResult", "AssistantText", "TurnMetrics",
    ]


def test_rewind_of_an_earlier_turn_takes_the_later_turns_with_it(client):
    sid = _session(client)
    _two_turns(client, sid)
    r = _rewind(client, sid, anchor={"client_message_id": "a"})
    assert r.status_code == 200
    assert r.json()["removed"] == 8
    assert _kinds(client, sid) == []


def test_rewind_require_latest_refuses_an_earlier_turn(client):
    sid = _session(client)
    _two_turns(client, sid)
    r = _rewind(client, sid, anchor={"client_message_id": "a"}, require_latest=True)
    assert r.status_code == 409
    assert r.json()["code"] == "not_latest"
    assert len(_kinds(client, sid)) == 8  # nothing touched


def test_rewind_removes_the_date_marker_written_for_the_turn(client):
    sid = _session(client)
    _add(client, sid, UserText(text="q1", client_message_id="a"), AssistantText(text="a1"))
    _add(
        client, sid,
        DateMarker(from_date="2026-12-08", to_date="2026-12-09", elapsed_days=1, timezone="UTC"),
        UserText(text="q2", client_message_id="b"),
        AssistantText(text="a2"),
    )
    r = _rewind(client, sid, anchor={"client_message_id": "b"})
    assert r.json()["removed"] == 3
    assert _kinds(client, sid) == ["UserText", "AssistantText"]


def test_rewind_keeps_a_compaction_written_before_the_opener(client):
    sid = _session(client)
    _add(client, sid, UserText(text="q1"), AssistantText(text="a1"))
    _add(
        client, sid,
        CompactionSummary(text="summary so far", reason="auto"),
        UserText(text="q2", client_message_id="b"),
        AssistantText(text="a2"),
    )
    _rewind(client, sid, anchor={"client_message_id": "b"})
    assert _kinds(client, sid) == ["UserText", "AssistantText", "CompactionSummary"]


def test_rewind_keeps_uploads_context_and_project_changes_after_the_cut_in_place(client):
    sid = _session(client)
    ids = _two_turns(client, sid)
    kept_ids = _add(
        client, sid,
        UploadMessage(path="uploads/later.pdf", original_name="later.pdf", size=3),
        SessionContext(text="attached later", name="attached:x"),
        ProjectAssignmentChanged(
            from_project_id=None, to_project_id="p", from_project_name=None,
            to_project_name="P", from_root=None, to_root="/r", changed_at=1,
        ),
    )
    r = _rewind(client, sid, anchor={"client_message_id": "b"})
    assert r.json()["removed"] == 3 and r.json()["kept"] == 3
    conn = client.app.state.conn
    rows = conn.execute(
        "SELECT id, role FROM messages WHERE session_id = ? ORDER BY seq", (sid,)
    ).fetchall()
    assert [row["id"] for row in rows] == ids["t1"] + kept_ids  # same ids, same order
    # A new append still lands after them, with an id above every deleted id.
    new_id = runtime.append_message(conn, sid, UserText(text="again", client_message_id="b"))
    assert new_id > max(ids["t2"])
    assert _kinds(client, sid)[-1] == "UserText"


def test_rewind_by_message_id(client):
    sid = _session(client)
    ids = _two_turns(client, sid)
    r = _rewind(client, sid, anchor={"message_id": ids["t2"][0]})
    assert r.status_code == 200 and r.json()["removed"] == 3


def test_rewind_by_message_id_of_a_non_user_row_is_not_found(client):
    sid = _session(client)
    ids = _two_turns(client, sid)
    r = _rewind(client, sid, anchor={"message_id": ids["t2"][1]})
    assert r.status_code == 422 and r.json()["code"] == "anchor_not_found"


def test_rewind_legacy_anchor_matches_by_position_and_text(client):
    sid = _session(client)
    _add(client, sid, UserText(text="old one"), AssistantText(text="x"))
    _add(client, sid, UserText(text="  latest one "), AssistantText(text="y"))
    r = _rewind(client, sid, anchor={"opener_from_end": 0, "expect_text": "latest one"})
    assert r.status_code == 200 and r.json()["client_message_id"] is None
    assert _kinds(client, sid) == ["UserText", "AssistantText"]


def test_rewind_legacy_anchor_with_the_wrong_text_is_refused(client):
    sid = _session(client)
    _add(client, sid, UserText(text="old one"), AssistantText(text="x"))
    _add(client, sid, UserText(text="latest one"), AssistantText(text="y"))
    r = _rewind(client, sid, anchor={"opener_from_end": 1, "expect_text": "latest one"})
    assert r.status_code == 422 and r.json()["code"] == "anchor_mismatch"
    r = _rewind(client, sid, anchor={"opener_from_end": 5, "expect_text": "x"})
    assert r.status_code == 422 and r.json()["code"] == "anchor_not_found"
    assert len(_kinds(client, sid)) == 4


def test_rewind_refuses_a_mid_turn_message_as_anchor(client):
    sid = _session(client)
    _add(
        client, sid,
        UserText(text="go", client_message_id="a"),
        ToolCall(id="t1", name="read", input={}),
        ToolResult(call_id="t1", output="r", name="read"),
        UserText(text="also this", mid_turn=True, client_message_id="mid"),
        AssistantText(text="done"),
    )
    r = _rewind(client, sid, anchor={"client_message_id": "mid"})
    assert r.status_code == 422 and r.json()["code"] == "anchor_mid_turn"
    # The turn's opener rewinds it, mid-turn text included.
    r = _rewind(client, sid, anchor={"client_message_id": "a"})
    assert r.json()["removed"] == 5


def test_rewind_unknown_anchor(client):
    sid = _session(client)
    _two_turns(client, sid)
    r = _rewind(client, sid, anchor={"client_message_id": "nope"})
    assert r.status_code == 422
    assert r.json() == {"ok": False, "code": "anchor_not_found", "message": r.json()["message"]}


def test_rewind_missing_ok_answers_found_false(client):
    sid = _session(client)
    _two_turns(client, sid)
    r = _rewind(client, sid, anchor={"client_message_id": "nope"}, missing_ok=True)
    assert r.status_code == 200
    assert r.json()["found"] is False and r.json()["removed"] == 0
    assert len(_kinds(client, sid)) == 8


def test_rewind_refuses_while_a_turn_runs(client):
    sid = _session(client)
    _two_turns(client, sid)
    runtime._active_turns[sid] = _Running()
    r = _rewind(client, sid, anchor={"client_message_id": "b"})
    assert r.status_code == 409 and r.json()["code"] == "turn_running"
    assert len(_kinds(client, sid)) == 8


def test_rewind_resets_loaded_skills_and_publishes(client):
    sid = _session(client)
    _two_turns(client, sid)
    runtime.loaded_skills(sid).add("deal-review")
    seen: list[dict] = []
    with patch.object(broker, "publish", side_effect=lambda _sid, ev: seen.append(ev)):
        _rewind(client, sid, anchor={"client_message_id": "b"})
    assert runtime.loaded_skills(sid) == set()
    assert seen == [{
        "type": "session_rewound", "session_id": sid, "agent_name": "scribe",
        "removed": 3, "cut_seq": 5, "client_message_id": "b",
    }]


def test_rewind_missing_ok_does_not_publish(client):
    sid = _session(client)
    seen: list[dict] = []
    with patch.object(broker, "publish", side_effect=lambda _sid, ev: seen.append(ev)):
        _rewind(client, sid, anchor={"client_message_id": "x"}, missing_ok=True)
    assert seen == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"anchor": "b"},
        {"anchor": {}},
        {"anchor": {"client_message_id": "a", "message_id": 1}},
        {"anchor": {"client_message_id": ""}},
        {"anchor": {"message_id": "1"}},
        {"anchor": {"message_id": True}},
        {"anchor": {"opener_from_end": 0}},
        {"anchor": {"opener_from_end": -1, "expect_text": "x"}},
    ],
)
def test_rewind_malformed_anchor_is_400(client, body):
    sid = _session(client)
    r = _rewind(client, sid, **body)
    assert r.status_code == 400 and r.json()["code"] == "bad_anchor"


def test_rewind_non_object_body_is_400(client):
    sid = _session(client)
    r = client.post(f"/agents/scribe/sessions/{sid}/rewind", headers=H, json=[1])
    assert r.status_code == 400 and r.json()["code"] == "bad_request"


def test_rewind_unknown_session_or_agent_is_404(client):
    assert _rewind(client, "nope", anchor={"message_id": 1}).status_code == 404
    sid = _session(client)
    r = client.post(f"/agents/ghost/sessions/{sid}/rewind", headers=H, json={})
    assert r.status_code == 404


def test_rewind_requires_auth(client):
    sid = _session(client)
    r = client.post(f"/agents/scribe/sessions/{sid}/rewind", json={})
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# fork
# ---------------------------------------------------------------------------


def test_fork_copies_through_the_end_of_the_anchored_turn(client):
    sid = _session(client)
    _add(client, sid, SessionContext(text="early ctx", name="focus"))
    _add(
        client, sid,
        UserText(text="first question", client_message_id="a"),
        ToolCall(id="t1", name="read", input={}),
        ToolResult(call_id="t1", output="r", name="read"),
        AssistantText(text="first answer"),
        TurnMetrics(input_tokens=10, output_tokens=5, model="m"),
        # Between turns: belongs to neither turn.
        UploadMessage(path="uploads/for-q2.pdf", original_name="for-q2.pdf", size=3),
        SessionContext(text="late ctx", name="attached:x"),
        DateMarker(from_date="2026-12-08", to_date="2026-12-09", elapsed_days=1, timezone="UTC"),
        UserText(text="second question", client_message_id="b"),
        AssistantText(text="second answer"),
    )

    r = _fork(client, sid, {"anchor": {"client_message_id": "a"}})
    assert r.status_code == 201, r.text
    body = r.json()
    new = body["id"]
    assert new != sid and body["forked_from"] == sid
    assert body["copied"] == 7 and body["through_seq"] == 5
    assert _kinds(client, new) == [
        "SessionContext", "UserText", "ToolCall", "ToolResult", "AssistantText",
        "TurnMetrics", "SessionContext",
    ]
    conn = client.app.state.conn
    rows = conn.execute(
        "SELECT id, seq, created_at FROM messages WHERE session_id = ? ORDER BY seq", (new,)
    ).fetchall()
    assert [row["seq"] for row in rows] == list(range(7))
    assert (body["first_id"], body["last_id"]) == (rows[0]["id"], rows[-1]["id"])
    src_created = conn.execute(
        "SELECT created_at FROM messages WHERE session_id = ? AND role != 'upload' "
        "ORDER BY seq LIMIT 6", (sid,),
    ).fetchall()
    assert [row["created_at"] for row in rows[:6]] == [row["created_at"] for row in src_created]
    # The source is untouched.
    assert len(_kinds(client, sid)) == 11


def test_fork_context_matches_the_source(client):
    sid = _session(client, context="be terse")
    _two_turns(client, sid)
    _add(client, sid, SessionContext(text="focus block", name="focus"))
    new = _fork(client, sid, {"anchor": {"client_message_id": "a"}}).json()["id"]

    def shape(s):
        ctx = client.get(f"/agents/scribe/sessions/{s}/context", headers=H).json()
        return ctx["system_prompt_bytes"], [(b["name"], b["bytes"]) for b in ctx["blocks"]]

    assert shape(new) == shape(sid)


def test_fork_copies_project_metadata_and_kind(client, tmp_path):
    proj = projects.create(client.app.state.conn, name="P", root=str(tmp_path / "proj"))
    sid = _session(client, project_id=proj.id, metadata={"model": "x", "callback": "y"})
    _two_turns(client, sid)
    new = _fork(client, sid, {"anchor": {"client_message_id": "b"}}).json()["id"]
    conn = client.app.state.conn
    row = conn.execute(
        "SELECT kind, project_id, metadata_json, cron_id FROM sessions WHERE id = ?", (new,)
    ).fetchone()
    assert row["kind"] == "conversational"
    assert row["project_id"] == proj.id
    assert json.loads(row["metadata_json"]) == {"model": "x", "callback": "y"}
    assert row["cron_id"] is None
    assert len(_kinds(client, new)) == 8


def test_fork_without_anchor_copies_everything(client):
    sid = _session(client)
    _two_turns(client, sid)
    body = _fork(client, sid).json()
    assert body["copied"] == 8 and body["through_seq"] == 7
    assert _kinds(client, body["id"]) == _kinds(client, sid)


def test_fork_of_an_empty_session(client):
    sid = _session(client)
    body = _fork(client, sid, {}).json()
    assert body["copied"] == 0 and body["first_id"] is None and body["through_seq"] is None


def test_fork_remaps_client_message_ids(client):
    sid = _session(client)
    _two_turns(client, sid)
    new = _fork(
        client, sid,
        {"anchor": {"client_message_id": "b"}, "remap_client_message_ids": {"a": "A2", "b": "B2"}},
    ).json()["id"]
    users = [m for m in runtime.load_history(client.app.state.conn, new) if isinstance(m, UserText)]
    assert [u.client_message_id for u in users] == ["A2", "B2"]
    # …and the new ids anchor a rewind in the fork.
    r = _rewind(client, new, anchor={"client_message_id": "B2"})
    assert r.status_code == 200 and r.json()["removed"] == 3


def test_fork_keeps_a_stopped_turns_rows_as_they_are(client):
    sid = _session(client)
    _add(
        client, sid,
        UserText(text="go", client_message_id="a"),
        ToolCall(id="t1", name="read", input={}),
        RunError(code="stopped", message="stopped"),
    )
    body = _fork(client, sid, {"anchor": {"client_message_id": "a"}}).json()
    assert _kinds(client, body["id"]) == ["UserText", "ToolCall", "RunError"]


def test_fork_refuses_the_running_turn_but_allows_an_earlier_one(client):
    sid = _session(client)
    _two_turns(client, sid)
    runtime._active_turns[sid] = _Running()
    r = _fork(client, sid, {"anchor": {"client_message_id": "b"}})
    assert r.status_code == 409 and r.json()["code"] == "turn_running"
    r = _fork(client, sid)
    assert r.status_code == 409 and r.json()["code"] == "turn_running"
    r = _fork(client, sid, {"anchor": {"client_message_id": "a"}})
    assert r.status_code == 201 and r.json()["copied"] == 5


def test_fork_anchor_errors(client):
    sid = _session(client)
    _two_turns(client, sid)
    assert _fork(client, sid, {"anchor": {"client_message_id": "zz"}}).json()["code"] == "anchor_not_found"
    r = _fork(client, sid, {"anchor": {"opener_from_end": 0, "expect_text": "nope"}})
    assert r.status_code == 422 and r.json()["code"] == "anchor_mismatch"
    r = _fork(client, sid, {"remap_client_message_ids": {"a": 1}})
    assert r.status_code == 400 and r.json()["code"] == "bad_request"
    r = _fork(client, sid, {"anchor": {"message_id": "x"}})
    assert r.status_code == 400 and r.json()["code"] == "bad_anchor"


def test_fork_unknown_session_is_404(client):
    assert _fork(client, "nope").status_code == 404


def test_fork_then_rewind_leaves_the_source_alone(client):
    sid = _session(client)
    _two_turns(client, sid)
    new = _fork(client, sid).json()["id"]
    _rewind(client, new, anchor={"client_message_id": "a"})
    assert _kinds(client, new) == []
    assert len(_kinds(client, sid)) == 8


# ---------------------------------------------------------------------------
# atomicity
# ---------------------------------------------------------------------------


def test_rewind_runs_as_one_transaction(ark_home, tmp_path):
    """A failure after the delete rolls the whole cut back."""
    from ark import db, session_ops

    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    runtime.append_message(conn, sid, UserText(text="q", client_message_id="a"))
    runtime.append_message(conn, sid, AssistantText(text="a"))

    class _Boom(Exception):
        pass

    class _Conn:
        def execute(self, *args):
            return conn.execute(*args)

        def executemany(self, sql, params):
            conn.executemany(sql, params)
            raise _Boom()

    with pytest.raises(_Boom):
        session_ops.rewind(_Conn(), sid, {"client_message_id": "a"})
    assert len(runtime.load_history(conn, sid)) == 2
    assert not conn.in_transaction
