"""Turn progress frames (mine-capstone#1426).

A running turn reports what it is doing — model call started / still
running (with what the model is producing) / tool running — on a side
channel (`run_user_turn(progress=...)`), which `run_and_publish` sends to
the broker as ephemeral `progress` frames. Reasoning and half-written
tool-call arguments are counted, never surfaced as text, and never count as
emitted output (a retry stays possible).
"""

import asyncio
from types import SimpleNamespace as ns

import pytest

from ark import broker, db, runtime
from ark.config import AgentConfig, Config, ProviderConfig, ServerConfig
from ark.provider import _translate_openai_stream
from ark.types import (
    AssistantTurnEnd,
    ProgressEvent,
    RunEnd,
    RunErrorEvent,
    StreamActivity,
    TextDelta,
    ThinkingDelta,
    ToolCallEvent,
    ToolResultEvent,
)


def make_config(tmp_path, **agent_extra):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return Config(
        server=ServerConfig(host="127.0.0.1", port=7777, auth_secret="x"),
        providers={"a": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools={},
        agents={
            "scribe": AgentConfig(
                name="scribe", provider="a", model="claude-sonnet-4-6",
                workspace=ws, **agent_extra,
            )
        },
    )


@pytest.fixture(autouse=True)
def _clean_registries():
    runtime._active_turns.clear()
    runtime._turn_inboxes.clear()
    runtime._turn_steps.clear()
    yield
    runtime._active_turns.clear()
    runtime._turn_inboxes.clear()
    runtime._turn_steps.clear()


@pytest.fixture
def fast_ticks(monkeypatch):
    monkeypatch.setattr(runtime, "PROGRESS_TICK_S", 0.05)
    monkeypatch.setattr(runtime, "PROGRESS_MIN_INTERVAL_S", 0.0)


async def _turn(cfg, conn, sid, provider, progress=None):
    events = []
    async for evt in runtime.run_user_turn(
        conn=conn,
        config=cfg,
        agent=cfg.agents["scribe"],
        session_id=sid,
        user_text="hi",
        provider_factory=lambda *_a, **_k: provider,
        progress=progress,
    ):
        events.append(evt)
    return events


class _OneToolThenText:
    """Step 1 calls `slow`, step 2 answers."""

    def __init__(self):
        self.calls = 0

    async def stream_turn(self, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            yield ToolCallEvent(id="c1", name="slow", input={})
            yield AssistantTurnEnd(text="", stop_reason="tool_use")
        else:
            yield TextDelta(text="done")
            yield AssistantTurnEnd(text="done", stop_reason="end_turn")


def _fake_execute(delay=0.0, error=False):
    async def execute(name, args, *, ctx):
        await asyncio.sleep(delay)
        return (f"{name} ok", error)

    return execute


# --- the OpenAI-compatible translator ---------------------------------------


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __aiter__(self):
        async def gen():
            for c in self._chunks:
                yield c

        return gen()


def _chunk(**delta):
    base = {"content": None, "tool_calls": None}
    base.update(delta)
    return ns(choices=[ns(delta=ns(**base), finish_reason=None)], usage=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
async def test_reasoning_is_activity_never_text(field):
    chunks = [
        _chunk(**{field: "let me think"}),
        _chunk(**{field: " more"}),
        _chunk(content="Answer"),
        ns(choices=[ns(delta=ns(content=None, tool_calls=None), finish_reason="stop")], usage=None),
    ]
    out = [e async for e in _translate_openai_stream(_FakeStream(chunks))]
    assert [e for e in out if isinstance(e, StreamActivity)] == [
        StreamActivity(kind="reasoning", chars=12),
        StreamActivity(kind="reasoning", chars=5),
    ]
    assert [e.text for e in out if isinstance(e, TextDelta)] == ["Answer"]
    assert not any(isinstance(e, ThinkingDelta) for e in out)
    end = [e for e in out if isinstance(e, AssistantTurnEnd)][0]
    assert end.text == "Answer"


# --- the side channel --------------------------------------------------------


@pytest.mark.asyncio
async def test_progress_is_a_side_channel(ark_home, tmp_path, monkeypatch):
    """The yielded events are identical with and without a callback."""
    monkeypatch.setattr(runtime.tools, "execute", _fake_execute())
    cfg = make_config(tmp_path)
    conn = db.init_db()

    sid_a = runtime.create_session(conn, "scribe", "conversational")
    plain = await _turn(cfg, conn, sid_a, _OneToolThenText())
    sid_b = runtime.create_session(conn, "scribe", "conversational")
    frames = []
    with_cb = await _turn(cfg, conn, sid_b, _OneToolThenText(), progress=frames.append)

    def shape(events):
        return [type(e).__name__ for e in events]

    assert shape(plain) == shape(with_cb)
    assert not any(isinstance(e, (ProgressEvent, StreamActivity)) for e in with_cb)
    assert frames and all(isinstance(f, ProgressEvent) for f in frames)


@pytest.mark.asyncio
async def test_model_and_tool_phases(ark_home, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.tools, "execute", _fake_execute(error=True))
    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    frames: list[ProgressEvent] = []
    await _turn(cfg, conn, sid, _OneToolThenText(), progress=frames.append)

    phases = [(f.phase, f.iteration) for f in frames if f.phase != "model_tick"]
    assert phases == [
        ("model_start", 1),
        ("tool_start", 1),
        ("tool_end", 1),
        ("model_start", 2),
    ]
    assert all(f.max_iterations == 16 for f in frames)
    start = next(f for f in frames if f.phase == "tool_start")
    assert (start.tool, start.call_id, start.tool_index, start.tool_count) == ("slow", "c1", 1, 1)
    end = next(f for f in frames if f.phase == "tool_end")
    assert end.tool == "slow" and end.error is True and end.duration_ms >= 0
    # turn clock is monotonic across frames
    elapsed = [f.turn_elapsed_ms for f in frames]
    assert elapsed == sorted(elapsed)


@pytest.mark.asyncio
async def test_slow_tool_ticks(ark_home, tmp_path, monkeypatch, fast_ticks):
    """A tool that runs past the tick → tool_tick frames with growing elapsed."""
    monkeypatch.setattr(runtime.tools, "execute", _fake_execute(delay=0.3))
    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    frames: list[ProgressEvent] = []
    await _turn(cfg, conn, sid, _OneToolThenText(), progress=frames.append)

    ticks = [f for f in frames if f.phase == "tool_tick"]
    assert len(ticks) >= 2
    assert all(t.tool == "slow" and t.iteration == 1 for t in ticks)
    assert [t.elapsed_ms for t in ticks] == sorted(t.elapsed_ms for t in ticks)
    assert ticks[-1].elapsed_ms > ticks[0].elapsed_ms


@pytest.mark.asyncio
async def test_quiet_model_ticks_waiting(ark_home, tmp_path, fast_ticks):
    """A provider silent before its first token still produces model_ticks."""

    class _Slow:
        async def stream_turn(self, **_kwargs):
            await asyncio.sleep(0.3)
            yield TextDelta(text="hi")
            yield AssistantTurnEnd(text="hi", stop_reason="end_turn")

    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    frames: list[ProgressEvent] = []
    events = await _turn(cfg, conn, sid, _Slow(), progress=frames.append)

    waiting = [f for f in frames if f.phase == "model_tick" and f.activity == "waiting"]
    assert len(waiting) >= 2
    assert all(f.text_chars == 0 and f.reasoning_chars == 0 for f in waiting)
    assert [type(e) for e in events][-1] is RunEnd


@pytest.mark.asyncio
async def test_model_activity_counters(ark_home, tmp_path, fast_ticks):
    """Reasoning, then a tool call being written: the ticks say so."""

    class _ThinkThenCall:
        def __init__(self):
            self.calls = 0

        async def stream_turn(self, **_kwargs):
            self.calls += 1
            if self.calls > 1:
                yield AssistantTurnEnd(text="", stop_reason="end_turn")
                return
            yield StreamActivity(kind="reasoning", chars=40)
            await asyncio.sleep(0.12)
            yield StreamActivity(kind="tool_args", chars=0, tool="documents.create")
            yield StreamActivity(kind="tool_args", chars=500, tool="documents.create")
            await asyncio.sleep(0.12)
            yield ToolCallEvent(id="c1", name="documents.create", input={})
            yield AssistantTurnEnd(text="", stop_reason="tool_use")

    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    frames: list[ProgressEvent] = []
    await _turn(cfg, conn, sid, _ThinkThenCall(), progress=frames.append)

    ticks = [f for f in frames if f.phase == "model_tick" and f.iteration == 1]
    thinking = [f for f in ticks if f.activity == "thinking"]
    calling = [f for f in ticks if f.activity == "tool_call"]
    assert thinking and thinking[0].reasoning_chars == 40 and thinking[0].tool is None
    assert calling
    assert calling[-1].tool == "documents.create"
    assert calling[-1].tool_args_chars == 500
    assert calling[-1].reasoning_chars == 40


@pytest.mark.asyncio
async def test_reasoning_alone_does_not_block_the_retry(ark_home, tmp_path, monkeypatch):
    """A provider that fails after streaming only reasoning is still retried
    (reasoning is not client-visible output), and the retry is reported."""
    monkeypatch.setattr(runtime, "RATE_LIMIT_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    calls = {"n": 0}

    class _ThinkThenThrottle:
        async def stream_turn(self, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                yield StreamActivity(kind="reasoning", chars=10)
                raise RuntimeError("429 too many requests")
            yield TextDelta(text="ok")
            yield AssistantTurnEnd(text="ok", stop_reason="end_turn")

    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    frames: list[ProgressEvent] = []
    events = await _turn(cfg, conn, sid, _ThinkThenThrottle(), progress=frames.append)

    assert calls["n"] == 2
    assert not any(isinstance(e, RunErrorEvent) for e in events)
    starts = [f for f in frames if f.phase == "model_start"]
    assert [s.attempt for s in starts] == [None, 1]


@pytest.mark.asyncio
async def test_failing_callback_never_breaks_the_turn(ark_home, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.tools, "execute", _fake_execute())

    def boom(_evt):
        raise RuntimeError("subscriber gone")

    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    events = await _turn(cfg, conn, sid, _OneToolThenText(), progress=boom)
    assert isinstance(events[-1], RunEnd)
    assert any(isinstance(e, ToolResultEvent) for e in events)


@pytest.mark.asyncio
async def test_stop_during_a_slow_tool(ark_home, tmp_path, monkeypatch, fast_ticks):
    """Cancelling the turn while a ticking tool runs cancels the tool too."""
    state = {"cancelled": False}

    async def hang(name, args, *, ctx):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return ("never", False)

    monkeypatch.setattr(runtime.tools, "execute", hang)
    # run_and_publish builds its own provider: route it to the stub.
    monkeypatch.setattr(runtime, "make_provider", lambda *_a, **_k: _OneToolThenText())
    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    q = broker.subscribe(sid)
    try:
        task = asyncio.ensure_future(
            runtime.run_and_publish(
                conn=conn, config=cfg, agent=cfg.agents["scribe"], session_id=sid,
                user_text="hi",
            )
        )
        frames = []
        while True:
            frame = await asyncio.wait_for(q.get(), timeout=5)
            frames.append(frame)
            if frame.get("type") == "progress" and frame.get("phase") == "tool_tick":
                break
        assert runtime.stop_turn(sid)
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert state["cancelled"]
        while not q.empty():
            frames.append(q.get_nowait())
        assert frames[-1]["type"] == "done" and frames[-1]["stopped"] is True
    finally:
        broker.unsubscribe(sid, q)


# --- the wire ----------------------------------------------------------------


def test_wire_shape_omits_unset_fields():
    wire = runtime.event_to_wire(
        ProgressEvent(
            phase="tool_tick", iteration=3, max_iterations=32, elapsed_ms=27000,
            turn_elapsed_ms=95000, tool="wells.offsets", call_id="c9",
            tool_index=1, tool_count=2,
        )
    )
    assert wire == {
        "type": "progress",
        "phase": "tool_tick",
        "iteration": 3,
        "max_iterations": 32,
        "elapsed_ms": 27000,
        "turn_elapsed_ms": 95000,
        "tool": "wells.offsets",
        "call_id": "c9",
        "tool_index": 1,
        "tool_count": 2,
    }
    assert "event_id" not in wire


@pytest.mark.asyncio
async def test_run_and_publish_sends_progress_frames(ark_home, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.tools, "execute", _fake_execute())
    monkeypatch.setattr(runtime, "make_provider", lambda *_a, **_k: _OneToolThenText())
    cfg = make_config(tmp_path)
    conn = db.init_db()
    sid = runtime.create_session(conn, "scribe", "conversational")
    q = broker.subscribe(sid)
    try:
        await runtime.run_and_publish(
            conn=conn, config=cfg, agent=cfg.agents["scribe"], session_id=sid,
            user_text="hi",
        )
        frames = []
        while not q.empty():
            frames.append(q.get_nowait())
    finally:
        broker.unsubscribe(sid, q)

    progress = [f for f in frames if f["type"] == "progress"]
    assert [f["phase"] for f in progress if f["phase"] != "model_tick"] == [
        "model_start", "tool_start", "tool_end", "model_start",
    ]
    assert all(f["session_id"] == sid and f["agent_name"] == "scribe" for f in progress)
    # progress never follows the terminal frame
    assert frames[-1]["type"] == "done"
