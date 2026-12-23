"""run_command toolchain report (tools.run_command.toolchain → GET
/tools/readiness `toolchain`) and the smoke check that reads it — the
2026-12 Talos review found a host with no pip, unzip or TeX."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ark import server, toolchain
from ark.config import AgentConfig, Config, ProviderConfig, ServerConfig
from ark.server import create_app

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fresh_cache():
    toolchain.reset_cache()
    yield
    toolchain.reset_cache()


def cfg(commands=(), modules=()):
    return {"run_command": {"toolchain": {"commands": list(commands), "python_modules": list(modules)}}}


def test_not_configured_means_no_report():
    assert toolchain.readiness({}) is None
    assert toolchain.readiness({"run_command": {}}) is None
    assert toolchain.readiness(cfg()) is None


def test_commands_and_modules_are_checked():
    report = toolchain.readiness(cfg(["sh", "definitely-not-a-command-xyz"], ["json", "no_such_module_xyz"]))
    assert report["ok"] is False
    assert report["commands"] == {"sh": True, "definitely-not-a-command-xyz": False}
    assert report["python"]["modules"] == {"json": True, "no_such_module_xyz": False}
    assert report["python"]["path"]


def test_all_present_is_ok():
    report = toolchain.readiness(cfg(["sh"], ["json"]))
    assert report["ok"] is True


def test_report_is_cached(monkeypatch):
    calls = []
    real = toolchain._probe
    monkeypatch.setattr(toolchain, "_probe", lambda spec: calls.append(1) or real(spec))
    toolchain.readiness(cfg(["sh"]), now=100.0)
    toolchain.readiness(cfg(["sh"]), now=100.0 + toolchain.CACHE_SECONDS - 1)
    assert len(calls) == 1
    toolchain.readiness(cfg(["sh"]), now=100.0 + toolchain.CACHE_SECONDS + 1)
    assert len(calls) == 2


def test_missing_python3_marks_modules_missing(monkeypatch):
    monkeypatch.setattr(toolchain.shutil, "which", lambda name: None)
    report = toolchain.readiness(cfg(modules=["json"]))
    assert report["ok"] is False
    assert report["python"] == {"path": None, "modules": {"json": False}, "error": "python3 not on PATH"}


def _client(tmp_path, tools_cfg):
    ws = tmp_path / "ws"
    ws.mkdir()
    config = Config(
        server=ServerConfig(host="127.0.0.1", port=0, auth_secret="s3cret"),
        providers={"anthropic": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools=tools_cfg,
        agents={"scribe": AgentConfig(name="scribe", provider="anthropic", model="m", workspace=ws)},
    )
    return TestClient(create_app(config))


def test_readiness_endpoint(ark_home, tmp_path):
    client = _client(tmp_path, {**cfg(["sh"], ["json"]), "view_media": {"pdf": True}})
    body = client.get("/tools/readiness", headers={"Authorization": "Bearer s3cret"}).json()
    assert body["toolchain"]["ok"] is True
    assert body["view_media"] == {"pdf": True, "pdf_enabled": True}
    features = client.get("/health").json()["features"]
    assert "view_media_pdf" in features and "agent_toolchain" in features
    # Append-only: the pair stays together, in order, wherever later entries land.
    at = server.HEALTH_FEATURES.index("view_media_pdf")
    assert server.HEALTH_FEATURES[at:at + 2] == ("view_media_pdf", "agent_toolchain")


def test_readiness_endpoint_without_toolchain(ark_home, tmp_path):
    body = _client(tmp_path, {}).get("/tools/readiness", headers={"Authorization": "Bearer s3cret"}).json()
    assert "toolchain" not in body
    assert body["view_media"] == {"pdf": False, "pdf_enabled": False}


# --- the smoke check ----------------------------------------------------------


def _smoke_block():
    script = (REPO / "deploy" / "scripts" / "smoke.sh").read_text()
    m = re.search(r"python3 - \"\$tool_report\" <<'PY'[^\n]*\n(.*?)\nPY\n", script, re.S)
    assert m, "smoke.sh toolchain block moved — update this test"
    return m.group(1)


@pytest.mark.parametrize(
    "body, passes",
    [
        ({"view_media": {"pdf": True}, "toolchain": {"ok": True, "commands": {"pdflatex": True},
          "python": {"path": "/x", "modules": {"pypdf": True}}}}, True),
        ({"toolchain": {"ok": False, "commands": {"pdflatex": False},
          "python": {"path": "/x", "modules": {"pypdf": True}}}}, False),
        ({"toolchain": {"ok": False, "commands": {}, "python": {"path": None,
          "modules": {"pypdf": False}, "error": "python3 not on PATH"}}}, False),
        ({"search_web": {}}, True),  # older build / not configured
        ({}, True),  # the 404 fallback
    ],
)
def test_smoke_toolchain_check(body, passes):
    proc = subprocess.run([sys.executable, "-", json.dumps(body)], input=_smoke_block(),
                          text=True, capture_output=True)
    assert (proc.returncode == 0) is passes, (proc.stdout, proc.stderr)
    if not passes:
        assert "toolchain missing" in proc.stderr
