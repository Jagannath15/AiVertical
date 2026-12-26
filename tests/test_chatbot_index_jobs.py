import os
import subprocess
from unittest.mock import MagicMock

import pytest

from scripts.chatbot_clone import clone_or_pull, head_commit
from scripts.chatbot_index_jobs import IndexJobs
from scripts.chatbot_indexer import _is_reviewable, remove_repo
from scripts.github_app import GitHubAppError


def make(reindex=None, enabled=None, **kw):
    on = enabled if enabled is not None else {"a/x", "b/y"}
    removed, sleeps = [], []
    jobs = IndexJobs(reindex or (lambda r: {"files_indexed": 3, "commit": "c1"}), removed.append,
                     lambda r: r in on, sleep=sleeps.append, clock=lambda: 100.0, **kw)
    return jobs, on, removed, sleeps


def drain(jobs):
    while jobs.run_next():
        pass


def test_indexes_each_repo_once_even_if_queued_twice():
    seen = []
    jobs, *_ = make(lambda r: seen.append(r) or {"files_indexed": 3, "commit": "c1"})
    for r in ("a/x", "a/x", "b/y"):
        jobs.enqueue(r)
    assert jobs.status("a/x") == {"state": "queued"}
    drain(jobs)
    assert seen == ["a/x", "b/y"]
    assert jobs.status("a/x") == {"state": "ready", "files": 3, "commit": "c1", "at": 100.0}


def test_retries_with_backoff_then_succeeds():
    calls = []

    def flaky(repo):
        calls.append(repo)
        if len(calls) < 3:
            raise ConnectionError("qdrant not ready")
        return {"files_indexed": 2}

    jobs, _, _, sleeps = make(flaky)
    jobs.enqueue("a/x")
    drain(jobs)
    assert sleeps == [5, 10] and jobs.status("a/x")["state"] == "ready"


def test_gives_up_on_one_repo_but_continues():
    def reindex(repo):
        if repo == "a/x":
            raise RuntimeError("clone failed")
        return {"files_indexed": 1}

    jobs, _, _, sleeps = make(reindex, attempts=3)
    jobs.enqueue("a/x")
    jobs.enqueue("b/y")
    drain(jobs)
    assert jobs.status("a/x") == {"state": "failed", "error": "RuntimeError", "at": 100.0}
    assert jobs.status("b/y")["state"] == "ready" and len(sleeps) == 2


def test_missing_installation_is_not_retried():
    jobs, _, _, sleeps = make(MagicMock(side_effect=GitHubAppError("not installed")))
    jobs.enqueue("a/x")
    drain(jobs)
    assert not sleeps and jobs.status("a/x")["state"] == "failed"


def test_repo_switched_off_before_its_turn_is_not_indexed():
    reindex = MagicMock()
    jobs, on, removed, _ = make(reindex)
    jobs.enqueue("a/x")
    on.remove("a/x")
    jobs.discard("a/x")
    drain(jobs)
    reindex.assert_not_called()
    assert removed == ["a/x"] and jobs.status("a/x") is None


def test_repo_switched_back_on_keeps_its_index():
    jobs, _, removed, _ = make()
    jobs.discard("a/x")
    jobs.enqueue("a/x")
    drain(jobs)
    assert removed == [] and jobs.status("a/x")["state"] == "ready"


def test_new_commits_queue_only_the_changed_repos():
    jobs, *_ = make()
    jobs.enqueue("a/x")
    drain(jobs)  # indexed at c1
    latest = {"a/x": "c1", "b/y": "c9"}
    assert jobs.queue_changed({"a/x", "b/y"}, latest.get, lambda r: "c9") == []
    latest["a/x"] = "c2"
    assert jobs.queue_changed({"a/x", "b/y"}, latest.get, lambda r: "c9") == ["a/x"]
    assert jobs.queue_changed({"a/x"}, latest.get, lambda r: None) == []  # already queued


def test_commit_check_failure_skips_only_that_repo():
    def latest(repo):
        if repo == "a/x":
            raise ConnectionError("GitHub down")
        return "new"

    jobs, *_ = make()
    assert jobs.queue_changed({"a/x", "b/y"}, latest, lambda r: "old") == ["b/y"]


def test_remove_repo_deletes_vectors_graph_and_clone_of_that_repo_only(tmp_path):
    clone, graphs = tmp_path / "a__x", tmp_path / "graphs"
    for d in (clone, graphs / "a__x", graphs / "b__y"):
        d.mkdir(parents=True)
        (d / "f").write_text("x")
    client = MagicMock()
    client.collection_exists.return_value = True
    remove_repo("a/x", str(clone), str(graphs), client)
    client.delete_collection.assert_called_once_with("repo__a__x")
    assert not clone.exists() and not (graphs / "a__x").exists() and (graphs / "b__y" / "f").exists()


def test_mobile_and_react_sources_are_indexed():
    for name in ("main.dart", "App.tsx", "App.jsx", "Main.kt", "App.swift", "lib.rs"):
        assert _is_reviewable(name)
    assert not _is_reviewable("google-services.json")


def test_head_commit(tmp_path):
    assert head_commit(str(tmp_path / "missing")) is None
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert head_commit(str(tmp_path)) is None  # no commits yet
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
    assert len(head_commit(str(tmp_path))) == 40


@pytest.mark.skipif(os.name == "nt", reason="runs the POSIX askpass script")
def test_git_gets_the_app_username_and_the_token_as_password(tmp_path, monkeypatch):
    answers = {}

    def fake_run(cmd, env=None, **kw):
        for prompt in ("Username for 'https://github.com': ", "Password for 'https://x@github.com': "):
            answers[prompt.split()[0]] = os.popen(
                f"CHATBOT_GIT_TOKEN={env['CHATBOT_GIT_TOKEN']} sh {env['GIT_ASKPASS']} \"{prompt}\"").read().strip()

    monkeypatch.setattr("scripts.chatbot_clone.subprocess.run", fake_run)
    clone_or_pull("a/x", str(tmp_path / "c"), "tok")
    assert answers == {"Username": "x-access-token", "Password": "tok"}
