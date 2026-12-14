"""search_web + fetch_url built-in tools — end-to-end with mocked HTTP."""

from unittest.mock import MagicMock

import httpx
import pytest

from ark import tools
from ark.config import AgentConfig, Config, ProviderConfig, ServerConfig
from ark.tools import ToolContext


def make_ctx(tmp_path, *, tools_cfg=None):
    cwd = tmp_path / "ws"
    cwd.mkdir(exist_ok=True)
    agent = AgentConfig(
        name="scribe", provider="anthropic", model="m", workspace=cwd
    )
    cfg = Config(
        server=ServerConfig(host="127.0.0.1", port=7777, auth_secret="x"),
        providers={"anthropic": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools=tools_cfg or {},
        agents={"scribe": agent},
    )
    return ToolContext(
        conn=MagicMock(),
        config=cfg,
        agent=agent,
        session_id="s",
        cwd=cwd,
        loaded_skills=set(),
    )


@pytest.fixture
def mock_http(monkeypatch):
    holder: dict = {"handler": lambda req: httpx.Response(500, text="no handler set")}

    def handler(req: httpx.Request) -> httpx.Response:
        return holder["handler"](req)

    transport = httpx.MockTransport(handler)
    real_init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = transport
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    return holder


# ---------------------------------------------------------------------------
# search_web
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_web_calls_brave_and_renders_results(tmp_path, mock_http):
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["headers"] = dict(req.headers)
        return httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Anthropic",
                            "url": "https://anthropic.com",
                            "description": "Build with <strong>Claude</strong>.",
                        },
                        {
                            "title": "Docs",
                            "url": "https://docs.anthropic.com",
                            "description": "Reference for the Claude API.",
                        },
                    ]
                }
            },
        )

    mock_http["handler"] = handler
    ctx = make_ctx(tmp_path, tools_cfg={"brave_search": {"api_key": "BSA-fake"}})
    out, err = await tools.execute(
        "search_web", {"query": "anthropic", "count": 2}, ctx=ctx
    )
    assert err is False, out
    assert captured["url"].startswith("https://api.search.brave.com/res/v1/web/search")
    assert "q=anthropic" in captured["url"]
    assert "count=2" in captured["url"]
    assert captured["headers"].get("x-subscription-token") == "BSA-fake"
    assert "Anthropic" in out
    assert "Build with Claude" in out  # HTML tags stripped from snippet
    assert "https://docs.anthropic.com" in out


@pytest.mark.asyncio
async def test_search_web_missing_api_key(tmp_path):
    ctx = make_ctx(tmp_path, tools_cfg={})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert "brave_search.api_key" in out


@pytest.mark.asyncio
async def test_search_web_http_error_propagates(tmp_path, mock_http):
    mock_http["handler"] = lambda req: httpx.Response(429, text="rate limited")
    ctx = make_ctx(tmp_path, tools_cfg={"brave_search": {"api_key": "BSA-fake"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert "429" in out


@pytest.mark.asyncio
async def test_search_web_no_results(tmp_path, mock_http):
    mock_http["handler"] = lambda req: httpx.Response(200, json={"web": {"results": []}})
    ctx = make_ctx(tmp_path, tools_cfg={"brave_search": {"api_key": "BSA"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is False
    assert "(no results)" in out


# ---------------------------------------------------------------------------
# fetch_url
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_url_default_uses_httpx(tmp_path, mock_http):
    body = "<html><body>" + ("<p>real content here. " * 30) + "</body></html>"
    mock_http["handler"] = lambda req: httpx.Response(200, text=body)
    ctx = make_ctx(tmp_path)  # no resolver_sequence configured
    out, err = await tools.execute(
        "fetch_url", {"url": "https://example.com"}, ctx=ctx
    )
    assert err is False
    assert "real content here" in out


@pytest.mark.asyncio
async def test_fetch_url_falls_through_to_jina(tmp_path, mock_http):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        calls.append(url)
        if url.startswith("https://r.jina.ai/"):
            return httpx.Response(200, text="# Rendered\n\nbody from jina")
        # SPA-shell response from httpx: big raw HTML, tiny extractable text
        body = "<html><body>" + ("<script>x</script>" * 400) + "</body></html>"
        return httpx.Response(200, text=body)

    mock_http["handler"] = handler
    ctx = make_ctx(
        tmp_path,
        tools_cfg={
            "fetch_url": {
                "resolver_sequence": ["httpx", {"provider": "jina", "api_token": "tok"}]
            }
        },
    )
    out, err = await tools.execute(
        "fetch_url", {"url": "https://spa.example.com"}, ctx=ctx
    )
    assert err is False
    assert "body from jina" in out
    # We hit httpx first, then jina
    assert any("r.jina.ai" in u for u in calls)
    assert any("spa.example.com" in u and "r.jina.ai" not in u for u in calls)


@pytest.mark.asyncio
async def test_fetch_url_bad_config(tmp_path):
    ctx = make_ctx(
        tmp_path,
        tools_cfg={"fetch_url": {"resolver_sequence": ["nonexistent"]}},
    )
    out, err = await tools.execute(
        "fetch_url", {"url": "https://example.com"}, ctx=ctx
    )
    assert err is True
    assert "unknown resolver" in out


@pytest.mark.asyncio
async def test_fetch_url_all_resolvers_fail(tmp_path, mock_http):
    mock_http["handler"] = lambda req: httpx.Response(503, text="upstream")
    ctx = make_ctx(
        tmp_path,
        tools_cfg={"fetch_url": {"resolver_sequence": ["httpx", {"provider": "jina"}]}},
    )
    out, err = await tools.execute(
        "fetch_url", {"url": "https://example.com"}, ctx=ctx
    )
    assert err is True
    assert "all resolvers failed" in out
    assert "httpx" in out and "jina" in out


@pytest.mark.asyncio
async def test_fetch_url_tavily_via_vendor_block(tmp_path, mock_http):
    """tools.tavily.api_key is picked up by a bare `{provider: tavily}` resolver entry."""
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        calls.append(url)
        if "api.tavily.com/extract" in url:
            import json as _json

            body = _json.loads(req.read())
            assert body["api_key"] == "tvly-from-vendor"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"url": body["urls"][0], "raw_content": "# Tavily got it"}
                    ]
                },
            )
        # httpx receives an SPA-shell so it falls through
        body = "<html><body>" + ("<script>x</script>" * 400) + "</body></html>"
        return httpx.Response(200, text=body)

    mock_http["handler"] = handler
    ctx = make_ctx(
        tmp_path,
        tools_cfg={
            "tavily": {"api_key": "tvly-from-vendor"},
            "fetch_url": {"resolver_sequence": ["httpx", {"provider": "tavily"}]},
        },
    )
    out, err = await tools.execute(
        "fetch_url", {"url": "https://spa.example.com"}, ctx=ctx
    )
    assert err is False
    assert "Tavily got it" in out
    assert any("api.tavily.com/extract" in u for u in calls)


# ---------------------------------------------------------------------------
# search_web provider dispatch (brave vs tavily)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_web_defaults_to_brave(tmp_path, mock_http):
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        return httpx.Response(
            200,
            json={"web": {"results": [{"title": "T", "url": "U", "description": "D"}]}},
        )

    mock_http["handler"] = handler
    ctx = make_ctx(tmp_path, tools_cfg={"brave_search": {"api_key": "BSA"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is False
    assert "api.search.brave.com" in captured["url"]


@pytest.mark.asyncio
async def test_search_web_explicit_tavily(tmp_path, mock_http):
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["body"] = req.read().decode()
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Anthropic",
                        "url": "https://anthropic.com",
                        "content": "Build with Claude.",
                    }
                ]
            },
        )

    mock_http["handler"] = handler
    ctx = make_ctx(
        tmp_path,
        tools_cfg={
            "tavily": {"api_key": "tvly-fake"},
            "search_web": {"provider": "tavily"},
        },
    )
    out, err = await tools.execute(
        "search_web", {"query": "anthropic", "count": 3}, ctx=ctx
    )
    assert err is False, out
    assert "api.tavily.com/search" in captured["url"]
    import json as _json

    body = _json.loads(captured["body"])
    assert body["query"] == "anthropic"
    assert body["max_results"] == 3
    assert body["api_key"] == "tvly-fake"
    assert body["search_depth"] == "basic"  # default
    assert "Anthropic" in out
    assert "Build with Claude." in out


@pytest.mark.asyncio
async def test_search_web_tavily_advanced_depth_from_vendor(tmp_path, mock_http):
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = req.read().decode()
        return httpx.Response(200, json={"results": []})

    mock_http["handler"] = handler
    ctx = make_ctx(
        tmp_path,
        tools_cfg={
            "tavily": {"api_key": "tvly", "search_depth": "advanced"},
            "search_web": {"provider": "tavily"},
        },
    )
    await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    import json as _json

    body = _json.loads(captured["body"])
    assert body["search_depth"] == "advanced"


@pytest.mark.asyncio
async def test_search_web_tavily_missing_key(tmp_path):
    ctx = make_ctx(tmp_path, tools_cfg={"search_web": {"provider": "tavily"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert "tavily.api_key" in out


@pytest.mark.asyncio
async def test_search_web_unknown_provider(tmp_path):
    ctx = make_ctx(tmp_path, tools_cfg={"search_web": {"provider": "duckduckgo"}})
    out, err = await tools.execute("search_web", {"query": "x"}, ctx=ctx)
    assert err is True
    assert "unknown search_web provider" in out


# ---------------------------------------------------------------------------
# search_web readiness (GET /tools/readiness — mine-capstone#1422)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tools_cfg, expected",
    [
        (None, {"configured": False, "provider": "brave"}),
        ({}, {"configured": False, "provider": "brave"}),
        # The deploy template renders an unset secret as "" — still "not configured".
        (
            {"search_web": {"provider": "brave"}, "brave_search": {"api_key": ""}, "tavily": {"api_key": ""}},
            {"configured": False, "provider": "brave"},
        ),
        ({"brave_search": {"api_key": "BSA-x"}}, {"configured": True, "provider": "brave"}),
        # A key for the provider that is NOT selected does not count.
        (
            {"search_web": {"provider": "brave"}, "tavily": {"api_key": "tvly-x"}},
            {"configured": False, "provider": "brave"},
        ),
        (
            {"search_web": {"provider": "Tavily"}, "tavily": {"api_key": "tvly-x"}},
            {"configured": True, "provider": "tavily"},
        ),
        ({"search_web": {"provider": "bing"}}, {"configured": False, "provider": "bing"}),
    ],
)
def test_search_web_readiness(tools_cfg, expected):
    assert tools.search_web_readiness(tools_cfg) == expected


def _readiness_client(tmp_path, tools_cfg):
    from fastapi.testclient import TestClient

    from ark.server import create_app

    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(
        server=ServerConfig(host="127.0.0.1", port=0, auth_secret="s3cret"),
        providers={"anthropic": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools=tools_cfg,
        agents={
            "scribe": AgentConfig(
                name="scribe", provider="anthropic", model="m", workspace=ws
            )
        },
    )
    return TestClient(create_app(cfg))


def test_tools_readiness_endpoint_reports_search_without_the_key(ark_home, tmp_path):
    client = _readiness_client(
        tmp_path,
        {"search_web": {"provider": "tavily"}, "tavily": {"api_key": "tvly-secret"}},
    )
    r = client.get("/tools/readiness", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200
    # Additive keys (e.g. `skills`, `view_media`) may sit beside it; search_web is exact.
    assert r.json()["search_web"] == {"configured": True, "provider": "tavily"}
    assert "tvly-secret" not in r.text


def test_tools_readiness_endpoint_requires_auth_and_reports_unconfigured(ark_home, tmp_path):
    client = _readiness_client(tmp_path, {})
    assert client.get("/tools/readiness").status_code == 401
    r = client.get("/tools/readiness", headers={"Authorization": "Bearer s3cret"})
    assert r.json()["search_web"] == {"configured": False, "provider": "brave"}
    # /health stays the unauthenticated liveness contract, untouched.
    assert client.get("/health").json()["ok"] is True
