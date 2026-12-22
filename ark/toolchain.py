"""What `run_command` can use on this host (GET /tools/readiness).

Opt-in through config — the harness does not guess what a deployment
installs:

    "tools": {
      "run_command": {
        "toolchain": {
          "commands": ["python3", "pip", "unzip", "pandoc", "pdflatex"],
          "python_modules": ["pypdf", "reportlab", "pandas"]
        }
      }
    }

Each command is looked up on the server process's PATH — the PATH
`run_command` children inherit — and each module is checked with the
`python3` found there (`importlib.util.find_spec`, so nothing is imported).
Results are cached for CACHE_SECONDS: readiness is polled by operator
consoles and must stay cheap.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from typing import Any

CACHE_SECONDS = 300
_PROBE_TIMEOUT = 15

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict]] = {}

_FIND_SPECS = (
    "import importlib.util, json, sys\n"
    "names = json.loads(sys.argv[1])\n"
    "out = {}\n"
    "for n in names:\n"
    "    try:\n"
    "        out[n] = importlib.util.find_spec(n) is not None\n"
    "    except Exception:\n"
    "        out[n] = False\n"
    "print(json.dumps(out))\n"
)


def _spec(tools_cfg: dict | None) -> dict | None:
    cfg = ((tools_cfg or {}).get("run_command") or {})
    spec = cfg.get("toolchain") if isinstance(cfg, dict) else None
    if not isinstance(spec, dict):
        return None
    commands = [str(c) for c in spec.get("commands") or [] if str(c).strip()]
    modules = [str(m) for m in spec.get("python_modules") or [] if str(m).strip()]
    if not commands and not modules:
        return None
    return {"commands": commands, "python_modules": modules}


def _probe(spec: dict) -> dict:
    commands = {name: shutil.which(name) is not None for name in spec["commands"]}
    python = shutil.which("python3")
    modules: dict[str, bool] = {}
    error = None
    if spec["python_modules"]:
        if python is None:
            modules = {m: False for m in spec["python_modules"]}
            error = "python3 not on PATH"
        else:
            try:
                proc = subprocess.run(
                    [python, "-c", _FIND_SPECS, json.dumps(spec["python_modules"])],
                    capture_output=True, text=True, timeout=_PROBE_TIMEOUT,
                )
                modules = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
                if proc.returncode != 0:
                    error = (proc.stderr or "").strip()[-300:] or f"exit {proc.returncode}"
            except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                error = f"{type(e).__name__}: {e}"
            modules = {m: bool(modules.get(m)) for m in spec["python_modules"]}
    out: dict[str, Any] = {
        "ok": all(commands.values()) and all(modules.values()),
        "commands": commands,
        "python": {"path": python, "modules": modules},
    }
    if error:
        out["python"]["error"] = error
    return out


def readiness(tools_cfg: dict | None, *, now: float | None = None) -> dict | None:
    """The toolchain report, or None when no toolchain is configured."""
    spec = _spec(tools_cfg)
    if spec is None:
        return None
    key = json.dumps(spec, sort_keys=True)
    now = time.monotonic() if now is None else now
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    report = _probe(spec)
    with _lock:
        _cache[key] = (now, report)
    return report


def reset_cache() -> None:
    with _lock:
        _cache.clear()
