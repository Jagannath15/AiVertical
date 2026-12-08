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

import subprocess

from scripts.chatbot_graph import query_repo_graph, MAX_GRAPH_OUTPUT_CHARS


def _graph_dir_with(tmp_path, repo_id="org/repo"):
    (tmp_path / repo_id.replace("/", "__")).mkdir()
    return str(tmp_path)


def test_query_runs_cgc_in_repo_home_with_separator(tmp_path, monkeypatch):
    monkeypatch.setenv("CHATBOT_CLONE_TOKEN", "super-secret")
    graph_dir = _graph_dir_with(tmp_path)
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="table")) as m:
        assert query_repo_graph("org/repo", graph_dir, "callers", "process_data") == "table"
    cmd = m.call_args[0][0]
    assert cmd == ["cgc", "analyze", "callers", "--", "process_data"]
    env = m.call_args[1]["env"]
    assert env["HOME"].endswith("org__repo")
    assert "CHATBOT_CLONE_TOKEN" not in env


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
    with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="x")):
        assert query_repo_graph("org/repo", graph_dir, "calls", "f") is None
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cgc", 1)):
        assert query_repo_graph("org/repo", graph_dir, "calls", "f") is None
    with patch("subprocess.run", side_effect=FileNotFoundError()):
        assert query_repo_graph("org/repo", graph_dir, "calls", "f") is None


def test_query_truncates_long_output(tmp_path):
    graph_dir = _graph_dir_with(tmp_path)
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="x" * 10000)):
        out = query_repo_graph("org/repo", graph_dir, "deps", "mod")
    assert len(out) <= MAX_GRAPH_OUTPUT_CHARS + 20
    assert out.endswith("[truncated]")
