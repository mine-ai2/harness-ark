#!/usr/bin/env python3
"""Structural checks on the talos-deploy workflows (mine-capstone#1085).

Run by talos-test and locally: python3 deploy/tests/check-talos-deploy.py
(needs PyYAML). Guards the properties the deploy depends on that actionlint
cannot see: prod waits for dev, secrets reach the reusable workflow, one
leg never cancels another, every matrix entry is a production
environment name (a typo would make GitHub auto-create an UNPROTECTED
environment on the next run), and every variable render-config.sh needs
reaches deploy-remote.sh under its own name, with the preflight requiring
exactly the non-optional ones.
"""

import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
REUSABLE = "./.github/workflows/talos-deploy-env.yml"
PROD_ENV = re.compile(r"production(-[a-z0-9]([a-z0-9-]*[a-z0-9])?)?")

failures = []


def check(ok, message):
    if not ok:
        failures.append(message)


def load(name):
    doc = yaml.safe_load((WORKFLOWS / name).read_text())
    # PyYAML (YAML 1.1) parses a bare `on:` key as boolean True.
    doc["on"] = doc.pop(True, doc.get("on"))
    return doc


caller = load("talos-deploy.yml")
callee = load("talos-deploy-env.yml")

check(
    caller["on"] == {"push": {"branches": ["main"]}, "workflow_dispatch": None},
    f"talos-deploy triggers changed: {caller['on']!r}",
)
jobs = caller.get("jobs", {})
check(set(jobs) == {"deploy-dev", "deploy-prod"}, f"talos-deploy jobs: {sorted(jobs)}")
dev, prod = jobs.get("deploy-dev", {}), jobs.get("deploy-prod", {})

check(dev.get("uses") == REUSABLE, "deploy-dev must call talos-deploy-env.yml")
check(dev.get("with") == {"environment": "development"}, "deploy-dev must deploy `development`")
check(dev.get("secrets") == "inherit", "deploy-dev must pass `secrets: inherit`")

check(prod.get("uses") == REUSABLE, "deploy-prod must call talos-deploy-env.yml")
check(prod.get("needs") in ("deploy-dev", ["deploy-dev"]), "deploy-prod must `needs: deploy-dev`")
check(prod.get("secrets") == "inherit", "deploy-prod must pass `secrets: inherit`")
check(
    prod.get("with") == {"environment": "${{ matrix.environment }}"},
    "deploy-prod must pass `environment: ${{ matrix.environment }}`",
)
strategy = prod.get("strategy", {})
check(strategy.get("fail-fast") is False, "deploy-prod must set `fail-fast: false`")
envs = strategy.get("matrix", {}).get("environment", [])
check(isinstance(envs, list) and "production" in envs, "the matrix must include `production`")
for env in envs if isinstance(envs, list) else []:
    check(
        isinstance(env, str) and PROD_ENV.fullmatch(env),
        f"matrix entry {env!r} is not production or production-<slug>",
    )
check(len(envs) == len(set(envs)), "duplicate matrix entries")

check(list(callee["on"]) == ["workflow_call"], "talos-deploy-env.yml must be workflow_call only")
inputs = callee["on"].get("workflow_call", {}).get("inputs", {})
check(
    inputs.get("environment", {}).get("required") is True
    and inputs.get("environment", {}).get("type") == "string",
    "talos-deploy-env.yml needs a required string input `environment`",
)
deploy = callee.get("jobs", {}).get("deploy", {})
check(deploy.get("environment") == "${{ inputs.environment }}", "callee must declare `environment: ${{ inputs.environment }}`")
check(
    deploy.get("concurrency") == {"group": "deploy-${{ inputs.environment }}", "cancel-in-progress": False},
    "callee concurrency must be deploy-${{ inputs.environment }}, cancel-in-progress: false",
)

# --- What reaches the droplet -------------------------------------------------
# Every variable render-config.sh substitutes must reach deploy-remote.sh
# through the one "Run remote deploy" step, under its own name and from its
# own secret. An optional one that is dropped or crossed renders as "" (or as
# another key's value) and the deploy stays green with the feature off or
# misconfigured (web search, mine-capstone#1422), so nothing else would notice.
steps = {s.get("name"): s for s in deploy.get("steps", []) if isinstance(s, dict)}
PREFLIGHT, REMOTE = "Check environment configuration", "Run remote deploy"
for wanted in (PREFLIGHT, "Set up SSH", "Rsync code to /opt/harness-ark", REMOTE, "External smoke test"):
    check(wanted in steps, f"talos-deploy-env.yml: step {wanted!r} not found")

# 1. No crossed wires: every env entry of every step reads the secret or
#    variable of the same name (TARGET_ENV is the one input).
for step_name, step in steps.items():
    for key, value in (step.get("env") or {}).items():
        if key == "TARGET_ENV":
            check(value == "${{ inputs.environment }}", f"{step_name}: TARGET_ENV must be ${{{{ inputs.environment }}}}")
            continue
        check(
            value in (f"${{{{ secrets.{key} }}}}", f"${{{{ vars.{key} }}}}"),
            f"{step_name}: env {key} must be ${{{{ secrets.{key} }}}} or ${{{{ vars.{key} }}}}, got {value!r}",
        )


def joined(run):
    """A run block with backslash line continuations folded into one line."""
    return re.sub(r"\\\n\s*", " ", run or "")


# 2. The deploy.env block: one `printf '%s=%s\n' NAME "$NAME"` line per
#    forwarded variable, the same NAME twice, and nothing else printf-shaped.
remote = steps.get(REMOTE, {})
remote_env = set(remote.get("env") or {})
remote_run = remote.get("run", "")
PRINTF_LINE = re.compile(r"""printf '%s=%s\\n' ([A-Z][A-Z0-9_]*) "\$([A-Z][A-Z0-9_]*)\"""")
forwarded = []
for line in remote_run.splitlines():
    if "printf" not in line:
        continue
    match = PRINTF_LINE.fullmatch(line.strip())
    if not match:
        check(False, f"{REMOTE}: unexpected printf line: {line.strip()!r}")
    elif match.group(1) != match.group(2):
        check(False, f"{REMOTE}: deploy.env line writes {match.group(1)} from ${match.group(2)}")
    else:
        forwarded.append(match.group(1))
check(len(forwarded) == len(set(forwarded)), f"{REMOTE}: a variable is written to deploy.env twice: {forwarded}")
forwarded = set(forwarded)
# DEPLOY_HOST / DEPLOY_USER address the ssh call itself; everything else the
# step declares (from secrets or vars alike) must be written to deploy.env.
sent = remote_env - {"DEPLOY_HOST", "DEPLOY_USER"}
check(
    sent == forwarded,
    f"{REMOTE}: env {sorted(sent)} != lines written to deploy.env {sorted(forwarded)}",
)

# 3. The file written is the file ssh reads on stdin.
remote_cmds = [c.strip() for c in joined(remote_run).splitlines()]
check(
    '} > "$RUNNER_TEMP/deploy.env"' in remote_cmds,
    f"{REMOTE}: the printf group must be written to \"$RUNNER_TEMP/deploy.env\"",
)
ssh_cmds = [c for c in remote_cmds if c.startswith("ssh ")]
check(
    len(ssh_cmds) == 1
    and "deploy-remote.sh'" in ssh_cmds[0]
    and ssh_cmds[0].endswith('< "$RUNNER_TEMP/deploy.env"'),
    f"{REMOTE}: the ssh call must run deploy-remote.sh with stdin `< \"$RUNNER_TEMP/deploy.env\"`: {ssh_cmds}",
)

# 4. render-config.sh's variable lists are the source of truth for what is
#    forwarded and for what is optional.
render = (ROOT / "deploy" / "render-config.sh").read_text()


def bash_array(name):
    match = re.search(rf"^{name}=\(\n(.*?)^\)", render, re.S | re.M)
    check(match is not None, f"render-config.sh: {name} array not found")
    return set(match.group(1).split()) if match else set()


# ARK_HOST / ARK_PORT default inside deploy-remote.sh; SEARCH_WEB_PROVIDER is
# derived by render-config.sh from whichever search key is present.
required = bash_array("REQUIRED_VARS") - {"ARK_HOST", "ARK_PORT"}
optional = bash_array("OPTIONAL_VARS") - {"SEARCH_WEB_PROVIDER"}
check(
    (required | optional) <= forwarded,
    f"render-config.sh variables not forwarded by talos-deploy-env.yml: {sorted((required | optional) - forwarded)}",
)

# 5. The preflight requires exactly what the other steps need: every secret
#    and variable they read, minus the optional ones. Both its env and the
#    names its loop walks are checked; a name in the loop without an env
#    entry (or an optional one) would fail every deploy, a missing one would
#    let a half-configured environment through to the rsync.
needed = set()
for step_name, step in steps.items():
    if step_name != PREFLIGHT:
        needed |= set(step.get("env") or {})
needed -= optional
check(required <= needed, f"required render-config.sh variables not used by any step: {sorted(required - needed)}")
preflight = steps.get(PREFLIGHT, {})
preflight_env = set(preflight.get("env") or {}) - {"TARGET_ENV"}
check(
    preflight_env == needed,
    f"{PREFLIGHT}: env {sorted(preflight_env)} != required secrets and variables {sorted(needed)}",
)
loop = re.search(r"^\s*for name in ([A-Z0-9_ ]+); do$", joined(preflight.get("run", "")), re.M)
loop_names = loop.group(1).split() if loop else []
check(loop is not None, f"{PREFLIGHT}: `for name in ...; do` loop not found")
check(len(loop_names) == len(set(loop_names)), f"{PREFLIGHT}: a name is listed twice in the loop")
check(
    set(loop_names) == needed,
    f"{PREFLIGHT}: loop checks {sorted(loop_names)} != required secrets and variables {sorted(needed)}",
)

if failures:
    for message in failures:
        print(f"FAIL: {message}", file=sys.stderr)
    sys.exit(1)
print("check-talos-deploy.py: all checks passed")
