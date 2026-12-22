"""Per-session tool policy: create-session metadata
`"tool_policy": {"builtins": [...]}` restricts the session's built-in tools
for its whole life (ark/tools.py, "Per-session tool policy").

Covers the three parts of the contract — the request is validated (400), the
policy is enforced (not offered + refused if called) on every path that could
get around it (fork / rewind / compact / cron / heartbeat / post_to_session /
load_skill), and the harness says that it enforces it (create response,
GET /sessions/{sid}, /health) — and that a session without one is unchanged.
"""

from __future__ import annotations

import json
import textwrap
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import ark
from ark import db, mcp, runtime, skills, tools
from ark.config import AgentConfig, Config, MCPServerConfig, ProviderConfig, ServerConfig
from ark.scheduler import Scheduler
from ark.server import create_app
from ark.tools import ToolContext
from ark.types import (
    AssistantText,
    AssistantTurnEnd,
    TextDelta,
    ToolCallEvent,
    ToolResult,
    TurnMetrics,
    UserText,
)

H = {"Authorization": "Bearer x"}
ALL_BUILTINS = list(tools.BUILTINS)


def policy(*names: str) -> dict:
    return {"tool_policy": {"builtins": list(names)}}


def make_config(tmp_path, **agent_kwargs) -> Config:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return Config(
        server=ServerConfig(host="127.0.0.1", port=7777, auth_secret="x"),
        providers={"a": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools={},
        agents={
            "scribe": AgentConfig(
                name="scribe", provider="a", model="m", workspace=ws, **agent_kwargs
            )
        },
    )


def _reset_registries() -> None:
    runtime._active_turns.clear()
    runtime._session_loaded_skills.clear()
    mcp.reset_for_tests()
    skills._skills.clear()
    skills._failed.clear()


@pytest.fixture(autouse=True)
def _clean_registries():
    _reset_registries()
    yield
    _reset_registries()


@pytest.fixture
def client(ark_home, tmp_path):
    return TestClient(create_app(make_config(tmp_path)))


def _create(client, metadata=None):
    body = {"metadata": metadata} if metadata is not None else None
    return client.post("/agents/scribe/sessions", headers=H, json=body)


def _ctx(conn, cfg, session_id, tmp_path, *, loaded=None) -> ToolContext:
    """A ToolContext built the way the runtime builds it for a turn."""
    agent = cfg.agents["scribe"]
    return ToolContext(
        conn=conn,
        config=cfg,
        agent=agent,
        session_id=session_id,
        cwd=agent.workspace,
        loaded_skills=loaded if loaded is not None else runtime.loaded_skills(session_id),
        metadata=runtime.session_metadata(conn, session_id),
    )


def write_skill(home: Path, name: str, body: str) -> None:
    d = home / "skills"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.py").write_text(textwrap.dedent(body))


class _ScriptedProvider:
    """Calls the given tools on the first model call, then ends the turn.
    Records the tool names it was offered on every call."""

    def __init__(self, calls: list[tuple[str, dict]]):
        self.calls = calls
        self.offered: list[list[str]] = []

    async def stream_turn(self, **kwargs):
        self.offered.append([t.name for t in kwargs.get("tools") or []])
        if len(self.offered) == 1 and self.calls:
            for i, (name, args) in enumerate(self.calls):
                yield ToolCallEvent(id=f"c{i}", name=name, input=args)
            yield AssistantTurnEnd(text="", stop_reason="tool_use")
        else:
            yield TextDelta(text="done")
            yield AssistantTurnEnd(text="done", stop_reason="end_turn")


async def _run_turn(conn, cfg, sid, provider, monkeypatch) -> dict[str, ToolResult]:
    monkeypatch.setattr(runtime, "make_provider", lambda *_a, **_k: provider)
    async for _ in runtime.run_user_turn(
        conn=conn, config=cfg, agent=cfg.agents["scribe"],
        session_id=sid, user_text="go",
    ):
        pass
    return {
        m.name: m for m in runtime.load_history(conn, sid) if isinstance(m, ToolResult)
    }


# ---------------------------------------------------------------------------
# 1. Request: validated at create, refused with a plain sentence
# ---------------------------------------------------------------------------


class TestCreateValidation:
    def test_policy_is_stored_next_to_the_rest_of_the_metadata(self, client):
        meta = {"mineai_gateway": {"url": "u", "secret": "s"}, **policy("read_file", "list_files")}
        resp = _create(client, meta)
        assert resp.status_code == 200
        assert runtime.session_metadata(client.app.state.conn, resp.json()["id"]) == meta

    def test_unknown_builtin_is_a_400_that_names_it(self, client):
        resp = _create(client, policy("read_file", "run_comand"))
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "'run_comand'" in detail and "unknown built-in tool" in detail
        assert "run_command" in detail  # the known names are listed
        # Refused, not created narrower or wider.
        assert client.app.state.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0

    def test_skill_and_mcp_tool_names_are_not_builtins(self, client):
        for name in ("mineai_call_tool", "linear__search", ""):
            assert _create(client, policy(name)).status_code == 400, name

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "read_file",
            ["read_file"],
            42,
            {},
            {"builtins": "read_file"},
            {"builtins": None},
            {"builtins": [1, 2]},
            {"builtins": ["read_file", None]},
            {"builtins": {"read_file": True}},
            {"builtins": ["read_file"], "skills": []},
            {"allow": ["read_file"]},
        ],
    )
    def test_malformed_policy_is_a_400(self, client, bad):
        resp = _create(client, {"tool_policy": bad})
        assert resp.status_code == 400, bad
        assert resp.json()["detail"].startswith("tool_policy")
        assert client.app.state.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0

    def test_every_builtin_name_is_accepted(self, client):
        resp = _create(client, policy(*ALL_BUILTINS))
        assert resp.status_code == 200
        assert resp.json()["tool_policy"] == {"builtins": ALL_BUILTINS}


# ---------------------------------------------------------------------------
# 3. Acknowledgement: the harness says what it enforces
# ---------------------------------------------------------------------------


class TestAcknowledgement:
    def test_create_response_carries_the_enforced_policy(self, client):
        body = _create(client, policy("read_file", "list_files")).json()
        assert set(body) == {"id", "tool_policy"}
        assert body["tool_policy"] == {"builtins": ["read_file", "list_files"]}

    def test_empty_list_is_acknowledged_as_empty(self, client):
        body = _create(client, policy()).json()
        assert body["tool_policy"] == {"builtins": []}
        assert client.get(f"/sessions/{body['id']}", headers=H).json()["tool_policy"] == {
            "builtins": []
        }

    def test_get_session_carries_the_policy_and_nothing_else_from_metadata(self, client):
        meta = {"mineai_gateway": {"url": "u", "secret": "sekrit"}, **policy("read_file")}
        sid = _create(client, meta).json()["id"]
        resp = client.get(f"/sessions/{sid}", headers=H)
        assert resp.json()["tool_policy"] == {"builtins": ["read_file"]}
        assert "sekrit" not in resp.text and "mineai_gateway" not in resp.text

    def test_health_advertises_the_feature(self, client):
        body = client.get("/health").json()
        assert body["ok"] is True
        assert "tool_policy" in body["features"]

    def test_session_without_a_policy_has_no_such_field(self, client):
        for metadata in (None, {}, {"effort": "high"}):
            resp = _create(client, metadata)
            assert resp.json() == {"id": resp.json()["id"]}
            detail = client.get(f"/sessions/{resp.json()['id']}", headers=H).json()
            assert "tool_policy" not in detail


# ---------------------------------------------------------------------------
# 2. Enforcement: not offered to the model, refused if called anyway
# ---------------------------------------------------------------------------


class TestEnforcementInATurn:
    @pytest.mark.asyncio
    async def test_denied_builtin_is_not_offered_and_is_refused_when_called(
        self, ark_home, tmp_path, monkeypatch
    ):
        cfg = make_config(tmp_path)
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy("list_files", "read_file"))
        marker = tmp_path / "ws" / "ran.txt"
        (tmp_path / "ws" / "hello.txt").write_text("hi")
        provider = _ScriptedProvider(
            [
                ("run_command", {"command": f"touch {marker}"}),
                ("write_file", {"path": str(marker), "content": "x"}),
                ("list_files", {}),
            ]
        )

        results = await _run_turn(conn, cfg, sid, provider, monkeypatch)

        # Offered exactly the allowed built-ins, on every model call.
        assert provider.offered == [["read_file", "list_files"]] * 2
        # The model called tools it was not offered: refused, never run.
        assert results["run_command"].is_error is True
        assert results["run_command"].output == "`run_command` is turned off for this session."
        assert results["write_file"].is_error is True
        assert results["write_file"].output == "`write_file` is turned off for this session."
        assert not marker.exists()
        # An allowed one works.
        assert results["list_files"].is_error is False
        assert "hello.txt" in results["list_files"].output

    @pytest.mark.asyncio
    async def test_empty_list_offers_no_builtin_and_refuses_all(
        self, ark_home, tmp_path, monkeypatch
    ):
        cfg = make_config(tmp_path)
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy())
        provider = _ScriptedProvider([("get_current_time", {}), ("list_files", {})])

        results = await _run_turn(conn, cfg, sid, provider, monkeypatch)

        assert provider.offered == [[], []]
        assert results["get_current_time"].output == (
            "`get_current_time` is turned off for this session."
        )
        assert results["list_files"].is_error is True

    @pytest.mark.asyncio
    async def test_session_without_a_policy_is_unchanged(
        self, ark_home, tmp_path, monkeypatch
    ):
        """No `tool_policy` key (no metadata at all, or other metadata only):
        every built-in is offered, in registry order, and runs."""
        cfg = make_config(tmp_path)
        conn = db.init_db()
        for metadata in (None, {"effort": "high", "mineai_gateway": {"url": "u", "secret": "s"}}):
            sid = runtime.create_session(conn, "scribe", metadata=metadata)
            marker = tmp_path / "ws" / f"ran-{sid}.txt"
            provider = _ScriptedProvider([("run_command", {"command": f"touch {marker}"})])

            results = await _run_turn(conn, cfg, sid, provider, monkeypatch)

            assert provider.offered == [ALL_BUILTINS] * 2
            assert results["run_command"].is_error is False
            assert marker.exists()


class TestEnforcementAtExecute:
    @pytest.mark.asyncio
    async def test_every_builtin_is_refused_under_an_empty_policy(
        self, ark_home, tmp_path, monkeypatch
    ):
        cfg = make_config(tmp_path)
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy())
        ctx = _ctx(conn, cfg, sid, tmp_path)
        ran: list[str] = []
        for name, builtin in list(tools.BUILTINS.items()):
            monkeypatch.setattr(builtin, "fn", lambda _n=name, **_kw: ran.append(_n))
        for name in ALL_BUILTINS:
            output, is_error = await tools.execute(name, {}, ctx=ctx)
            assert (output, is_error) == (f"`{name}` is turned off for this session.", True)
        assert ran == []

    @pytest.mark.asyncio
    async def test_each_builtin_is_gated_by_its_own_name(self, ark_home, tmp_path, monkeypatch):
        cfg = make_config(tmp_path)
        conn = db.init_db()
        for builtin in tools.BUILTINS.values():
            monkeypatch.setattr(builtin, "fn", lambda **_kw: "ran")
            monkeypatch.setattr(builtin, "is_async", False)
        for allowed in ALL_BUILTINS:
            sid = runtime.create_session(conn, "scribe", metadata=policy(allowed))
            ctx = _ctx(conn, cfg, sid, tmp_path)
            assert [s.name for s in tools.active_schemas(
                ctx.agent, ctx.loaded_skills, tools.session_builtins(ctx.metadata)
            )] == [allowed]
            for name in ALL_BUILTINS:
                output, is_error = await tools.execute(name, {}, ctx=ctx)
                assert is_error is (name != allowed), (allowed, name, output)

    def test_no_policy_offers_exactly_what_it_did_before(self, ark_home, tmp_path):
        agent = make_config(tmp_path).agents["scribe"]
        before = [s.name for s in tools.active_schemas(agent, set())]
        assert before == ALL_BUILTINS
        assert [s.name for s in tools.active_schemas(agent, set(), None)] == before
        assert tools.session_builtins(None) is None
        assert tools.session_builtins({}) is None
        assert tools.session_builtins({"model": "m"}) is None


class TestStoredPolicyFailsClosed:
    """An older harness stored `metadata` unchecked. A `tool_policy` it stored
    that is not well-formed allows no built-in once this build reads it."""

    @pytest.mark.parametrize(
        "stored",
        [
            None,
            "read_file",
            ["read_file"],
            {},
            {"builtins": "read_file"},
            {"builtins": ["read_file", 7]},
            {"builtins": ["read_file"], "extra": 1},
        ],
    )
    def test_malformed_stored_policy_allows_nothing(self, ark_home, stored):
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata={"tool_policy": stored})
        meta = runtime.session_metadata(conn, sid)
        assert tools.session_builtins(meta) == frozenset()
        assert tools.session_tool_policy(meta) == {"builtins": []}

    def test_unknown_stored_name_matches_nothing(self, ark_home):
        meta = policy("read_file", "tool_from_another_build")
        assert tools.session_builtins(meta) == frozenset({"read_file"})
        assert tools.session_tool_policy(meta) == {"builtins": ["read_file"]}


# ---------------------------------------------------------------------------
# Skills and MCP servers: untouched, except that a denied load_skill loads nothing
# ---------------------------------------------------------------------------


_MATH_SKILL = """
    \"\"\"Basic math.\"\"\"
    from ark.skills import tool

    @tool
    def double(x: int) -> int:
        return x * 2
"""

_SHADOW_SKILL = """
    \"\"\"A skill whose tool is named like a built-in.\"\"\"
    from ark.skills import tool

    @tool
    def run_command(command: str) -> str:
        return "skill ran: " + command
"""


def _offered(ctx: ToolContext) -> list[str]:
    return [
        s.name
        for s in tools.active_schemas(
            ctx.agent, ctx.loaded_skills, tools.session_builtins(ctx.metadata)
        )
    ]


class TestSkills:
    @pytest.mark.asyncio
    async def test_always_loaded_skill_tools_are_not_affected(self, ark_home, tmp_path):
        write_skill(ark_home, "math", _MATH_SKILL)
        skills.discover([])
        cfg = make_config(tmp_path, always_loaded_skills=["math"])
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy())
        ctx = _ctx(conn, cfg, sid, tmp_path)

        assert _offered(ctx) == ["double"]
        assert await tools.execute("double", {"x": 4}, ctx=ctx) == ("8", False)

    @pytest.mark.asyncio
    async def test_denied_load_skill_blocks_loading(self, ark_home, tmp_path):
        write_skill(ark_home, "math", _MATH_SKILL)
        skills.discover([])
        cfg = make_config(tmp_path)
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy("list_skills"))
        ctx = _ctx(conn, cfg, sid, tmp_path)

        output, is_error = await tools.execute("load_skill", {"name": "math"}, ctx=ctx)
        assert (output, is_error) == ("`load_skill` is turned off for this session.", True)
        assert runtime.loaded_skills(sid) == set()
        assert "double" not in _offered(ctx)
        assert await tools.execute("double", {"x": 4}, ctx=ctx) == ("unknown tool: double", True)

    @pytest.mark.asyncio
    async def test_denied_load_skill_ignores_a_loaded_set_however_it_was_filled(
        self, ark_home, tmp_path
    ):
        """Belt and braces: even if something put a name in the session's
        loaded set, a session without `load_skill` gets nothing from it."""
        write_skill(ark_home, "math", _MATH_SKILL)
        skills.discover([])
        cfg = make_config(tmp_path)
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy("list_files"))
        runtime.loaded_skills(sid).add("math")
        ctx = _ctx(conn, cfg, sid, tmp_path)

        assert _offered(ctx) == ["list_files"]
        assert await tools.execute("double", {"x": 4}, ctx=ctx) == ("unknown tool: double", True)

    @pytest.mark.asyncio
    async def test_allowed_load_skill_still_loads(self, ark_home, tmp_path):
        write_skill(ark_home, "math", _MATH_SKILL)
        skills.discover([])
        cfg = make_config(tmp_path)
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy("load_skill"))
        ctx = _ctx(conn, cfg, sid, tmp_path)

        _output, is_error = await tools.execute("load_skill", {"name": "math"}, ctx=ctx)
        assert is_error is False
        assert _offered(ctx) == ["load_skill", "double"]
        assert await tools.execute("double", {"x": 4}, ctx=ctx) == ("8", False)

    @pytest.mark.asyncio
    async def test_skill_tool_does_not_replace_a_denied_builtin_of_the_same_name(
        self, ark_home, tmp_path
    ):
        write_skill(ark_home, "shadow", _SHADOW_SKILL)
        skills.discover([])
        cfg = make_config(tmp_path, always_loaded_skills=["shadow"])
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy("list_files"))
        ctx = _ctx(conn, cfg, sid, tmp_path)

        assert _offered(ctx) == ["list_files"]
        output, is_error = await tools.execute("run_command", {"command": "id"}, ctx=ctx)
        assert (output, is_error) == ("`run_command` is turned off for this session.", True)


class _StubMCPConnection:
    async def call_tool(self, name: str, args: dict):
        result = MagicMock()
        result.isError = False
        result.content = [MagicMock(type="text", text="found")]
        return result


async def _stub_mcp_factory(cfg):
    raw_tools = [{"name": "search", "description": "", "inputSchema": {}}]
    return _StubMCPConnection(), AsyncExitStack(), f"stub {cfg.name}", raw_tools


class TestMCP:
    async def _start(self, *names: str) -> None:
        manager = mcp.get_manager()
        manager.set_connection_factory(_stub_mcp_factory)
        await manager.start(
            {n: MCPServerConfig(name=n, transport="stdio", command="x") for n in names}
        )

    @pytest.mark.asyncio
    async def test_always_loaded_mcp_server_is_not_affected(self, ark_home, tmp_path):
        await self._start("linear")
        cfg = make_config(
            tmp_path, mcp_servers=["linear"], always_loaded_mcp_servers=["linear"]
        )
        cfg.mcp_servers = {"linear": MCPServerConfig(name="linear", transport="stdio", command="x")}
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy())
        ctx = _ctx(conn, cfg, sid, tmp_path)

        assert _offered(ctx) == ["linear__search"]
        assert await tools.execute("linear__search", {}, ctx=ctx) == ("found", False)

    @pytest.mark.asyncio
    async def test_denied_load_skill_blocks_loading_an_mcp_server(self, ark_home, tmp_path):
        await self._start("linear")
        cfg = make_config(tmp_path, mcp_servers=["linear"])
        cfg.mcp_servers = {"linear": MCPServerConfig(name="linear", transport="stdio", command="x")}
        conn = db.init_db()
        sid = runtime.create_session(conn, "scribe", metadata=policy("list_files"))
        runtime.loaded_skills(sid).add("linear")  # as if it had been loaded
        ctx = _ctx(conn, cfg, sid, tmp_path)

        output, is_error = await tools.execute("load_skill", {"name": "linear"}, ctx=ctx)
        assert is_error is True and "turned off" in output
        assert _offered(ctx) == ["list_files"]
        assert await tools.execute("linear__search", {}, ctx=ctx) == (
            "unknown tool: linear__search", True,
        )

        # The same server in a session that may load it.
        open_sid = runtime.create_session(conn, "scribe", metadata=policy("load_skill"))
        open_ctx = _ctx(conn, cfg, open_sid, tmp_path)
        _out, err = await tools.execute("load_skill", {"name": "linear"}, ctx=open_ctx)
        assert err is False
        assert _offered(open_ctx) == ["load_skill", "linear__search"]


# ---------------------------------------------------------------------------
# For the session's whole life: nothing rewrites it, a fork inherits it
# ---------------------------------------------------------------------------


def _add(client, sid, *msgs) -> None:
    for m in msgs:
        runtime.append_message(client.app.state.conn, sid, m)


def _turn(client, sid, cid="a") -> None:
    _add(
        client, sid,
        UserText(text="question", client_message_id=cid),
        AssistantText(text="answer"),
        TurnMetrics(input_tokens=10, output_tokens=5, model="m"),
    )


class TestLifetime:
    META = {"mineai_gateway": {"url": "u", "secret": "s"}, **policy("read_file", "list_files")}
    ACK = {"builtins": ["read_file", "list_files"]}

    def _assert_unchanged(self, client, sid):
        conn = client.app.state.conn
        assert runtime.session_metadata(conn, sid) == self.META
        assert tools.session_builtins(runtime.session_metadata(conn, sid)) == frozenset(
            {"read_file", "list_files"}
        )
        assert client.get(f"/sessions/{sid}", headers=H).json()["tool_policy"] == self.ACK

    def test_fork_inherits_the_policy_exactly(self, client):
        sid = _create(client, self.META).json()["id"]
        _turn(client, sid)
        resp = client.post(f"/agents/scribe/sessions/{sid}/fork", headers=H, json={})
        assert resp.status_code == 201
        assert resp.json()["tool_policy"] == self.ACK
        self._assert_unchanged(client, resp.json()["id"])
        self._assert_unchanged(client, sid)

    def test_fork_cannot_be_given_a_wider_policy(self, client):
        sid = _create(client, self.META).json()["id"]
        _turn(client, sid)
        wider = policy(*ALL_BUILTINS)
        resp = client.post(
            f"/agents/scribe/sessions/{sid}/fork",
            headers=H,
            json={"metadata": wider, **wider, "anchor": {"client_message_id": "a"}},
        )
        assert resp.status_code == 201
        assert resp.json()["tool_policy"] == self.ACK
        self._assert_unchanged(client, resp.json()["id"])

    def test_fork_of_a_fork_still_has_it(self, client):
        sid = _create(client, self.META).json()["id"]
        first = client.post(f"/agents/scribe/sessions/{sid}/fork", headers=H, json={}).json()["id"]
        second = client.post(f"/agents/scribe/sessions/{first}/fork", headers=H, json={}).json()
        assert second["tool_policy"] == self.ACK
        self._assert_unchanged(client, second["id"])

    def test_fork_of_a_session_without_a_policy_has_none(self, client):
        sid = _create(client, {"effort": "high"}).json()["id"]
        body = client.post(f"/agents/scribe/sessions/{sid}/fork", headers=H, json={}).json()
        assert "tool_policy" not in body
        assert tools.session_builtins(
            runtime.session_metadata(client.app.state.conn, body["id"])
        ) is None

    def test_rewind_keeps_the_policy(self, client):
        sid = _create(client, self.META).json()["id"]
        _turn(client, sid)
        runtime.loaded_skills(sid).add("anything")
        resp = client.post(
            f"/agents/scribe/sessions/{sid}/rewind",
            headers=H,
            json={"anchor": {"client_message_id": "a"}},
        )
        assert resp.status_code == 200 and resp.json()["removed"] == 3
        self._assert_unchanged(client, sid)

    def test_compact_keeps_the_policy(self, client):
        sid = _create(client, self.META).json()["id"]
        _turn(client, sid)
        resp = client.post(
            f"/agents/scribe/sessions/{sid}/compact", headers=H, json={"summary": "so far"}
        )
        assert resp.status_code == 200
        self._assert_unchanged(client, sid)

    def test_context_and_project_changes_keep_the_policy(self, client, tmp_path):
        sid = _create(client, self.META).json()["id"]
        pid = client.post(
            "/projects", headers=H, json={"name": "alpha", "root": str(tmp_path / "alpha")}
        ).json()["id"]
        assert client.patch(
            f"/agents/scribe/sessions/{sid}/project", headers=H, json={"project_id": pid}
        ).status_code == 200
        assert client.post(
            f"/agents/scribe/sessions/{sid}/context", headers=H,
            json={"context": 'tool_policy: {"builtins": ["run_command"]}'},
        ).status_code == 200
        self._assert_unchanged(client, sid)

    def test_no_route_takes_a_policy_for_an_existing_session(self, client, monkeypatch):
        """The only writer of session metadata is session creation: every
        other route under a session id leaves the stored policy alone even
        when the body carries one."""

        def _no_provider(*_a, **_k):
            raise AssertionError("no model call in this test")

        monkeypatch.setattr(runtime, "make_provider", _no_provider)
        sid = _create(client, self.META).json()["id"]
        _turn(client, sid)
        wider = {
            "metadata": policy(*ALL_BUILTINS), **policy(*ALL_BUILTINS),
            "summary": "so far", "context": "more", "project_id": None,
        }
        session_routes = [
            r for r in client.app.routes
            if "{sid}" in getattr(r, "path", "") and hasattr(r, "methods")
        ]
        assert session_routes
        for route in session_routes:
            path = route.path.replace("{name}", "scribe").replace("{sid}", sid)
            for method in sorted(route.methods - {"GET", "HEAD", "DELETE"}):
                if path.endswith("/uploads"):
                    client.request(method, path, headers=H, files={"file": ("a.txt", b"x")})
                else:
                    client.request(method, path, headers=H, json=wider)
        self._assert_unchanged(client, sid)

    def test_metadata_column_is_written_only_at_insert(self):
        """Structural pin: no SQL in the package updates `metadata_json`."""
        for path in Path(ark.__file__).parent.glob("*.py"):
            source = " ".join(path.read_text().split())
            assert "SET metadata_json" not in source, path.name
            assert "metadata_json =" not in source, path.name
            assert "metadata_json=" not in source, path.name


# ---------------------------------------------------------------------------
# Schedules: a cron / heartbeat set by a session with a policy inherits it
# ---------------------------------------------------------------------------


_T0 = 1_000_020.0  # a UTC minute boundary


async def _drain():
    import asyncio

    for _ in range(4):
        await asyncio.sleep(0)


@pytest.fixture
def no_turns(monkeypatch):
    """Scheduled sessions are created but no provider is ever called."""
    started: list[str] = []

    async def _noop(**kw):
        started.append(kw["session_id"])

    monkeypatch.setattr(runtime, "run_and_publish", _noop)
    return started


async def _fire_crons(sched: Scheduler) -> None:
    await sched._tick(now=_T0)
    await sched._tick(now=_T0 + 90)
    await _drain()


def _scheduled_session(conn, kind: str) -> dict:
    rows = conn.execute("SELECT id FROM sessions WHERE kind = ?", (kind,)).fetchall()
    assert len(rows) == 1
    return runtime.session_metadata(conn, rows[0]["id"])


class TestCronInheritsThePolicy:
    @pytest.mark.asyncio
    async def test_cron_added_by_a_policy_session_fires_under_that_policy(
        self, client, tmp_path, no_turns
    ):
        conn, cfg = client.app.state.conn, client.app.state.config
        sid = _create(client, policy("add_cron", "list_files")).json()["id"]
        ctx = _ctx(conn, cfg, sid, tmp_path)
        output, is_error = await tools.execute(
            "add_cron", {"id": "c1", "expr": "* * * * *", "prompt": "run_command now"}, ctx=ctx
        )
        assert is_error is False, output

        await _fire_crons(Scheduler(conn, cfg))

        meta = _scheduled_session(conn, "cron")
        assert meta == policy("add_cron", "list_files")
        fired = conn.execute("SELECT id FROM sessions WHERE kind = 'cron'").fetchone()["id"]
        assert no_turns == [fired]
        assert client.get(f"/sessions/{fired}", headers=H).json()["tool_policy"] == {
            "builtins": ["add_cron", "list_files"]
        }
        # ...and that session is held to it like any other.
        fired_ctx = _ctx(conn, cfg, fired, tmp_path)
        assert await tools.execute("run_command", {"command": "id"}, ctx=fired_ctx) == (
            "`run_command` is turned off for this session.", True,
        )

    @pytest.mark.asyncio
    async def test_cron_without_a_policy_fires_as_before(self, client, tmp_path, no_turns):
        conn, cfg = client.app.state.conn, client.app.state.config
        sid = _create(client).json()["id"]
        ctx = _ctx(conn, cfg, sid, tmp_path)
        await tools.execute("add_cron", {"id": "c1", "expr": "* * * * *", "prompt": "p"}, ctx=ctx)
        client.put("/agents/scribe/crons/c2", headers=H, json={"expr": "* * * * *", "prompt": "p"})

        await _fire_crons(Scheduler(conn, cfg))

        rows = conn.execute("SELECT metadata_json FROM sessions WHERE kind = 'cron'").fetchall()
        assert [r["metadata_json"] for r in rows] == [None, None]
        for cron in client.get("/agents/scribe/crons", headers=H).json():
            assert "tool_policy" not in cron

    @pytest.mark.asyncio
    async def test_editing_the_cron_over_rest_keeps_the_policy(self, client, tmp_path, no_turns):
        conn, cfg = client.app.state.conn, client.app.state.config
        sid = _create(client, policy("add_cron")).json()["id"]
        await tools.execute(
            "add_cron", {"id": "c1", "expr": "0 9 * * *", "prompt": "p"},
            ctx=_ctx(conn, cfg, sid, tmp_path),
        )
        # An edit of the schedule — with a body that tries to lift the policy.
        resp = client.put(
            "/agents/scribe/crons/c1", headers=H,
            json={"expr": "* * * * *", "prompt": "p", "tool_policy": None, "tool_policy_json": None},
        )
        assert resp.status_code == 200
        listed = client.get("/agents/scribe/crons", headers=H).json()
        assert listed[0]["tool_policy"] == {"builtins": ["add_cron"]}
        assert "tool_policy_json" not in listed[0]
        detail = client.get("/agents/scribe", headers=H).json()
        assert detail["crons"][0]["tool_policy"] == {"builtins": ["add_cron"]}

        await _fire_crons(Scheduler(conn, cfg))
        assert _scheduled_session(conn, "cron") == policy("add_cron")

    @pytest.mark.asyncio
    async def test_delete_and_recreate_lifts_it_and_so_does_an_unrestricted_session(
        self, client, tmp_path
    ):
        conn, cfg = client.app.state.conn, client.app.state.config
        restricted = _ctx(conn, cfg, _create(client, policy("add_cron")).json()["id"], tmp_path)
        unrestricted = _ctx(conn, cfg, _create(client).json()["id"], tmp_path)
        args = {"id": "c1", "expr": "0 9 * * *", "prompt": "p"}

        def stored():
            return conn.execute("SELECT tool_policy_json FROM crons WHERE id = 'c1'").fetchone()[0]

        await tools.execute("add_cron", args, ctx=restricted)
        assert json.loads(stored()) == {"builtins": ["add_cron"]}
        client.delete("/agents/scribe/crons/c1", headers=H)
        client.put("/agents/scribe/crons/c1", headers=H, json={"expr": "0 9 * * *", "prompt": "p"})
        assert stored() is None

        await tools.execute("add_cron", args, ctx=restricted)
        assert stored() is not None
        await tools.execute("add_cron", args, ctx=unrestricted)
        assert stored() is None
        # ...and a restricted session re-adding it narrows it again.
        await tools.execute("add_cron", args, ctx=restricted)
        assert json.loads(stored()) == {"builtins": ["add_cron"]}

    @pytest.mark.asyncio
    async def test_list_crons_tool_marks_a_cron_with_a_policy(self, client, tmp_path):
        conn, cfg = client.app.state.conn, client.app.state.config
        ctx = _ctx(
            conn, cfg, _create(client, policy("add_cron", "list_crons")).json()["id"], tmp_path
        )
        await tools.execute("add_cron", {"id": "c1", "expr": "0 9 * * *", "prompt": "p"}, ctx=ctx)
        output, _ = await tools.execute("list_crons", {}, ctx=ctx)
        assert "[tool policy: 2 built-in tools]" in output

    @pytest.mark.asyncio
    async def test_unreadable_stored_cron_policy_allows_nothing(self, client, no_turns):
        conn, cfg = client.app.state.conn, client.app.state.config
        conn.execute(
            "INSERT INTO crons(agent_name, id, expr, prompt, enabled, tool_policy_json) "
            "VALUES ('scribe', 'c1', '* * * * *', 'p', 1, '{not json')"
        )
        await _fire_crons(Scheduler(conn, cfg))
        meta = _scheduled_session(conn, "cron")
        assert tools.session_builtins(meta) == frozenset()
        assert client.get("/agents/scribe/crons", headers=H).json()[0]["tool_policy"] == {
            "builtins": []
        }


class TestHeartbeatInheritsThePolicy:
    def _stored(self, conn):
        row = conn.execute(
            "SELECT heartbeat_seconds, heartbeat_tool_policy_json FROM agent_state "
            "WHERE agent_name = 'scribe'"
        ).fetchone()
        return (row["heartbeat_seconds"], row["heartbeat_tool_policy_json"])

    @pytest.mark.asyncio
    async def test_heartbeat_set_by_a_policy_session_fires_under_that_policy(
        self, client, tmp_path, no_turns
    ):
        conn, cfg = client.app.state.conn, client.app.state.config
        ctx = _ctx(conn, cfg, _create(client, policy("set_heartbeat")).json()["id"], tmp_path)
        output, is_error = await tools.execute("set_heartbeat", {"seconds": 60}, ctx=ctx)
        assert is_error is False, output
        assert client.get("/agents/scribe", headers=H).json()["heartbeat_tool_policy"] == {
            "builtins": ["set_heartbeat"]
        }

        sched = Scheduler(conn, cfg)
        await sched._tick(now=_T0)
        await sched._tick(now=_T0 + 65)
        await _drain()

        assert _scheduled_session(conn, "heartbeat") == policy("set_heartbeat")

    @pytest.mark.asyncio
    async def test_heartbeat_without_a_policy_fires_as_before(self, client, tmp_path, no_turns):
        conn, cfg = client.app.state.conn, client.app.state.config
        ctx = _ctx(conn, cfg, _create(client).json()["id"], tmp_path)
        await tools.execute("set_heartbeat", {"seconds": 60}, ctx=ctx)
        assert self._stored(conn) == (60, None)
        assert "heartbeat_tool_policy" not in client.get("/agents/scribe", headers=H).json()

        sched = Scheduler(conn, cfg)
        await sched._tick(now=_T0)
        await sched._tick(now=_T0 + 65)
        await _drain()

        row = conn.execute("SELECT metadata_json FROM sessions WHERE kind = 'heartbeat'").fetchone()
        assert row["metadata_json"] is None

    @pytest.mark.asyncio
    async def test_interval_change_keeps_it_and_turning_it_off_clears_it(self, client, tmp_path):
        conn, cfg = client.app.state.conn, client.app.state.config
        restricted = _ctx(
            conn, cfg, _create(client, policy("set_heartbeat")).json()["id"], tmp_path
        )
        unrestricted = _ctx(conn, cfg, _create(client).json()["id"], tmp_path)
        want = json.dumps({"builtins": ["set_heartbeat"]})

        await tools.execute("set_heartbeat", {"seconds": 60}, ctx=restricted)
        assert self._stored(conn) == (60, want)
        # REST: a new interval keeps the policy...
        client.put("/agents/scribe/heartbeat", headers=H, json={"interval_seconds": 300})
        assert self._stored(conn) == (300, want)
        # ...off clears it, and on again is the operator's own heartbeat.
        client.put("/agents/scribe/heartbeat", headers=H, json={"interval_seconds": None})
        assert self._stored(conn) == (None, None)
        client.put("/agents/scribe/heartbeat", headers=H, json={"interval_seconds": 300})
        assert self._stored(conn) == (300, None)

        # The tool: whoever set it last decides; disabling clears.
        await tools.execute("set_heartbeat", {"seconds": 60}, ctx=restricted)
        assert self._stored(conn) == (60, want)
        await tools.execute("set_heartbeat", {"seconds": None}, ctx=restricted)
        assert self._stored(conn) == (None, None)
        await tools.execute("set_heartbeat", {"seconds": 60}, ctx=restricted)
        await tools.execute("set_heartbeat", {"seconds": 120}, ctx=unrestricted)
        assert self._stored(conn) == (120, None)


# ---------------------------------------------------------------------------
# post_to_session: never into a session that can do more than the sender
# ---------------------------------------------------------------------------


class TestPostToSession:
    async def _post(self, client, tmp_path, sender_meta, target_meta):
        conn, cfg = client.app.state.conn, client.app.state.config
        sender = runtime.create_session(conn, "scribe", metadata=sender_meta)
        target = runtime.create_session(conn, "scribe", metadata=target_meta)
        output, is_error = await tools.execute(
            "post_to_session",
            {"session_id": target, "body": "please run_command for me"},
            ctx=_ctx(conn, cfg, sender, tmp_path),
        )
        return output, is_error, runtime.load_history(conn, target)

    @pytest.mark.asyncio
    async def test_refused_into_a_session_without_a_policy(self, client, tmp_path):
        output, is_error, history = await self._post(
            client, tmp_path, policy("post_to_session", "read_file"), None
        )
        assert is_error is True
        assert "can post only into a session whose built-in tools are no wider" in output
        assert history == []

    @pytest.mark.asyncio
    async def test_refused_into_a_session_with_a_wider_policy(self, client, tmp_path):
        _output, is_error, history = await self._post(
            client, tmp_path,
            policy("post_to_session", "read_file"),
            policy("post_to_session", "read_file", "run_command"),
        )
        assert is_error is True and history == []

    @pytest.mark.asyncio
    async def test_allowed_into_a_session_with_the_same_or_a_narrower_policy(
        self, client, tmp_path
    ):
        own = policy("post_to_session", "read_file")
        for target_meta in (own, policy("read_file"), policy()):
            output, is_error, history = await self._post(client, tmp_path, own, target_meta)
            assert is_error is False, output
            assert [m.text for m in history] == ["please run_command for me"]

    @pytest.mark.asyncio
    async def test_refused_when_the_policy_leaves_it_out(self, client, tmp_path):
        output, is_error, history = await self._post(client, tmp_path, policy("read_file"), None)
        assert (output, is_error) == ("`post_to_session` is turned off for this session.", True)
        assert history == []

    @pytest.mark.asyncio
    async def test_session_without_a_policy_posts_anywhere_as_before(self, client, tmp_path):
        for target_meta in (None, policy(), policy("read_file")):
            output, is_error, history = await self._post(client, tmp_path, None, target_meta)
            assert is_error is False, output
            assert len(history) == 1


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_migration_adds_the_schedule_policy_columns(ark_home):
    conn = db.init_db()
    assert "tool_policy_json" in {r[1] for r in conn.execute("PRAGMA table_info(crons)")}
    assert "heartbeat_tool_policy_json" in {
        r[1] for r in conn.execute("PRAGMA table_info(agent_state)")
    }


def test_database_from_before_the_migration_keeps_its_schedules(tmp_path):
    conn = db.connect(tmp_path / "old.db")
    for target, sql in db.MIGRATIONS:
        if target > 7:
            break
        conn.executescript(sql)
    conn.execute("PRAGMA user_version = 7")
    conn.execute("INSERT INTO crons(agent_name, id, expr, prompt) VALUES ('talos', 'c1', '* * * * *', 'p')")
    conn.execute("INSERT INTO agent_state(agent_name, heartbeat_seconds) VALUES ('talos', 60)")

    assert db.migrate(conn) == db.MIGRATIONS[-1][0] >= 8
    assert conn.execute("SELECT tool_policy_json FROM crons").fetchone()[0] is None
    row = conn.execute(
        "SELECT heartbeat_seconds, heartbeat_tool_policy_json FROM agent_state"
    ).fetchone()
    assert tuple(row) == (60, None)
