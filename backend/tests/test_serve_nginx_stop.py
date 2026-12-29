"""Regression coverage for ``make stop``.

#3758: macOS nginx argv rewriting hid nginx from the stop path.
#10000: without lsof on Linux, services kept running behind a success message.
"""

from __future__ import annotations

import shlex
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from support.shell import require_script_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVE_SH = REPO_ROOT / "scripts" / "serve.sh"


def _extract_shell_function(name: str) -> str:
    text = SERVE_SH.read_text(encoding="utf-8")
    marker = f"{name}() {{"
    start = text.index(marker)
    depth = 0
    chunks: list[str] = []

    for line in text[start:].splitlines(keepends=True):
        chunks.append(line)
        depth += line.count("{") - line.count("}")
        if depth == 0:
            return "".join(chunks)

    raise AssertionError(f"Could not extract shell function {name}")


def _is_repo_nginx_pid(
    *,
    command: str,
    args: str,
    repo_root: Path | str,
    deerflow_pid: bool = False,
) -> bool:
    bash = require_script_bash()

    function = _extract_shell_function("_is_repo_nginx_pid")
    script = f"""
REPO_ROOT={shlex.quote(str(repo_root))}
DEERFLOW_ROOTS={shlex.quote(str(repo_root))}
FAKE_COMMAND={shlex.quote(command)}
FAKE_ARGS={shlex.quote(args)}
FAKE_DEERFLOW_PID={1 if deerflow_pid else 0}

_is_deerflow_pid() {{
    [ "$FAKE_DEERFLOW_PID" = "1" ]
}}

ps() {{
    case "$*" in
        *"-o comm="*) printf '%s\\n' "$FAKE_COMMAND" ;;
        *"-o args="*) printf '%s\\n' "$FAKE_ARGS" ;;
        *) return 1 ;;
    esac
}}

{function}

_is_repo_nginx_pid 12345
"""
    result = subprocess.run([bash, "-c", script], check=False)
    return result.returncode == 0


def test_repo_nginx_pid_accepts_macos_rewritten_master_command(tmp_path):
    # The simulated macOS ps line embeds POSIX-form paths no matter which host
    # runs this test, so build the fixture with forward slashes explicitly;
    # on Windows a Path would render with backslashes and never match the
    # "$root"/docker/nginx/... pattern the shell function greps for.
    repo_root = (tmp_path / "deer-flow").as_posix()
    nginx_conf = f"{repo_root}/docker/nginx/nginx.local.conf"

    assert _is_repo_nginx_pid(
        command=f"nginx: master process /opt/homebrew/bin/nginx -c {nginx_conf}",
        args=f"nginx: master process /opt/homebrew/bin/nginx -c {nginx_conf} -p {repo_root}",
        repo_root=repo_root,
    )


def test_repo_nginx_pid_accepts_bind_host_rendered_config(tmp_path):
    # With BIND_HOST set, nginx-local-conf.sh starts nginx on temp/nginx.local.conf.
    repo_root = (tmp_path / "deer-flow").as_posix()
    nginx_conf = f"{repo_root}/temp/nginx.local.conf"

    assert _is_repo_nginx_pid(
        command="nginx",
        args=f"nginx: master process nginx -g daemon off; -c {nginx_conf} -p {repo_root}",
        repo_root=repo_root,
    )


def test_repo_nginx_pid_accepts_macos_rewritten_worker_after_repo_check(tmp_path):
    repo_root = tmp_path / "deer-flow"

    assert _is_repo_nginx_pid(
        command="nginx: worker process",
        args="nginx: worker process",
        repo_root=repo_root,
        deerflow_pid=True,
    )


@pytest.mark.parametrize(
    ("command", "args", "deerflow_pid"),
    [
        ("nginx: worker process", "nginx: worker process", False),
        ("python", "python -m nginx /tmp/deer-flow/docker/nginx/nginx.local.conf", True),
    ],
)
def test_repo_nginx_pid_rejects_unowned_or_non_nginx_processes(
    tmp_path,
    command: str,
    args: str,
    deerflow_pid: bool,
):
    assert not _is_repo_nginx_pid(
        command=command,
        args=args,
        repo_root=tmp_path / "deer-flow",
        deerflow_pid=deerflow_pid,
    )


linux_only = pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="reads listeners from Linux procfs")

_LISTENER = """
import socket, sys
family = socket.AF_INET6 if ":" in sys.argv[1] else socket.AF_INET
with socket.socket(family) as server:
    server.bind((sys.argv[1], 0))
    server.listen()
    print(server.getsockname()[1], flush=True)
    sys.stdin.read()
"""
_STOP_TOOLS = ("awk", "bash", "cat", "dirname", "grep", "ls", "pgrep", "ps", "sed", "sleep", "sort", "tail", "tr")
_SERVICE_PORTS = ("8001", "3000", "2026")

Listen = Callable[..., tuple[subprocess.Popen, str]]


@pytest.fixture
def listen() -> Iterator[Listen]:
    """Start real listeners on free ports, and reap any that a test leaves alive."""
    processes: list[subprocess.Popen] = []

    def start(cwd: Path, host: str = "127.0.0.1") -> tuple[subprocess.Popen, str]:
        cwd.mkdir(parents=True, exist_ok=True)
        process = subprocess.Popen([sys.executable, "-c", _LISTENER, host], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        processes.append(process)
        assert process.stdout is not None
        port = process.stdout.readline().strip()
        assert port, "listener did not start"
        return process, port

    yield start
    for process in processes:
        process.kill()
        process.communicate()


def _free_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return str(probe.getsockname()[1])


def _stop_without_lsof(tmp_path: Path, ports: list[str], *, tools: tuple[str, ...] = (), prelude: str = "") -> subprocess.CompletedProcess[str]:
    """Run the real ``serve.sh --stop`` against ``ports`` with no lsof on PATH."""
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    source = SERVE_SH.read_text(encoding="utf-8")
    # Real service ports could belong to a developer's running stack.
    for service_port, port in zip(_SERVICE_PORTS, ports, strict=True):
        source = source.replace(service_port, port)
    (scripts / "serve.sh").write_text(source, encoding="utf-8")
    (scripts / "cleanup-containers.sh").write_text("exit 0\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in (*_STOP_TOOLS, *tools):
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} is not installed")
        (bin_dir / tool).symlink_to(found)

    script = f'sleep() {{ command sleep 0.05; }}\n{prelude}\nsource "$@"\n'
    return subprocess.run(
        [require_script_bash(), "-c", script, "stop-test", str(scripts / "serve.sh"), "--stop"],
        cwd=scripts.parent,
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _ipv6_loopback() -> str:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return "127.0.0.1"
    return "::1"


@linux_only
@pytest.mark.parametrize("tools", [("ss",), ()], ids=["with-ss", "procfs-only"])
def test_stop_without_lsof_releases_every_service_port(tmp_path: Path, listen: Listen, tools: tuple[str, ...]) -> None:
    checkout = tmp_path / "checkout"
    services = [listen(checkout / "backend"), listen(checkout / "frontend", _ipv6_loopback()), listen(checkout / "docker")]

    result = _stop_without_lsof(tmp_path, [port for _, port in services], tools=tools)

    assert result.returncode == 0, result.stderr
    assert "All services stopped" in result.stdout
    for process, _ in services:
        assert process.wait(timeout=5) != 0


@linux_only
def test_stop_without_lsof_leaves_unrelated_listener_running(tmp_path: Path, listen: Listen) -> None:
    service, service_port = listen(tmp_path / "checkout" / "backend")
    # A sibling whose path starts with the checkout path is still not ours.
    unrelated, unrelated_port = listen(tmp_path / "checkout-notes" / "app")

    result = _stop_without_lsof(tmp_path, [service_port, unrelated_port, _free_port()])

    assert result.returncode == 0, result.stderr
    assert service.wait(timeout=5) != 0
    assert unrelated.poll() is None


@linux_only
@pytest.mark.parametrize(
    ("prelude", "problem"),
    [
        # Another user's /proc entries are unreadable, so no PID can be found.
        ("ls() { return 2; }", "Port {port} is still in use, but its process could not be identified."),
        ("kill() { return 1; }", "Port {port} is still held by DeerFlow process {pid}."),
    ],
    ids=["unidentified", "survives-kill"],
)
def test_stop_fails_while_a_service_port_is_still_held(tmp_path: Path, listen: Listen, prelude: str, problem: str) -> None:
    process, port = listen(tmp_path / "checkout" / "backend")

    result = _stop_without_lsof(tmp_path, [port, _free_port(), _free_port()], prelude=prelude)

    assert process.poll() is None
    assert result.returncode == 1
    assert "All services stopped" not in result.stdout
    assert problem.format(port=port, pid=process.pid) in result.stderr
