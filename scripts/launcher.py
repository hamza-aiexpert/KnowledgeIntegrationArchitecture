"""One-click launcher for the local (uv) stack on Windows: OpenContext.exe.

Build:  uvx pyinstaller --onefile --console --name OpenContext scripts/launcher.py
        (see README, "One-click launcher")

What it does, in order:
  1. Finds the project folder (walks up from the exe until it finds pyproject.toml).
  2. Starts Docker Desktop if needed, then the database container (`docker compose up -d db`).
  3. First run only (no chunks in the store): sample files, sample DB, schema, ingest.
  4. Starts the API, the MCP server, the UI and the source watcher (`oc watch`, which
     re-ingests a source when its files or rows change) with uv, each logging to
     logs/<name>.log.
  5. Opens the UI in the browser and waits. Enter, Ctrl+C or closing the window stops
     the services (they run in a Windows job object that dies with the launcher).

Standard library only, so the exe stays small. It never reads or prints secret values:
from .env it reads only OC_LLM_PROVIDER, to warn when Ollama is not running.
Everything binds to 127.0.0.1 (the demo identity is not authentication).
"""

from __future__ import annotations

import ctypes
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from ctypes import wintypes
from pathlib import Path

HOST = "127.0.0.1"
API_PORT, MCP_PORT, UI_PORT, OLLAMA_PORT = 8000, 8001, 7860, 11434
DOCKER_DEFAULT = Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
DOCKER_DESKTOP = Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe")
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000

# Exit-on-close for child processes ----------------------------------------------------


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (n, ctypes.c_ulonglong)
        for n in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def kill_children_on_exit() -> object | None:
    """Put this process in a job that kills every member when the last handle closes.

    Child processes inherit the job, so the services stop even when the console
    window is closed. Docker Desktop is started with CREATE_BREAKAWAY_FROM_JOB.
    """
    if os.name != "nt":
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _ExtendedLimit()
    # KILL_ON_JOB_CLOSE | BREAKAWAY_OK
    info.BasicLimitInformation.LimitFlags = 0x2000 | 0x0800
    ok = k32.SetInformationJobObject(
        wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info)
    )
    if not ok or not k32.AssignProcessToJobObject(
        wintypes.HANDLE(job), wintypes.HANDLE(k32.GetCurrentProcess())
    ):
        print(
            "  note: could not tie the services to this window; stop them with Enter before closing"
        )
        return None
    return job  # keep a reference for the life of the process


# Helpers ------------------------------------------------------------------------------


def say(msg: str) -> None:
    print(msg, flush=True)


def fail(msg: str) -> None:
    say(f"\nERROR: {msg}")
    input("\nPress Enter to close...")
    sys.exit(1)


def project_root() -> Path:
    start = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    for d in (start, *start.parents):
        if (d / "pyproject.toml").is_file() and (d / "src" / "open_context").is_dir():
            return d
    fail(
        f"Open Context project folder not found above {start}. "
        "Put OpenContext.exe in the project folder."
    )
    raise SystemExit  # unreachable; keeps type checkers happy


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, port)) == 0


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return 200 <= r.status < 500
    except OSError:
        return False


def wait_for(
    check, what: str, timeout_s: float, procs: dict[str, subprocess.Popen] | None = None
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        for name, p in (procs or {}).items():
            if p.poll() is not None:
                fail(f"{name} stopped (exit code {p.returncode}). See logs/{name}.log")
        time.sleep(1)
    fail(f"timed out waiting for {what}")


def env_value(root: Path, key: str) -> str | None:
    """Read one non-secret key from .env (process environment wins, as with uv)."""
    if key in os.environ:
        return os.environ[key]
    env = root / ".env"
    if not env.is_file():
        return None
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip().strip("\"'")
    return None


def run(cmd: list[str], root: Path, what: str, log: Path | None = None) -> None:
    say(f"  {what}...")
    if log:
        with log.open("a", encoding="utf-8") as f:
            rc = subprocess.call(cmd, cwd=root, stdout=f, stderr=subprocess.STDOUT)
    else:
        rc = subprocess.call(cmd, cwd=root)
    if rc != 0:
        fail(f"{what} failed (exit code {rc})" + (f". See {log.relative_to(root)}" if log else ""))


# Steps --------------------------------------------------------------------------------


def find_docker() -> str:
    found = shutil.which("docker")
    if found:
        return found
    if DOCKER_DEFAULT.is_file():
        return str(DOCKER_DEFAULT)
    fail("Docker not found. Install Docker Desktop, or start PostgreSQL yourself.")
    return ""


def ensure_docker(docker: str) -> None:
    def ready() -> bool:
        return (
            subprocess.call([docker, "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            == 0
        )

    if ready():
        return
    if not DOCKER_DESKTOP.is_file():
        fail("Docker is not running. Start Docker Desktop and run this again.")
    say("  starting Docker Desktop (this can take a minute)...")
    subprocess.Popen([str(DOCKER_DESKTOP)], creationflags=CREATE_BREAKAWAY_FROM_JOB)
    wait_for(ready, "Docker Desktop", 180)


def ensure_db(docker: str, root: Path) -> None:
    run([docker, "compose", "up", "-d", "db"], root, "starting the database container")

    def healthy() -> bool:
        cid = subprocess.run(
            [docker, "compose", "ps", "-q", "db"], cwd=root, capture_output=True, text=True
        ).stdout.strip()
        if not cid:
            return False
        status = subprocess.run(
            [docker, "inspect", "--format", "{{.State.Health.Status}}", cid],
            capture_output=True,
            text=True,
        ).stdout.strip()
        return status == "healthy"

    wait_for(healthy, "the database to become healthy", 120)


CHUNK_COUNT = """
import os, psycopg
try:
    with psycopg.connect(os.environ["OC_DATABASE_URL"], connect_timeout=10) as c:
        print(c.execute("SELECT count(*) FROM chunks").fetchone()[0])
except psycopg.errors.UndefinedTable:
    print(0)
"""


def first_run_setup(uv: str, root: Path, logs: Path) -> None:
    """Initialise the schema; on an empty store, also create sample data and ingest it."""
    log = logs / "setup.log"
    run(
        [uv, "run", "--env-file", ".env", "oc", "init-db"],
        root,
        "checking the database schema",
        log,
    )
    out = subprocess.run(
        [uv, "run", "--env-file", ".env", "python", "-c", CHUNK_COUNT],
        cwd=root,
        capture_output=True,
        text=True,
    )
    count = (
        out.stdout.strip().splitlines()[-1] if out.returncode == 0 and out.stdout.strip() else ""
    )
    if not count.isdigit():
        # Do not echo stderr: a connection error message could include connection details.
        fail("could not read the store. Check OC_DATABASE_URL in .env")
    if int(count) > 0:
        say(f"  store ready ({count} chunks)")
        return
    say("  empty store: first-run setup (the first ingest downloads models, can take a while)")
    docs = root / "sample_data" / "docs"
    if not any(docs.rglob("*.pdf")):
        run(
            [uv, "run", "python", "scripts/prepare_sample_data.py"],
            root,
            "creating sample PDF/DOCX files",
            log,
        )
    run(
        [uv, "run", "--env-file", ".env", "python", "scripts/seed_sample_db.py"],
        root,
        "seeding the sample database",
        log,
    )
    run([uv, "run", "--env-file", ".env", "oc", "ingest"], root, "ingesting the sources", log)


def check_llm(root: Path) -> None:
    provider = (env_value(root, "OC_LLM_PROVIDER") or "ollama").lower()
    if provider == "ollama" and not port_open(OLLAMA_PORT):
        say(
            "  note: LLM provider is ollama but Ollama is not running on port 11434;"
            " search works, 'Answer with LLM' will show 'unavailable'"
        )
    elif provider == "openai":
        say("  LLM provider: openai (permitted passages are sent to OpenAI)")


def start(name: str, cmd: list[str], root: Path, logs: Path) -> subprocess.Popen:
    f = (logs / f"{name}.log").open("a", encoding="utf-8")
    f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start =====\n")
    f.flush()
    say(f"  starting {name}...")
    return subprocess.Popen(
        cmd,
        cwd=root,
        stdout=f,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )


def stop_all(procs: dict[str, subprocess.Popen]) -> None:
    for name, p in procs.items():
        if p.poll() is None:
            # /T: uv starts python as a child; stop the whole tree.
            subprocess.call(
                ["taskkill", "/T", "/F", "/PID", str(p.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            say(f"  stopped {name}")


def main() -> None:
    os.system("")  # enable ANSI handling in the Windows console
    say("Open Context launcher\n")
    job = kill_children_on_exit()  # noqa: F841 - must stay referenced
    root = project_root()
    say(f"Project: {root}")
    uv = shutil.which("uv")
    if not uv:
        fail("uv not found on PATH. Install it from https://docs.astral.sh/uv/")
    if not (root / ".env").is_file():
        fail("no .env file. Copy .env.example to .env and fill it in.")
    busy = [p for p in (API_PORT, MCP_PORT, UI_PORT) if port_open(p)]
    if busy:
        fail(f"port(s) {busy} already in use. Stop the running oc api / mcp / ui first.")
    logs = root / "logs"
    logs.mkdir(exist_ok=True)

    say("\n[1/4] Database")
    docker = find_docker()
    ensure_docker(docker)
    ensure_db(docker, root)
    say("\n[2/4] Store")
    first_run_setup(uv, root, logs)
    say("\n[3/4] Services")
    check_llm(root)
    procs: dict[str, subprocess.Popen] = {}
    try:
        procs["api"] = start("api", [uv, "run", "--env-file", ".env", "oc", "api"], root, logs)
        wait_for(lambda: http_ok(f"http://{HOST}:{API_PORT}/health"), "the API", 300, procs)
        procs["mcp"] = start(
            "mcp", [uv, "run", "oc", "mcp", "--transport", "streamable-http"], root, logs
        )
        procs["ui"] = start("ui", [uv, "run", "--env-file", ".env", "oc", "ui"], root, logs)
        # Re-ingests a source (and rebuilds the graph) when its files or rows change.
        procs["watch"] = start(
            "watch", [uv, "run", "--env-file", ".env", "oc", "watch"], root, logs
        )
        wait_for(
            lambda: port_open(MCP_PORT) and port_open(UI_PORT),
            "the MCP server and the UI",
            180,
            procs,
        )

        say("\n[4/4] Running")
        say(f"  UI   http://{HOST}:{UI_PORT}")
        say(f"  API  http://{HOST}:{API_PORT}/docs")
        say(f"  MCP  http://{HOST}:{MCP_PORT}/mcp")
        say("  new or changed files and rows are ingested automatically (checked every 30s)")
        say("  logs in logs\\api.log, logs\\mcp.log, logs\\ui.log, logs\\watch.log")
        webbrowser.open(f"http://{HOST}:{UI_PORT}")
        say("\nPress Enter (or Ctrl+C) to stop. The database container keeps running.")
        try:
            input()
        except EOFError:
            while all(p.poll() is None for p in procs.values()):
                time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        say("\nStopping...")
        stop_all(procs)


if __name__ == "__main__":
    main()
