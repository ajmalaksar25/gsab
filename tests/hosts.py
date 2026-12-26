"""Start an MCP server the way different apps do. Usage: python tests/hosts.py /abs/path/gsab mcp"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import product

CLIENTS = ("claude-code", "codex-mcp-client", "claude-ai")
PROTOCOLS = ("2025-11-25", "2025-06-18", "2024-11-05")
CAPABILITIES = ({}, {"elicitation": {}})


def bare_env() -> dict[str, str]:
    """What an app started from the desktop passes on: system folders only, no TERM."""
    if os.name == "nt":
        root = os.environ["SYSTEMROOT"]
        keep = ("SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
        return {"PATH": rf"{root}\System32;{root}"} | {k: os.environ[k] for k in keep}
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": tempfile.mkdtemp()}


def check(command: list[str], client: str, protocol: str, capabilities: dict) -> str:
    """Return "" when the server starts, lists tools and exits cleanly, else what went wrong."""
    initialize = {
        "protocolVersion": protocol,
        "capabilities": capabilities,
        "clientInfo": {"name": client, "version": "1"},
    }
    with tempfile.TemporaryFile() as log:
        server = subprocess.Popen(
            command,
            env=bare_env(),
            cwd=os.path.abspath(os.sep),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
        )
        timer = threading.Timer(60, server.kill)
        timer.start()

        def send(**message) -> None:
            server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            server.stdin.flush()

        def receive() -> dict:
            message = json.loads(server.stdout.readline())
            assert message["jsonrpc"] == "2.0", message
            return message

        def result(request_id: int) -> dict:
            while (message := receive()).get("id") != request_id:
                pass
            return message["result"]

        try:
            send(id=1, method="initialize", params=initialize)
            assert result(1)["protocolVersion"] == protocol
            send(method="notifications/initialized")
            send(id=2, method="tools/list")
            assert result(2)["tools"], "tools/list is empty"
            server.stdin.close()
            for line in server.stdout:
                assert json.loads(line)["jsonrpc"] == "2.0", line
            assert server.wait() == 0, f"exit code {server.returncode}"
            return ""
        except Exception as error:
            server.kill()
            log.seek(0)
            return f"{type(error).__name__}: {error}\n{log.read().decode(errors='replace')[-2000:]}"
        finally:
            timer.cancel()


def main() -> int:
    command = sys.argv[1:]
    runs = list(product(CLIENTS, PROTOCOLS, CAPABILITIES))
    problems = {str(run): check(command, *run) for run in runs}
    with ThreadPoolExecutor(6) as pool:
        together = list(pool.map(lambda _: check(command, *runs[0]), range(6)))
    problems |= {f"copy {n} of six at once": problem for n, problem in enumerate(together, 1)}
    for name, problem in problems.items():
        print("FAIL" if problem else "ok", name, problem)
    return int(any(problems.values()))


if __name__ == "__main__":
    sys.exit(main())
