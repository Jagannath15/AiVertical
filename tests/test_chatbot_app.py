import urllib.parse
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from scripts.chatbot_app import Services, Settings, create_internal_app, create_public_app


def _settings(**over):
    base = dict(
        repos=["Org/A", "org/b"],
        oauth_client_id="cid",
        oauth_client_secret="csecret",
        public_url="http://testserver",
        session_secret="s" * 32,
        reindex_secret="reindex-secret",
        llm_config={"base_url": "http://localhost:11434/v1", "model": "m", "api_key": "", "allow_cloud": False},
    )
    base.update(over)
    return Settings(**base)


def _services(**over):
    base = dict(
        allowed_repos=MagicMock(return_value={"org/a"}),
        invalidate_permissions=MagicMock(),
        exchange_code=MagicMock(return_value="alice"),
        embed_question=MagicMock(return_value=[0.1, 0.2]),
        search=MagicMock(return_value=[{"file_path": "x.py", "chunk_text": "code", "score": 0.9}]),
        graph_query=MagicMock(return_value="graph table"),
        reindex=MagicMock(return_value={"files_indexed": 1}),
        llm=MagicMock(return_value="the answer"),
    )
    base.update(over)
    return Services(**base)


def _login(client):
    resp = client.get("/login", follow_redirects=False)
    state = urllib.parse.parse_qs(urllib.parse.urlparse(resp.headers["location"]).query)["state"][0]
    resp = client.get(f"/oauth/callback?code=c&state={state}", follow_redirects=False)
    assert resp.status_code == 302
    return client


@pytest.fixture
def svc():
    return _services()


@pytest.fixture
def client(svc):
    return TestClient(create_public_app(_settings(), svc))


# --- OAuth flow ---

def test_login_redirects_to_github_with_state(client):
    resp = client.get("/login", follow_redirects=False)
    assert resp.status_code == 302
    loc = urllib.parse.urlparse(resp.headers["location"])
    assert loc.netloc == "github.com"
    q = urllib.parse.parse_qs(loc.query)
    assert q["redirect_uri"] == ["http://testserver/oauth/callback"]
    assert q["state"][0]


def test_callback_rejects_missing_or_wrong_state_without_exchange(client, svc):
    assert client.get("/oauth/callback?code=c&state=x").status_code == 400
    client.get("/login", follow_redirects=False)
    assert client.get("/oauth/callback?code=c&state=wrong").status_code == 400
    svc.exchange_code.assert_not_called()


def test_callback_state_is_single_use(client, svc):
    resp = client.get("/login", follow_redirects=False)
    state = urllib.parse.parse_qs(urllib.parse.urlparse(resp.headers["location"]).query)["state"][0]
    assert client.get(f"/oauth/callback?code=c&state={state}", follow_redirects=False).status_code == 302
    assert client.get(f"/oauth/callback?code=c&state={state}", follow_redirects=False).status_code == 400


def test_callback_failed_exchange_does_not_log_in(svc):
    svc.exchange_code.return_value = None
    client = TestClient(create_public_app(_settings(), svc))
    resp = client.get("/login", follow_redirects=False)
    state = urllib.parse.parse_qs(urllib.parse.urlparse(resp.headers["location"]).query)["state"][0]
    assert client.get(f"/oauth/callback?code=c&state={state}").status_code == 401
    assert client.get("/api/me").status_code == 401


def test_login_invalidates_permission_cache(client, svc):
    _login(client)
    svc.invalidate_permissions.assert_called_once_with("alice")


def test_logout_clears_session(client):
    _login(client)
    assert client.get("/api/me").status_code == 200
    assert client.post("/logout").status_code == 204
    assert client.get("/api/me").status_code == 401


# --- /api/me ---

def test_me_requires_login(client):
    assert client.get("/api/me").status_code == 401


def test_me_lists_intersection_of_configured_and_allowed(svc):
    svc.allowed_repos.return_value = {"org/a", "org/not-configured"}
    client = _login(TestClient(create_public_app(_settings(), svc)))
    assert client.get("/api/me").json() == {"user": "alice", "repos": ["org/a"]}


# --- /api/ask ---

def _ask(client, **body):
    payload = {"repo_id": "org/a", "question": "how does it work?", "mode": "explain"}
    payload.update(body)
    return client.post("/api/ask", json=payload)


def test_ask_requires_login(client, svc):
    assert _ask(client).status_code == 401
    svc.search.assert_not_called()


def test_ask_forbidden_for_repo_user_cannot_access(client, svc):
    _login(client)
    assert _ask(client, repo_id="org/b").status_code == 403
    svc.embed_question.assert_not_called()
    svc.search.assert_not_called()
    svc.graph_query.assert_not_called()


def test_ask_forbidden_for_repo_not_in_REPOS_even_if_github_allows(svc):
    svc.allowed_repos.return_value = {"org/a", "evil/x"}
    client = _login(TestClient(create_public_app(_settings(), svc)))
    assert _ask(client, repo_id="evil/x").status_code == 403
    svc.search.assert_not_called()


def test_ask_repo_id_is_case_insensitive(client, svc):
    _login(client)
    assert _ask(client, repo_id="ORG/A").status_code == 200
    assert svc.search.call_args[0][0] == "org/a"


def test_ask_returns_answer_and_sources(client, svc):
    _login(client)
    data = _ask(client).json()
    assert data["ok"] is True
    assert data["answer"] == "the answer"
    assert data["sources"] == ["x.py"]
    assert data["used_graph"] is False
    svc.graph_query.assert_not_called()


def test_ask_structural_question_queries_graph_of_same_repo(client, svc):
    _login(client)
    data = _ask(client, question="who calls process_data?").json()
    svc.graph_query.assert_called_once_with("org/a", "callers", "process_data")
    assert data["used_graph"] is True


def test_ask_rejects_empty_or_huge_question(client, svc):
    _login(client)
    assert _ask(client, question="   ").status_code == 400
    assert _ask(client, question="x" * 5000).status_code == 400
    svc.search.assert_not_called()


def test_ask_search_failure_is_503(client, svc):
    svc.search.side_effect = RuntimeError("qdrant down")
    _login(client)
    assert _ask(client).status_code == 503


def test_ask_tampered_session_cookie_is_rejected(client):
    client.cookies.set("chatbot_session", "eyJ1c2VyIjogImFsaWNlIn0=.forged.sig")
    assert client.get("/api/me").status_code == 401


def test_internal_route_not_on_public_app(client):
    resp = client.post("/internal/reindex/org/a", headers={"X-Reindex-Secret": "reindex-secret"})
    assert resp.status_code in (404, 405)


# --- internal reindex app ---

def _internal(svc, **settings_over):
    return TestClient(create_internal_app(_settings(**settings_over), svc))


def test_reindex_accepts_valid_secret_and_runs_in_background(svc):
    resp = _internal(svc).post("/internal/reindex/Org/A", headers={"X-Reindex-Secret": "reindex-secret"})
    assert resp.status_code == 202
    svc.reindex.assert_called_once_with("org/a")


@pytest.mark.parametrize("headers", [{}, {"X-Reindex-Secret": "wrong"}, {"X-Reindex-Secret": ""}])
def test_reindex_rejects_bad_secret(svc, headers):
    assert _internal(svc).post("/internal/reindex/org/a", headers=headers).status_code == 401
    svc.reindex.assert_not_called()


def test_reindex_disabled_when_secret_unset(svc):
    resp = _internal(svc, reindex_secret="").post("/internal/reindex/org/a", headers={"X-Reindex-Secret": ""})
    assert resp.status_code == 503
    svc.reindex.assert_not_called()


def test_reindex_rejects_unconfigured_repo(svc):
    resp = _internal(svc).post("/internal/reindex/other/repo", headers={"X-Reindex-Secret": "reindex-secret"})
    assert resp.status_code == 404
    svc.reindex.assert_not_called()


def test_reindex_failure_does_not_crash_endpoint(svc):
    svc.reindex.side_effect = RuntimeError("clone failed")
    resp = _internal(svc).post("/internal/reindex/org/a", headers={"X-Reindex-Secret": "reindex-secret"})
    assert resp.status_code == 202


# --- /api/ask/stream ---

import json as _json


def _stream(client, **body):
    payload = {"repo_id": "org/a", "question": "how does it work?", "mode": "explain"}
    payload.update(body)
    return client.post("/api/ask/stream", json=payload)


def _events(resp):
    return [_json.loads(line) for line in resp.text.splitlines() if line]


def test_stream_returns_ndjson_events(svc):
    svc.llm_stream = MagicMock(return_value=iter(["Hello ", "world"]))
    client = _login(TestClient(create_public_app(_settings(), svc)))
    resp = _stream(client, question="who calls process_data?")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    events = _events(resp)
    assert events[0] == {"type": "meta", "sources": ["x.py"], "repo_id": "org/a", "used_graph": True}
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Hello world"
    assert events[-1] == {"type": "done", "ok": True, "truncated": False}


def test_stream_requires_login_with_real_status(client, svc):
    assert _stream(client).status_code == 401
    svc.search.assert_not_called()


def test_stream_forbidden_repo_fails_before_streaming(client, svc):
    svc.llm_stream = MagicMock()
    _login(client)
    resp = _stream(client, repo_id="org/b")
    assert resp.status_code == 403
    svc.search.assert_not_called()
    svc.llm_stream.assert_not_called()


def test_stream_bad_question_and_search_failure(client, svc):
    _login(client)
    assert _stream(client, question="").status_code == 400
    svc.search.side_effect = RuntimeError("down")
    assert _stream(client).status_code == 503


def test_healthz_needs_no_login_and_reveals_nothing(client, svc):
    resp = client.get("/healthz")
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    svc.allowed_repos.assert_not_called()


def test_repo_switched_on_and_off_while_running():
    repos = {"org/a"}
    svc = _services(allowed_repos=MagicMock(return_value={"org/a", "new/repo"}), configured_repos=lambda: repos)
    c = _login(TestClient(create_public_app(_settings(), svc)))
    ask = {"repo_id": "new/repo", "question": "what is this?"}
    assert c.post("/api/ask", json=ask).status_code == 403
    repos.add("new/repo")
    assert c.get("/api/me").json()["repos"] == ["new/repo", "org/a"]
    assert c.post("/api/ask", json=ask).status_code == 200
    repos.remove("new/repo")
    assert c.post("/api/ask", json=ask).status_code == 403


# --- repo map and shared page files ---

def test_file_list_needs_login_and_access_to_that_repo():
    svc = _services(repo_files=MagicMock(return_value={"files": [["a.py", 3]], "total": 1}))
    client = TestClient(create_public_app(_settings(), svc))
    assert client.get("/api/files?repo_id=org/a").status_code == 401
    _login(client)
    assert client.get("/api/files?repo_id=org/b").status_code == 403
    svc.repo_files.assert_not_called()
    assert client.get("/api/files?repo_id=Org/A").json() == {"files": [["a.py", 3]], "total": 1}


def test_only_known_static_files_are_served():
    client = TestClient(create_public_app(_settings(), _services()))
    for name in ("theme.css", "city.js"):
        resp = client.get(f"/static/{name}")
        assert resp.status_code == 200 and resp.headers["cache-control"] == "no-cache"
    for name in ("admin.html", "..%2F..%2FDockerfile", "nope.js"):
        assert client.get(f"/static/{name}").status_code == 404


def test_list_files_reads_the_commit_and_skips_symlinks(tmp_path):
    import subprocess

    from scripts.chatbot_clone import list_files

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True)

    assert list_files(str(tmp_path)) == {"files": [], "total": 0}
    git("init", "-q")
    (tmp_path / "a b.py").write_bytes(b"12345")
    (tmp_path / "small.txt").write_bytes(b"1")
    git("add", ".")
    blob = subprocess.run(["git", "-C", str(tmp_path), "hash-object", "-w", "--stdin"], input=b"/etc/passwd",
                          capture_output=True, check=True).stdout.decode().strip()
    git("update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    git("commit", "-q", "-m", "x")
    assert list_files(str(tmp_path)) == {"files": [["a b.py", 5], ["small.txt", 1]], "total": 2}
    assert list_files(str(tmp_path), limit=1) == {"files": [["a b.py", 5]], "total": 2}
