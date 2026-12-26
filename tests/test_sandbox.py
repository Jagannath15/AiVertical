import json
import os
import socket
import threading
import time

import pytest

from scripts import sandbox_client, sandbox_server
from scripts.sandbox_client import SandboxError, linters_finding, run, tests_finding as finding_from_tests

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.name == "nt", reason="needs Unix sockets")


@pytest.fixture
def sandbox(tmp_path_factory):
    """start(command, timeout) -> socket path of a sandbox serving one job."""
    threads = []

    def start(command, timeout=20):
        base = tmp_path_factory.mktemp("s")
        path = str(base / "s.sock")
        (base / "work").mkdir()
        t = threading.Thread(target=sandbox_server.serve_once, args=(path, str(base / "work")),
                             kwargs={"kinds": {"tests": (command, timeout)}}, daemon=True)
        t.start()
        threads.append(t)
        return path

    yield start
    for t in threads:
        t.join(timeout=5)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "a.txt").write_text("hello")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("private")
    (tmp_path / "findings").mkdir()
    (tmp_path / "findings" / "semgrep.json").write_text("{}")
    return str(tmp_path)


def test_runs_in_a_copy_without_git_history_or_findings(sandbox, repo):
    result = run("tests", repo, sandbox(["sh", "-c", "cat tests/a.txt; ls -A . findings; touch made; exit 3"]), wait=5)
    assert result["rc"] == 3 and result["output"].startswith("hello")
    assert ".git" not in result["output"] and "semgrep" not in result["output"]
    assert not os.path.exists(os.path.join(repo, "made"))


def test_job_gets_none_of_our_environment(sandbox, repo, monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "s3cret-value")
    assert "s3cret-value" not in run("tests", repo, sandbox(["env"]), wait=5)["output"]


def test_timeout_and_background_processes_end_the_job(sandbox, repo):
    started = time.monotonic()
    assert run("tests", repo, sandbox(["sleep", "60"], timeout=1), wait=5)["timed_out"] is True
    # A process left behind keeps the output pipe open; it must not hold us up.
    assert run("tests", repo, sandbox(["sh", "-c", "sleep 60 & echo done"]), wait=5)["output"] == "done\n"
    assert time.monotonic() - started < 15


def test_keeps_the_end_of_long_output(sandbox, repo):
    out = run("tests", repo, sandbox(["sh", "-c", "yes | head -c 900000; echo THE-END"]), wait=5)["output"]
    assert len(out) <= sandbox_server.MAX_OUTPUT_BYTES and out.endswith("THE-END\n")


def test_unknown_job_and_oversized_repo_are_refused(sandbox, repo, monkeypatch):
    with pytest.raises(SandboxError, match="unknown job"):
        run("rm", repo, sandbox(["true"]), wait=5)
    monkeypatch.setattr(sandbox_server, "MAX_TAR_BYTES", 10)
    with pytest.raises(SandboxError, match="fit"):
        run("tests", repo, sandbox(["true"]), wait=5)


def test_waits_for_a_sandbox_that_is_restarting(sandbox, repo, tmp_path_factory):
    path = str(tmp_path_factory.mktemp("w") / "s.sock")
    tries = []

    def sleep(_):
        tries.append(1)
        if len(tries) == 2:
            os.symlink(sandbox(["echo", "ok"]), path)
        time.sleep(0.05)

    assert run("tests", repo, path, wait=5, sleep=sleep)["output"] == "ok\n"


def test_missing_sandbox_fails_the_check(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert sandbox_client.main(["tests"], path=str(tmp_path / "none.sock"), wait=0) == 0
    finding = json.loads((tmp_path / "findings" / "tests.json").read_text())
    assert finding["passed"] is False and "isn't available" in finding["output"]


def test_findings_are_judged_strictly():
    ok = {"rc": 0, "output": "x", "timed_out": False}
    assert finding_from_tests(ok)["passed"] is True
    assert finding_from_tests({**ok, "rc": 1})["passed"] is False
    assert finding_from_tests({**ok, "rc": None, "timed_out": True})["passed"] is False
    assert finding_from_tests({**ok, "rc": 5})["passed"] is True  # e.g. a tests/ folder with only JavaScript
    good = json.dumps({"passed": True, "tool": "flake8", "output": ""})
    assert linters_finding({**ok, "output": good})["passed"] is True
    for bad in ("", "[]", '{"passed": "yes", "tool": "t", "output": ""}', '{"passed": true}'):
        assert linters_finding({**ok, "output": bad})["passed"] is False


def test_jenkins_never_runs_pull_request_code_itself():
    with open("Jenkinsfile", encoding="utf-8") as f:
        pipeline = f.read()
    for command in ("pytest tests", "run_linters.sh", "npm ", "mvn ", "go test"):
        assert command not in pipeline
    with open("jenkins/casc/jenkins.yaml", encoding="utf-8") as f:
        assert "workflowBranchProjectFactory" not in f.read()  # would run the branch's own Jenkinsfile
