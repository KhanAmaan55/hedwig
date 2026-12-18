"""Install HEDWIG the way a user would, on nothing, and check that it starts (HRD-01, docs/30 §4).

    uv run python scripts/check_install.py

Builds the wheel, installs it into a fresh virtual environment in a throwaway folder outside
this checkout, and runs the installed `hedwig` with a throwaway home, so nothing of yours is
read or written and nothing from the source tree can leak in. No data folder is set: the
default is what is under test. It checks:

1. the wheel carries the schema (`hedwig/migrations/*.sql`);
2. the installed copy knows it is not a checkout, and keeps settings and data in `~/.hedwig`,
   expanded, whatever folder it is started from;
3. `hedwig --version` names the schema this build knows;
4. `hedwig serve` creates the database, migrates it, and answers `/v1/health` with that schema;
5. `hedwig version` then reports the database at that schema, and `hedwig doctor` agrees.

No model is needed: Ollama is pointed at a closed port, which HEDWIG reports and survives.
CI runs this on every push (`.github/workflows/ci.yml`, job "Fresh install").
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
NEWEST = len(list((ROOT / "src" / "hedwig" / "migrations").glob("*.sql")))
START_TIMEOUT = 90.0


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hedwig-install-") as scratch:
        work = Path(scratch)
        wheel = _build(work / "dist")
        _check_wheel(wheel)
        hedwig = _install(wheel, work / "venv")
        env = _environment(work)

        where = _run(
            [
                str(hedwig.with_name("python")),
                "-c",
                "from hedwig.core.config import FROM_CHECKOUT, CONFIG_DIR, ENV_FILE, load_config;"
                "print(FROM_CHECKOUT, CONFIG_DIR, ENV_FILE, load_config().database_path, sep='\\n')",
            ],
            env,
            work,
        )
        home = work / "home" / ".hedwig"
        # One value per line: a temporary folder may have spaces in its name.
        expected = ["False", str(home), "None", str(home / "hedwig.db")]
        _expect(where.splitlines() == expected, where)

        version = _run([str(hedwig), "--version"], env, work)
        _expect(f"schema   {NEWEST} (this build)" in version, version)
        _expect("database none yet" in version, version)

        _serve_until_healthy(hedwig, env, work)

        _expect((home / "hedwig.db").is_file(), f"no database at {home / 'hedwig.db'}")
        _expect(not (work / "~").exists(), "the database went to a literal ./~ folder")

        after = _run([str(hedwig), "version"], env, work)
        _expect(f"database {NEWEST}\n" in after + "\n", after)
        doctor = _run([str(hedwig), "doctor"], env, work, check=False)
        _expect(f"schema — up to date (version {NEWEST})" in doctor, doctor)

    print(f"fresh install ok: schema {NEWEST}, served, healthy")
    return 0


def _build(out: Path) -> Path:
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out)], cwd=ROOT, check=True, text=True
    )
    (wheel,) = out.glob("hedwig-*.whl")
    return wheel


def _check_wheel(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        schema = [n for n in archive.namelist() if n.startswith("hedwig/migrations/")]
    _expect(len(schema) == NEWEST, f"the wheel has {len(schema)} of {NEWEST} migrations")


def _install(wheel: Path, venv: Path) -> Path:
    subprocess.run(["uv", "venv", "--python", "3.12", str(venv)], check=True, text=True)
    subprocess.run(
        ["uv", "pip", "install", "--python", str(venv / "bin" / "python"), str(wheel)],
        check=True,
        text=True,
    )
    return venv / "bin" / "hedwig"


def _environment(work: Path) -> dict[str, str]:
    """Only what a fresh machine would have, plus a home of our own."""
    (work / "home").mkdir()
    keep = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "LC_ALL", "TMPDIR"}}
    return {
        **keep,
        "HOME": str(work / "home"),
        "HEDWIG_API__PORT": str(_free_port()),
        "HEDWIG_LLM__ENDPOINT": "http://127.0.0.1:9",
        "HEDWIG_LOGGING__FILE_ENABLED": "false",
    }


def _serve_until_healthy(hedwig: Path, env: dict[str, str], cwd: Path) -> None:
    url = f"http://127.0.0.1:{env['HEDWIG_API__PORT']}/v1/health"
    server = subprocess.Popen(
        [str(hedwig), "serve"], env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    try:
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if server.poll() is not None:
                output = server.stdout.read().decode() if server.stdout else ""
                _expect(False, f"hedwig serve exited with {server.returncode}:\n{output}")
            health = _health(url)
            if health is not None:
                _expect(health.get("schema_version") == NEWEST, f"health says {health}")
                _expect(health["subsystems"]["database"]["status"] == "ok", f"health: {health}")
                return
            time.sleep(0.5)
        _expect(False, f"no answer from {url} within {START_TIMEOUT:.0f} s")
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()


def _health(url: str) -> dict[str, Any] | None:
    """The health report, or None while nothing answers yet.

    With no model reachable HEDWIG reports itself "down" with a 503, by design (docs/16): an
    answer with a body is what proves it started, so a 503 counts as one.
    """
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        body = error.read()
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return None
    report: dict[str, Any] = json.loads(body)
    return report


def _run(command: list[str], env: dict[str, str], cwd: Path, *, check: bool = True) -> str:
    result = subprocess.run(command, env=env, cwd=cwd, capture_output=True, text=True)
    output = result.stdout + result.stderr
    if check:
        _expect(result.returncode == 0, f"{' '.join(command)} failed:\n{output}")
    return output


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _expect(condition: bool, explanation: str) -> None:
    if not condition:
        print(f"FRESH INSTALL CHECK FAILED\n{explanation}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    raise SystemExit(main())
