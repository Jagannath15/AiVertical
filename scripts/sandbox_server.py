"""Runs a pull request's own code (tests, linters) away from Jenkins.

This is the only process of the `sandbox` container, which has no network, no
credentials and none of Jenkins' files. Jenkins reaches it through a Unix
socket on a shared volume. One job per container life: the process then exits,
Docker starts the container again, and every process and file the job left
behind is gone. So one pull request can't touch the next one's run.

This process is root with four capabilities; the pull request's code runs as
JOB_UID, which can neither signal it nor open the socket.

Protocol: we say "ready\\n"; the client sends one JSON line {"kind": ...} and a
tar of the repository, then shuts down its writing side; we answer with
{"rc": int or null, "output": str, "timed_out": bool, "error": str or null}.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

SOCKET_PATH = "/run/sandbox/sandbox.sock"
WORK_DIR = "/work"
JENKINS_GID = 1000
JOB_UID = JOB_GID = 10001
MAX_TAR_BYTES = 800 * 1024 * 1024
MAX_OUTPUT_BYTES = 200_000
# Docker delays restarts of containers that ran for less than 10 seconds.
MIN_UPTIME_SECONDS = 10.5

_LINTERS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_linters.sh")
KINDS = {
    "tests": (["python3", "-m", "pytest", "tests/", "-v", "--tb=short"], 600),
    # The script writes its result to a file; stdout carries only that file.
    "linters": (["bash", "-c", 'bash "$0" >/dev/null 2>&1; cat findings/linters.json', _LINTERS], 300),
}


def job_env(home: str) -> dict:
    """Built from nothing, so no variable of this container is passed on."""
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": home, "TMPDIR": "/tmp", "LANG": "C.UTF-8", "CI": "true"}


def _kill_job(process) -> None:
    try:
        if os.getpid() == 1:
            os.kill(-1, signal.SIGKILL)  # everything in the container except us
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _read_tail(stream, tail: bytearray) -> None:
    while True:
        chunk = stream.read1(65536)
        if not chunk:
            return
        tail += chunk
        if len(tail) > MAX_OUTPUT_BYTES:
            del tail[:-MAX_OUTPUT_BYTES]


def _unpack(source, repo: str, as_user: dict) -> str:
    """Unpacks as the job's user, so a hostile archive can do no more than the
    job itself. Returns an error message or None."""
    tar = subprocess.Popen(["tar", "-x", "--no-same-owner", "-C", repo], stdin=subprocess.PIPE,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=job_env(repo), **as_user)
    received, broken = 0, False
    while True:
        chunk = source.read(1 << 20)
        if not chunk:
            break
        received += len(chunk)
        if received > MAX_TAR_BYTES:
            broken = True
        if not broken:
            try:
                tar.stdin.write(chunk)
            except BrokenPipeError:
                broken = True  # keep reading, so the client gets our answer
    try:
        tar.stdin.close()
    except BrokenPipeError:
        broken = True
    if tar.wait() != 0 or broken:
        return "the repository didn't fit into the sandbox"
    return None


def run_job(source, work_dir: str, uid: int = None, gid: int = None, kinds=None) -> dict:
    result = {"rc": None, "output": "", "timed_out": False, "error": None}
    try:
        kind = json.loads(source.readline(1000))["kind"]
        command, timeout = (kinds or KINDS)[kind]
    except (ValueError, KeyError, TypeError):
        return {**result, "error": "unknown job"}
    as_user = {} if uid is None else {"user": uid, "group": gid, "extra_groups": []}
    repo, home = os.path.join(work_dir, "repo"), os.path.join(work_dir, "home")
    for path in (repo, home):
        os.mkdir(path, 0o700)
        if uid is not None:
            os.chown(path, uid, gid)
    error = _unpack(source, repo, as_user)
    if error:
        return {**result, "error": error}

    # When memory runs out, the kernel should pick the job and not us. The job
    # enters its folder itself: we lack the capability to open other users' files.
    process = subprocess.Popen(
        ["sh", "-c", 'echo 1000 > /proc/self/oom_score_adj; cd "$0" && mkdir -p findings && exec "$@"', repo, *command],
        env=job_env(home), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True, **as_user)
    tail = bytearray()
    reader = threading.Thread(target=_read_tail, args=(process.stdout, tail), daemon=True)
    reader.start()
    try:
        result["rc"] = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        result["timed_out"] = True
    _kill_job(process)  # also what it left running in the background
    process.wait()
    reader.join(timeout=10)
    result["output"] = bytes(tail).decode("utf-8", "replace")
    return result


def serve_once(socket_path: str, work_dir: str, uid: int = None, gid: int = None, client_gid: int = None,
               kinds=None) -> None:
    if os.path.lexists(socket_path):
        os.unlink(socket_path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_path)
    if client_gid is not None:
        os.chown(socket_path, 0, client_gid)
    os.chmod(socket_path, 0o660)
    listener.listen(8)
    conn, _ = listener.accept()
    # Others waiting are refused now and connect again after the restart.
    os.unlink(socket_path)
    listener.close()
    with conn:
        conn.settimeout(120)
        conn.sendall(b"ready\n")
        with conn.makefile("rb") as source:
            result = run_job(source, work_dir, uid, gid, kinds)
        conn.sendall(json.dumps(result).encode())


def main() -> None:
    started = time.monotonic()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # PID 1 ignores it otherwise
    directory = os.path.dirname(SOCKET_PATH)
    os.chown(directory, 0, JENKINS_GID)
    os.chmod(directory, 0o750)
    try:
        serve_once(SOCKET_PATH, WORK_DIR, JOB_UID, JOB_GID, JENKINS_GID)
    except OSError as e:
        print(f"sandbox: job failed: {e}", flush=True)
    time.sleep(max(0.0, MIN_UPTIME_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
