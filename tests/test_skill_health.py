"""Skill health: import failures are recorded and an agent's missing
always_loaded_skills entry is reported on GET /tools/readiness, and the
deploy health gate + smoke fail on it. Hardening for a silent failure mode:
a skill that fails to import was only printed to stderr, leaving /health
green and the model with "unknown tool: …"."""

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ark import skills
from ark.config import AgentConfig, Config, ProviderConfig, ServerConfig
from ark.server import create_app

REPO = Path(__file__).resolve().parent.parent

GOOD = '''
"""Gateway tools."""
from ark.skills import tool

@tool
def mineai_list_tools() -> str:
    return "[]"
'''
BROKEN = '''
"""Broken."""
import module_that_does_not_exist  # noqa: F401
'''


def write_skill(home, name, body, agent=None):
    d = home / ("agents/" + agent + "/skills" if agent else "skills")
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.py").write_text(textwrap.dedent(body))


def agent(ws, always=()):
    ws.mkdir(exist_ok=True)
    return AgentConfig(
        name="talos", provider="anthropic", model="m", workspace=ws,
        always_loaded_skills=list(always),
    )


def test_import_failure_is_recorded_and_cleared(ark_home):
    write_skill(ark_home, "broken", BROKEN)
    skills.discover([])
    (failure,) = skills.failures()
    assert failure["name"] == "broken" and failure["scope"] == "global"
    assert failure["error"].startswith("ModuleNotFoundError")
    (ark_home / "skills" / "broken.py").unlink()
    skills.discover([])
    assert skills.failures() == []


def test_health_names_a_missing_always_loaded_skill(ark_home, tmp_path):
    write_skill(ark_home, "mineai_tools", BROKEN, agent="talos")
    skills.discover(["talos"])
    h = skills.health({"talos": agent(tmp_path / "ws", always=["mineai_tools", "notes"])})
    assert h["ok"] is False
    assert h["missing_always_loaded"] == [
        {"agent": "talos", "skill": "mineai_tools", "reason": "failed to import"},
        {"agent": "talos", "skill": "notes", "reason": "not found"},
    ]
    assert [f["scope"] for f in h["failed"]] == ["agent:talos"]


def test_health_ok_when_always_loaded_skills_loaded(ark_home, tmp_path):
    write_skill(ark_home, "mineai_tools", GOOD, agent="talos")
    write_skill(ark_home, "extra", BROKEN)  # not always-loaded: reported, not fatal
    skills.discover(["talos"])
    h = skills.health({"talos": agent(tmp_path / "ws", always=["mineai_tools"])})
    assert h["ok"] is True
    assert {"name": "mineai_tools", "tools": 1} in h["loaded"]
    assert [f["name"] for f in h["failed"]] == ["extra"]


def test_readiness_endpoint_reports_skills(ark_home, tmp_path):
    write_skill(ark_home, "mineai_tools", BROKEN, agent="talos")
    cfg = Config(
        server=ServerConfig(host="127.0.0.1", port=0, auth_secret="s3cret"),
        providers={"anthropic": ProviderConfig(provider_type="anthropic", api_key="k")},
        tools={},
        agents={"talos": agent(tmp_path / "ws", always=["mineai_tools"])},
    )
    client = TestClient(create_app(cfg))
    body = client.get("/tools/readiness", headers={"Authorization": "Bearer s3cret"}).json()
    assert body["search_web"] == {"configured": False, "provider": "brave"}
    assert body["skills"]["ok"] is False
    assert body["skills"]["missing_always_loaded"][0]["skill"] == "mineai_tools"
    assert "skill_health" in client.get("/health").json()["features"]


# --- the gate the deploy and the smoke run ----------------------------------


def _gate_blocks():
    blocks = []
    for rel in ("deploy/deploy-remote.sh", "deploy/scripts/smoke.sh"):
        script = (REPO / rel).read_text()
        m = re.search(r"python3 - \"\$readiness\" <<'PY'[^\n]*\n(.*?)\nPY\n", script, re.S)
        assert m, f"{rel}: skill gate block moved — update this test"
        blocks.append((rel, m.group(1)))
    return blocks


@pytest.mark.parametrize("rel, code", _gate_blocks())
@pytest.mark.parametrize(
    "body, passes",
    [
        ({"search_web": {}, "skills": {"ok": True, "loaded": [], "failed": [], "missing_always_loaded": []}}, True),
        # An import failure of a skill nobody always-loads is reported, not fatal.
        ({"skills": {"ok": True, "failed": [{"name": "x", "scope": "global", "error": "E"}], "missing_always_loaded": []}}, True),
        ({"skills": {"ok": False, "failed": [], "missing_always_loaded": [
            {"agent": "talos", "skill": "mineai_tools", "reason": "failed to import"}]}}, False),
        ({"search_web": {}}, True),  # older build: no `skills` entry
        ({}, True),  # smoke's 404 fallback
    ],
)
def test_skill_gate(rel, code, body, passes):
    proc = subprocess.run(
        [sys.executable, "-", json.dumps(body)], input=code, text=True, capture_output=True,
    )
    assert (proc.returncode == 0) is passes, (rel, proc.stdout, proc.stderr)
    if not passes:
        assert "mineai_tools" in proc.stderr
