"""Has the sandbox container run a repository's tests or linters, and writes
findings/tests.json or findings/linters.json. Runs in Jenkins, which must never
execute a pull request's code itself: see scripts/sandbox_server.py.

Fails closed: without a sandbox the check fails, it never runs here instead.
What comes back is the pull request's own output, so it is only ever text.
"""
import json
import os
import socket
import sys
import tarfile
import time

SOCKET_PATH = "/run/sandbox/sandbox.sock"
# Long enough for the other executor's job to finish first.
WAIT_SECONDS = 12 * 60
REPLY_TIMEOUT_SECONDS = 11 * 60
MAX_REPLY_BYTES = 2_000_000
SHOWN_CHARS = 2000
PYTEST_NOTHING_COLLECTED = 5


class SandboxError(Exception):
    pass


def _connect(path: str, wait: float, sleep, clock) -> socket.socket:
    """A connection the sandbox has accepted. It takes one job at a time and
    restarts after each, so being refused just means "not yet"."""
    deadline = clock() + wait
    while True:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(max(1.0, deadline - clock()))
            conn.connect(path)
            if conn.recv(6, socket.MSG_WAITALL) == b"ready\n":
                conn.settimeout(REPLY_TIMEOUT_SECONDS)
                return conn
        except OSError:
            pass
        conn.close()
        if clock() >= deadline:
            raise SandboxError("the sandbox container isn't available. Is it running? (docker compose up -d)")
        sleep(1)


def _send_repo(conn: socket.socket, repo_dir: str) -> None:
    with conn.makefile("wb") as out, tarfile.open(fileobj=out, mode="w|") as tar:
        for name in sorted(os.listdir(repo_dir)):
            # Not the history, and not what the scanners found so far.
            if name not in (".git", "findings"):
                tar.add(os.path.join(repo_dir, name), arcname=name)


def run(kind: str, repo_dir: str = ".", path: str = SOCKET_PATH, wait: float = WAIT_SECONDS,
        sleep=time.sleep, clock=time.monotonic) -> dict:
    with _connect(path, wait, sleep, clock) as conn:
        try:
            conn.sendall(json.dumps({"kind": kind}).encode() + b"\n")
            _send_repo(conn, repo_dir)
            conn.shutdown(socket.SHUT_WR)
        except (BrokenPipeError, ConnectionResetError):
            pass  # it may still have told us why
        reply = b""
        try:
            while len(reply) <= MAX_REPLY_BYTES:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                reply += chunk
        except OSError as e:
            raise SandboxError(f"no answer from the sandbox ({type(e).__name__})")
    try:
        result = json.loads(reply)
        if result["error"]:
            raise SandboxError(str(result["error"]))
        return {"rc": result["rc"], "output": str(result["output"]), "timed_out": bool(result["timed_out"])}
    except (ValueError, KeyError, TypeError):
        raise SandboxError("the sandbox stopped while running this, perhaps out of memory")


def tests_finding(result: dict) -> dict:
    output = result["output"][-SHOWN_CHARS:]  # pytest ends with what failed
    if result["timed_out"]:
        return {"passed": False, "tool": "pytest", "output": output + "\nStopped: the tests took too long."}
    if result["rc"] == PYTEST_NOTHING_COLLECTED:
        return {"passed": True, "tool": "pytest: no Python tests found", "output": ""}
    return {"passed": result["rc"] == 0, "tool": "pytest", "output": output}


def linters_finding(result: dict) -> dict:
    if result["timed_out"]:
        return {"passed": False, "tool": "linters", "output": "Stopped: the linters took too long."}
    try:
        found = json.loads(result["output"])
        return {"passed": found["passed"] is True, "tool": str(found["tool"])[:40],
                "output": str(found["output"])[:SHOWN_CHARS]}
    except (ValueError, KeyError, TypeError):
        return {"passed": False, "tool": "linters", "output": "The linters gave no usable result."}


FINDINGS = {"tests": tests_finding, "linters": linters_finding}


def main(argv=None, **options) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in FINDINGS:
        print("usage: sandbox_client.py tests|linters", file=sys.stderr)
        return 2
    kind = argv[0]
    try:
        finding = FINDINGS[kind](run(kind, **options))
    except (SandboxError, OSError, tarfile.TarError) as e:
        finding = {"passed": False, "tool": "sandbox", "output": f"Couldn't run the {kind}: {e}"}
    os.makedirs("findings", exist_ok=True)
    with open(os.path.join("findings", f"{kind}.json"), "w", encoding="utf-8") as f:
        json.dump(finding, f)
    print(f"{kind} ({finding['tool']}): {'passed' if finding['passed'] else 'FAILED'}")
    print(finding["output"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
