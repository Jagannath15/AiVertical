import pytest
from unittest.mock import patch, MagicMock

from scripts.chatbot_graph import build_repo_graph, _run_codegraphcontext


def test_build_repo_graph_uses_repo_specific_path(tmp_path):
    graph_dir = str(tmp_path)
    with patch("scripts.chatbot_graph._run_codegraphcontext") as mock_run:
        result = build_repo_graph("org/repo", "/some/clone/path", graph_dir)
    assert "org" in result or "repo" in result
    mock_run.assert_called_once()


def test_build_repo_graph_different_repos_get_different_paths(tmp_path):
    graph_dir = str(tmp_path)
    with patch("scripts.chatbot_graph._run_codegraphcontext"):
        path1 = build_repo_graph("org/repo1", "/clone1", graph_dir)
        path2 = build_repo_graph("org/repo2", "/clone2", graph_dir)
    assert path1 != path2


def test_run_codegraphcontext_env_does_not_leak_full_os_environ(tmp_path, monkeypatch):
    monkeypatch.setenv("CHATBOT_CLONE_TOKEN", "super-secret")
    graph_path = str(tmp_path / "g")
    with patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        _run_codegraphcontext("/repo", graph_path)
    env_arg = mock_run.call_args[1]["env"]
    assert "CHATBOT_CLONE_TOKEN" not in env_arg
    assert env_arg["HOME"] == graph_path


# --- query_repo_graph ---
# Fixtures are copied from a live `cgc analyze` run (codegraphcontext 0.6.13):
# startup chatter on stdout, the results table on stderr. The first version
# of this module captured stdout only and fed the chatter to the LLM.

import subprocess

from scripts.chatbot_graph import extract_graph_results, query_repo_graph, MAX_GRAPH_OUTPUT_CHARS

CLONE = "/app/repos/org__repo"
REAL_CALLERS_OUTPUT = f"""Resolving context...
Initializing services and database connection...
Services initialized.
No configuration file found. Using defaults.
Using database: kuzudb (source: auto-detect)

Functions that call 'chunk_contains_secret':
╭──────────────┬────────────────────────────────────╮
│ Caller Function │ Location                                         │
│ main            │ {CLONE}/scripts/ai_review.py:263      │
│ reindex_repo    │ {CLONE}/scripts/chatbot_indexer.py:88 │
╰──────────────┴───────────────────────────────────╯

Total: 2 caller(s)
"""
REAL_NO_RESULTS_OUTPUT = """Resolving context...
Initializing services and database connection...
Services initialized.
No configuration file found. Using defaults.
Using database: kuzudb (source: auto-detect)
No callers found for 'no_such_function_xyz'
"""


def _graph_dir_with(tmp_path, repo_id="org/repo"):
    (tmp_path / repo_id.replace("/", "__")).mkdir()
    return str(tmp_path)


def _proc(output, rc=0):
    return MagicMock(returncode=rc, stdout=output)


def test_extract_keeps_only_results_and_strips_clone_paths():
    text = extract_graph_results(REAL_CALLERS_OUTPUT, repo_path=CLONE)
    assert text.startswith("Functions that call 'chunk_contains_secret':")
    assert "Initializing services" not in text and "Using database" not in text
    assert "scripts/ai_review.py:263" in text
    assert "/app/repos" not in text


@pytest.mark.parametrize("output", [REAL_NO_RESULTS_OUTPUT, "Resolving context...\nServices initialized.\n", "", "some new format"])
def test_extract_returns_none_without_a_results_section(output):
    assert extract_graph_results(output) is None


@pytest.mark.parametrize("header", ["Function 'main' calls:", "Files that import 'json':",
                                    "Modules commonly imported alongside 'json':"])
def test_extract_recognises_every_query_kind_header(header):
    assert extract_graph_results(f"noise\n{header}\nrow\n").startswith(header)


def test_query_merges_stderr_runs_in_repo_home_with_separator(tmp_path, monkeypatch):
    monkeypatch.setenv("CHATBOT_CLONE_TOKEN", "super-secret")
    graph_dir = _graph_dir_with(tmp_path)
    with patch("subprocess.run", return_value=_proc(REAL_CALLERS_OUTPUT)) as m:
        out = query_repo_graph("org/repo", graph_dir, "callers", "chunk_contains_secret", repo_path=CLONE)
    assert "reindex_repo" in out and "/app/repos" not in out
    assert m.call_args[0][0] == ["cgc", "analyze", "callers", "--", "chunk_contains_secret"]
    kwargs = m.call_args[1]
    assert kwargs["stderr"] == subprocess.STDOUT
    assert kwargs["env"]["HOME"].endswith("org__repo")
    assert "CHATBOT_CLONE_TOKEN" not in kwargs["env"]


def test_query_no_results_is_none(tmp_path):
    with patch("subprocess.run", return_value=_proc(REAL_NO_RESULTS_OUTPUT)):
        assert query_repo_graph("org/repo", _graph_dir_with(tmp_path), "callers", "nope") is None


def test_query_rejects_unsafe_identifiers_before_subprocess(tmp_path):
    graph_dir = _graph_dir_with(tmp_path)
    with patch("subprocess.run") as m:
        for bad in ("--help", "$(rm -rf /)", "a b", "", "x;y", "../etc"):
            assert query_repo_graph("org/repo", graph_dir, "callers", bad) is None
    m.assert_not_called()


def test_query_rejects_unknown_kind(tmp_path):
    with patch("subprocess.run") as m:
        assert query_repo_graph("org/repo", _graph_dir_with(tmp_path), "index", "f") is None
    m.assert_not_called()


def test_query_returns_none_when_repo_never_indexed(tmp_path):
    with patch("subprocess.run") as m:
        assert query_repo_graph("org/other", str(tmp_path), "callers", "f") is None
    m.assert_not_called()


def test_query_returns_none_on_failure_or_timeout(tmp_path):
    graph_dir = _graph_dir_with(tmp_path)
    with patch("subprocess.run", return_value=_proc(REAL_CALLERS_OUTPUT, rc=1)):
        assert query_repo_graph("org/repo", graph_dir, "calls", "f") is None
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cgc", 1)):
        assert query_repo_graph("org/repo", graph_dir, "calls", "f") is None
    with patch("subprocess.run", side_effect=FileNotFoundError()):
        assert query_repo_graph("org/repo", graph_dir, "calls", "f") is None


def test_query_truncates_long_output(tmp_path):
    graph_dir = _graph_dir_with(tmp_path)
    big = "Files that import 'mod':\n" + "x" * 10000
    with patch("subprocess.run", return_value=_proc(big)):
        out = query_repo_graph("org/repo", graph_dir, "deps", "mod")
    assert len(out) <= MAX_GRAPH_OUTPUT_CHARS + 20
    assert out.endswith("[truncated]")


def test_extract_compacts_rich_table():
    text = extract_graph_results(REAL_CALLERS_OUTPUT, repo_path=CLONE)
    assert text.splitlines() == [
        "Functions that call 'chunk_contains_secret':",
        "Caller Function | Location",
        "main | scripts/ai_review.py:263",
        "reindex_repo | scripts/chatbot_indexer.py:88",
        "Total: 2 caller(s)",
    ]
