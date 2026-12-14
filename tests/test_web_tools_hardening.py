"""fetch_url challenge detection + 4xx-as-errors, and the search_web call
policy (spacing, 429 retries, cache, quota error) — the 2026-12 Talos review:
Cloudflare "Just a moment..." pages came back as page content, and Brave's
free-plan 429s failed searches mid-task."""

import json
from unittest.mock import MagicMock

import httpx
import pytest

from ark import resolvers, tools
from ark.config import AgentConfig, Config, ProviderConfig, ServerConfig
from ark.resolvers import (
    FetchResult,
    HttpxResolver,
    ResolverConfigError,
    build_chain,
    detect_challenge,
    fetch_with_chain,
)
from ark.tools import ToolContext

CF_CHALLENGE = (
    "<!DOCTYPE html><html lang=\"en-US\"><head><title>Just a moment...</title>"
    "<meta http-equiv=\"refresh\" content=\"390\"></head><body>"
    "<div class=\"main-wrapper\"><noscript>Enable JavaScript and cookies to continue</noscript>"
    "<script>(function(){window._cf_chl_opt={cvId: '3'};var a = document.createElement('script');"
    "a.src = '/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=8';}());</script>"
    "</div></body></html>"
)
ARTICLE = "<html><body>" + (
    "<p>Cloudflare said a captcha is shown when the browser check fails. " * 40
) + "</body></html>"


def make_ctx(tmp_path, *, tools_cfg=None):
    cwd = tmp_path / "ws"
    cwd.mkdir(exist_ok=True)
    agent = AgentConfig(name="scribe", provider="anthropic", model="m", workspace=cwd)
    cfg = Config(
        server=ServerConfig(host="127.0.0.1", port=7777, auth_secret="x"),
        providers={"anthropic": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools=tools_cfg or {},
        agents={"scribe": agent},
    )
    return ToolContext(
        conn=MagicMock(), config=cfg, agent=agent, session_id="s", cwd=cwd,
        loaded_skills=set(),
    )


@pytest.fixture
def mock_http(monkeypatch):
    holder: dict = {"handler": lambda req: httpx.Response(500, text="no handler set"), "calls": []}

    def handler(req: httpx.Request) -> httpx.Response:
        holder["calls"].append(str(req.url))
        return holder["handler"](req)

    transport = httpx.MockTransport(handler)
    real_init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = transport
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    return holder


# ---------------------------------------------------------------------------
# Challenge detection
# ---------------------------------------------------------------------------


def test_detects_cloudflare_challenge_page():
    assert detect_challenge(CF_CHALLENGE) == "cloudflare"


def test_detects_cf_mitigated_header_on_any_body():
    assert detect_challenge("<html></html>", httpx.Headers({"cf-mitigated": "challenge"})) == "cloudflare"


def test_article_about_cloudflare_is_not_a_challenge():
    assert detect_challenge(ARTICLE) is None


def test_large_page_quoting_a_marker_is_content():
    big = "<html><body>" + ("x" * 70_000) + "<title>Just a moment...</title></body></html>"
    assert detect_challenge(big) is None


@pytest.mark.parametrize("status", [200, 403, 503])
@pytest.mark.asyncio
async def test_httpx_challenge_on_any_status_fails_with_a_message(mock_http, status):
    mock_http["handler"] = lambda req: httpx.Response(status, text=CF_CHALLENGE)
    r = await HttpxResolver(detect_challenges=True).fetch("https://x.example/a", timeout=5)
    assert r.ok is False
    assert r.terminal is False  # a renderer later in the chain may get past it
    assert "blocked by a bot challenge (cloudflare)" in r.content
    assert "Do not retry this URL" in r.content
    assert "_cf_chl_opt" not in r.content  # never the challenge HTML


@pytest.mark.asyncio
async def test_detection_is_off_by_default(mock_http):
    # Upstream default unchanged: a 200 challenge page is (sadly) content.
    mock_http["handler"] = lambda req: httpx.Response(200, text=CF_CHALLENGE)
    r = await HttpxResolver().fetch("https://x.example/a", timeout=5)
    assert r.ok is True


# ---------------------------------------------------------------------------
# client_errors = "error"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, terminal, phrase",
    [
        (404, True, "nothing exists at this URL"),
        (410, True, "the page was removed"),
        (401, True, "needs a login"),
        (403, True, "the site refuses this fetcher"),
        (429, False, "rate-limiting this fetcher"),
    ],
)
@pytest.mark.asyncio
async def test_client_errors_become_failures(mock_http, status, terminal, phrase):
    mock_http["handler"] = lambda req: httpx.Response(
        status, text="<html>nope</html>", headers={"retry-after": "30"} if status == 429 else {}
    )
    r = await HttpxResolver(client_errors="error").fetch("https://x.example/a", timeout=5)
    assert r.ok is False
    assert r.terminal is terminal
    assert f"HTTP {status} from https://x.example/a" in r.content
    assert phrase in r.content
    if status == 429:
        assert "wait 30s" in r.content


@pytest.mark.asyncio
async def test_bot_block_403_falls_through_with_a_message(mock_http):
    mock_http["handler"] = lambda req: httpx.Response(403, text="Please verify you are human")
    r = await HttpxResolver(client_errors="error").fetch("https://x.example/a", timeout=5)
    assert r.ok is False and r.terminal is False
    assert "bot challenge" in r.content


def test_client_errors_value_is_validated():
    with pytest.raises(ResolverConfigError):
        build_chain(None, defaults={"client_errors": "loud"})


@pytest.mark.asyncio
async def test_terminal_result_stops_the_chain():
    class Stub:
        def __init__(self, name, result):
            self.name, self.result, self.calls = name, result, 0

        async def fetch(self, url, *, timeout):
            self.calls += 1
            return self.result

    first = Stub("httpx", FetchResult(ok=False, content="HTTP 404 from u", status=404, reason="HTTP 404", terminal=True))
    second = Stub("jina", FetchResult(ok=True, content="should not run"))
    out = await fetch_with_chain("u", [first, second])
    assert out.ok is False and out.terminal is True
    assert out.content == "HTTP 404 from u"
    assert second.calls == 0


def test_fetch_url_level_defaults_reach_every_entry_and_entries_win():
    chain = build_chain(
        ["httpx", {"provider": "httpx", "client_errors": "content"}],
        defaults={"detect_challenges": True, "client_errors": "error", "resolver_sequence": "ignored"},
    )
    assert chain[0].detect_challenges is True and chain[0].client_errors == "error"
    assert chain[1].client_errors == "content"
    default_chain = build_chain(None, defaults={"detect_challenges": True})
    assert default_chain[0].detect_challenges is True


@pytest.mark.asyncio
async def test_fetch_url_tool_with_talos_config(tmp_path, mock_http):
    """The deploy template's block, no resolver_sequence (production)."""
    ctx = make_ctx(tmp_path, tools_cfg={"fetch_url": {"detect_challenges": True, "client_errors": "error"}})
    mock_http["handler"] = lambda req: httpx.Response(200, text=CF_CHALLENGE)
    out, err = await tools.execute("fetch_url", {"url": "https://walled.example/p"}, ctx=ctx)
    assert err is True
    assert out.startswith("blocked by a bot challenge (cloudflare) at https://walled.example/p")

    mock_http["handler"] = lambda req: httpx.Response(404, text="gone")
    out, err = await tools.execute("fetch_url", {"url": "https://x.example/missing"}, ctx=ctx)
    assert err is True
    assert out.startswith("HTTP 404 from https://x.example/missing")
    assert "[all resolvers failed" not in out  # terminal: the answer, not a post-mortem

    body = "<html><body>" + ("<p>real content here. " * 30) + "</body></html>"
    mock_http["handler"] = lambda req: httpx.Response(200, text=body)
    out, err = await tools.execute("fetch_url", {"url": "https://ok.example"}, ctx=ctx)
    assert err is False and "real content here" in out


# ---------------------------------------------------------------------------
# search_web call policy
# ---------------------------------------------------------------------------


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(round(seconds, 3))
        self.now += seconds


@pytest.fixture
def fake_time(monkeypatch):
    t = FakeTime()
    monkeypatch.setattr(tools, "_search_clock", t.clock)
    monkeypatch.setattr(tools, "_search_sleep", t.sleep)
    tools._reset_search_state()
    yield t
    tools._reset_search_state()


BRAVE_OK = {"web": {"results": [{"title": "T", "url": "https://u", "description": "D"}]}}
TALOS_SEARCH = {
    "brave_search": {"api_key": "BSA"},
    "search_web": {
        "provider": "brave", "min_interval_seconds": 1.1, "max_retries": 2,
        "max_retry_wait_seconds": 10, "cache_ttl_seconds": 600,
    },
}


def brave_rate_limited(retry_after="1"):
    return httpx.Response(
        429,
        headers={"x-ratelimit-remaining": "0, 1500", "x-ratelimit-reset": "1, 1419704",
                 **({"retry-after": retry_after} if retry_after else {})},
        json={"type": "ErrorResponse", "error": {"code": "RATE_LIMITED", "status": 429,
              "meta": {"plan": "Free", "rate_limit": 1, "rate_current": 1,
                       "quota_limit": 2000, "quota_current": 500}}},
    )


def brave_quota_used_up():
    return httpx.Response(
        429,
        headers={"x-ratelimit-remaining": "1, 0", "x-ratelimit-reset": "1, 1419704"},
        json={"type": "ErrorResponse", "error": {"code": "RATE_LIMITED", "status": 429,
              "meta": {"plan": "Free", "rate_limit": 1, "rate_current": 0,
                       "quota_limit": 2000, "quota_current": 2000}}},
    )


@pytest.mark.asyncio
async def test_searches_are_spaced_process_wide(tmp_path, mock_http, fake_time):
    mock_http["handler"] = lambda req: httpx.Response(200, json=BRAVE_OK)
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    for q in ("a", "b", "c"):
        out, err = await tools.execute("search_web", {"query": q}, ctx=ctx)
        assert err is False, out
    # First call goes at once; each later one waits for its 1.1 s slot.
    assert fake_time.sleeps == [1.1, 1.1]


@pytest.mark.asyncio
async def test_rate_limit_429_is_retried_honouring_retry_after(tmp_path, mock_http, fake_time):
    answers = [brave_rate_limited("2"), httpx.Response(200, json=BRAVE_OK)]
    mock_http["handler"] = lambda req: answers.pop(0)
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is False, out
    assert len(mock_http["calls"]) == 2
    assert 2.0 in fake_time.sleeps


@pytest.mark.asyncio
async def test_rate_limit_retries_run_out(tmp_path, mock_http, fake_time):
    mock_http["handler"] = lambda req: brave_rate_limited("1")
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert len(mock_http["calls"]) == 3  # 1 + max_retries
    assert "brave_search HTTP 429" in out
    assert "after 2 retries" in out
    assert "one at a time" in out


@pytest.mark.asyncio
async def test_retry_after_longer_than_the_cap_is_not_waited(tmp_path, mock_http, fake_time):
    mock_http["handler"] = lambda req: brave_rate_limited("45")
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert len(mock_http["calls"]) == 1
    assert 45.0 not in fake_time.sleeps


@pytest.mark.asyncio
async def test_used_up_quota_is_named_and_never_retried(tmp_path, mock_http, fake_time):
    mock_http["handler"] = lambda req: brave_quota_used_up()
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert len(mock_http["calls"]) == 1
    assert out.startswith("search_web unavailable: the Brave Search quota for this plan is used up")
    assert "Free plan" in out and "2000 of 2000 requests used" in out
    assert "resets in about 16 days" in out
    assert "Do not call search_web again" in out


@pytest.mark.asyncio
async def test_quota_message_without_any_policy(tmp_path, mock_http):
    # The classification does not depend on the opt-in policy.
    mock_http["handler"] = lambda req: brave_quota_used_up()
    ctx = make_ctx(tmp_path, tools_cfg={"brave_search": {"api_key": "BSA"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True and "quota for this plan is used up" in out


@pytest.mark.asyncio
async def test_tavily_plan_limit_is_a_quota(tmp_path, mock_http):
    mock_http["handler"] = lambda req: httpx.Response(432, json={"detail": {"error": "plan limit"}})
    ctx = make_ctx(tmp_path, tools_cfg={"search_web": {"provider": "tavily"}, "tavily": {"api_key": "t"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True and out.startswith("search_web unavailable: the Tavily quota")


@pytest.mark.asyncio
async def test_identical_searches_come_from_the_cache(tmp_path, mock_http, fake_time):
    mock_http["handler"] = lambda req: httpx.Response(200, json=BRAVE_OK)
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    first, _ = await tools.execute("search_web", {"query": "Permian  rigs"}, ctx=ctx)
    again, _ = await tools.execute("search_web", {"query": "permian rigs"}, ctx=ctx)
    assert again == first
    assert len(mock_http["calls"]) == 1
    # A different count is a different search.
    await tools.execute("search_web", {"query": "permian rigs", "count": 5}, ctx=ctx)
    assert len(mock_http["calls"]) == 2
    # After the TTL the search runs again.
    fake_time.now += 601
    await tools.execute("search_web", {"query": "permian rigs"}, ctx=ctx)
    assert len(mock_http["calls"]) == 3


@pytest.mark.asyncio
async def test_errors_are_not_cached(tmp_path, mock_http, fake_time):
    answers = [brave_quota_used_up(), httpx.Response(200, json=BRAVE_OK)]
    mock_http["handler"] = lambda req: answers.pop(0)
    ctx = make_ctx(tmp_path, tools_cfg=TALOS_SEARCH)
    _, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is False and "https://u" in out


@pytest.mark.asyncio
async def test_policy_is_off_by_default(tmp_path, mock_http, fake_time):
    mock_http["handler"] = lambda req: httpx.Response(200, json=BRAVE_OK)
    ctx = make_ctx(tmp_path, tools_cfg={"brave_search": {"api_key": "BSA"}})
    await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert len(mock_http["calls"]) == 2  # no cache
    assert fake_time.sleeps == []  # no spacing

    mock_http["handler"] = lambda req: brave_rate_limited("1")
    out, err = await tools.execute("search_web", {"query": "y"}, ctx=ctx)
    assert err is True and len(mock_http["calls"]) == 3  # no retry


@pytest.mark.asyncio
async def test_bad_policy_value_is_a_config_error(tmp_path, mock_http, fake_time):
    ctx = make_ctx(tmp_path, tools_cfg={
        "brave_search": {"api_key": "BSA"}, "search_web": {"max_retries": "many"},
    })
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True and "search_web misconfigured" in out


def test_quota_detection_reads_brave_headers_alone():
    r = httpx.Response(429, headers={"x-ratelimit-remaining": "1, 0", "x-ratelimit-reset": "1, 7200"}, text="")
    assert tools._search_quota("brave", r) == {"reset_seconds": 7200.0}
    assert "resets in about 2 h" in tools._search_quota_message("Brave Search", {"reset_seconds": 7200.0})
    r = httpx.Response(429, headers={"x-ratelimit-remaining": "0, 1999"}, text=json.dumps({}))
    assert tools._search_quota("brave", r) is None
