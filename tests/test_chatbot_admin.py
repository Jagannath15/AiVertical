import json
import urllib.parse
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from scripts.chatbot_admin import ADMINS_KEY, AdminBackend
from scripts.chatbot_app import create_public_app
from scripts.chatbot_store import SettingsStore
from scripts.github_app import GitHubAppError
from tests.test_chatbot_app import _services, _settings

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

PEM = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()

CONVERTED = {"id": 42, "slug": "aiv-x", "name": "AiVertical-x", "html_url": "https://github.com/apps/aiv-x",
             "owner": "alice", "owner_type": "User", "client_id": "Iv1.app", "client_secret": "app-secret",
             "pem": PEM}


class FakeAppClient:
    """Stands in for GitHubAppClient: repo -> installation, user -> permission."""
    def __init__(self, app_id, pem, repos=None, permissions=None):
        self.app_id = app_id
        self.repos = repos if repos is not None else {"org/a": 1}
        self.permissions = permissions or {}
        self.permission_calls = 0

    def installed_repos(self):
        return dict(self.repos)

    def repo_permission(self, repo_id, username, installation_id):
        self.permission_calls += 1
        return self.permissions.get(username, "none")


def make(oauth=True, converted=None, client=None, exchange_user="alice", **backend_kwargs):
    settings = _settings() if oauth else _settings(oauth_client_id="", oauth_client_secret="")
    store = SettingsStore(":memory:", settings.session_secret)
    clients = []

    def factory(app_id, pem, owner):
        c = client or FakeAppClient(app_id, pem)
        clients.append(c)
        return c

    exchange = MagicMock(return_value=exchange_user)
    convert = MagicMock(return_value=dict(converted or CONVERTED))
    backend = AdminBackend(store, settings, client_factory=factory, convert=convert, exchange=exchange,
                           **backend_kwargs)
    http = TestClient(create_public_app(settings, _services(), backend))
    return http, backend, store, exchange, convert


def unlock(http, backend):
    assert http.post("/admin/api/setup-code", json={"code": backend.setup_code}).status_code == 200


def create_app(http, backend):
    """Runs setup end to end: code, manifest, GitHub's redirect back, sign-in."""
    unlock(http, backend)
    m = http.post("/admin/api/github-app/manifest", json={"owner_type": "user", "name": "AiVertical-x"}).json()
    state = urllib.parse.parse_qs(urllib.parse.urlparse(m["action"]).query)["state"][0]
    resp = http.get(f"/admin/github-app/created?code=abc&state={state}", follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"] == "/login?next=/admin"
    return sign_in(http, "/login?next=/admin")


def sign_in(http, path="/login"):
    resp = http.get(path, follow_redirects=False)
    query = urllib.parse.parse_qs(urllib.parse.urlparse(resp.headers["location"]).query)
    resp = http.get(f"/oauth/callback?code=c&state={query['state'][0]}", follow_redirects=False)
    assert resp.status_code == 302
    return query, resp


# --- setup code ---

def test_fresh_install_needs_the_setup_code():
    http, backend, *_ = make()
    s = http.get("/admin/api/status").json()
    assert s["setup_needed"] and not s["setup_unlocked"] and s["app"] is None
    assert backend.setup_code and len(backend.setup_code) >= 12


def test_wrong_setup_code_is_refused_and_manifest_stays_locked():
    http, backend, *_ = make()
    assert http.post("/admin/api/setup-code", json={"code": "nope"}).status_code == 403
    resp = http.post("/admin/api/github-app/manifest", json={"name": "AiVertical-x"})
    assert resp.status_code == 403


def test_setup_code_unlocks_manifest():
    http, backend, *_ = make()
    unlock(http, backend)
    assert http.get("/admin/api/status").json()["setup_unlocked"] is True
    m = http.post("/admin/api/github-app/manifest", json={"owner_type": "org", "org": "acme", "name": "AiVertical-x"}).json()
    assert m["action"].startswith("https://github.com/organizations/acme/settings/apps/new?state=")
    manifest = json.loads(m["manifest"])
    assert manifest["redirect_url"] == "http://testserver/admin/github-app/created"
    assert manifest["name"] == "AiVertical-x"


@pytest.mark.parametrize("body", [{"name": "bad/name"}, {"name": "x" * 40}, {"owner_type": "org", "org": "../x", "name": "ok"},
                                  {"owner_type": "team", "name": "ok"}])
def test_manifest_rejects_bad_input(body):
    http, backend, *_ = make()
    unlock(http, backend)
    assert http.post("/admin/api/github-app/manifest", json=body).status_code == 400


# --- GitHub's redirect back ---

def test_created_with_wrong_state_or_without_unlock_stores_nothing():
    http, backend, store, _, convert = make()
    unlock(http, backend)
    http.post("/admin/api/github-app/manifest", json={"name": "AiVertical-x"})
    resp = http.get("/admin/github-app/created?code=abc&state=forged", follow_redirects=False)
    assert resp.headers["location"] == "/admin?error=state"
    convert.assert_not_called()

    other = TestClient(http.app)  # a different browser: never unlocked
    assert other.get("/admin/github-app/created?code=abc&state=x", follow_redirects=False).headers["location"] \
        == "/admin?error=state"
    assert backend.setup_needed()


def test_conversion_failure_sends_back_a_fixed_error_key():
    http, backend, store, _, convert = make()
    convert.side_effect = GitHubAppError("GitHub said <script>")
    unlock(http, backend)
    m = http.post("/admin/api/github-app/manifest", json={"name": "AiVertical-x"}).json()
    state = urllib.parse.parse_qs(urllib.parse.urlparse(m["action"]).query)["state"][0]
    resp = http.get(f"/admin/github-app/created?code=abc&state={state}", follow_redirects=False)
    assert resp.headers["location"] == "/admin?error=conversion"
    assert backend.setup_needed()


def test_full_setup_stores_the_app_signs_in_through_it_and_lands_on_admin():
    http, backend, store, exchange, convert = make(oauth=False)
    query, resp = create_app(http, backend)
    convert.assert_called_once_with("abc")
    assert query["client_id"] == ["Iv1.app"]                     # sign-in now uses the App
    exchange.assert_called_with("c", "Iv1.app", "app-secret", "http://testserver/oauth/callback")
    assert resp.headers["location"] == "/admin"
    assert store.get(ADMINS_KEY) == ["alice"]                    # first admin claimed
    s = http.get("/admin/api/status").json()
    assert s["is_admin"] and not s["setup_needed"]
    assert s["app"]["install_url"] == "https://github.com/apps/aiv-x/installations/new"
    assert s["app"]["settings_url"] == "https://github.com/settings/apps/aiv-x"
    assert "client_secret" not in json.dumps(s) and "PRIVATE KEY" not in json.dumps(s)
    assert backend.setup_code is None
    assert http.post("/admin/api/setup-code", json={"code": "anything"}).status_code == 409


def test_app_secrets_are_stored_encrypted_and_public_fields_are_not():
    http, backend, store, *_ = make()
    create_app(http, backend)
    rows = dict(store._db.execute("SELECT key, value FROM settings").fetchall())
    assert "app-secret" not in rows["github_app.secrets"] and "PRIVATE KEY" not in rows["github_app.secrets"]
    assert json.loads(rows["github_app"])["slug"] == "aiv-x"


# --- sign-in ---

def test_login_without_app_or_oauth_app_explains_instead_of_redirecting():
    http, *_ = make(oauth=False)
    resp = http.get("/login", follow_redirects=False)
    assert resp.status_code == 503 and "/admin" in resp.json()["detail"]


def test_login_prefers_the_env_oauth_app_which_every_account_can_use():
    http, backend, *_ = make()
    assert sign_in(http)[0]["client_id"] == ["cid"]
    query, _ = create_app(http, backend)
    assert query["client_id"] == ["cid"]
    assert backend.is_admin("alice")


@pytest.mark.parametrize("oauth,public,state", [(True, False, "ok"), (False, True, "ok"), (False, False, "warn")])
def test_health_warns_when_only_the_owner_can_sign_in(monkeypatch, oauth, public, state):
    http, backend, *_ = make(oauth=oauth)
    create_app(http, backend)
    monkeypatch.setattr("scripts.chatbot_admin.is_public", lambda slug: public)
    assert backend._check_sign_in()[0] == state


@pytest.mark.parametrize("nxt,landing", [("/admin", "/admin"), ("https://evil.example", "/"), ("//evil", "/")])
def test_login_next_is_limited_to_known_pages(nxt, landing):
    http, *_ = make()
    _, resp = sign_in(http, "/login?next=" + urllib.parse.quote(nxt, safe=""))
    assert resp.headers["location"] == landing


def test_plain_sign_in_does_not_claim_admin():
    # Signing in without having unlocked setup must never make you admin.
    http, backend, store, exchange, _ = make()
    create_app(http, backend)
    store.delete(ADMINS_KEY)
    exchange.return_value = "mallory"
    sign_in(TestClient(http.app))  # a browser that never entered the setup code
    assert store.get(ADMINS_KEY) is None


# --- who is admin ---

def test_app_owner_and_repo_admins_are_admins_others_are_not():
    client = FakeAppClient(42, "pem", repos={"org/a": 1, "org/b": 2}, permissions={"bob": "admin", "carol": "write"})
    http, backend, store, *_ = make(client=client)
    create_app(http, backend)
    store.delete(ADMINS_KEY)
    assert backend.is_admin("alice")       # owns the user-owned App
    assert backend.is_admin("bob")         # admin on an installed repo
    assert not backend.is_admin("carol")   # write is not enough
    assert not backend.is_admin("dave")
    assert not backend.is_admin("../x")


def test_admin_answer_is_cached():
    client = FakeAppClient(42, "pem", permissions={"bob": "admin"})
    http, backend, *_ = make(client=client)
    create_app(http, backend)
    backend.is_admin("bob")
    backend.is_admin("bob")
    assert client.permission_calls == 1


def test_non_admin_sees_no_app_details():
    http, backend, store, exchange, _ = make()
    create_app(http, backend)
    stranger = TestClient(http.app)
    exchange.return_value = "dave"
    sign_in(stranger)
    s = stranger.get("/admin/api/status").json()
    assert s["user"] == "dave" and s["is_admin"] is False and s["app"] is None


def test_admin_page_is_served_and_installed_redirect_goes_back():
    http, *_ = make()
    assert http.get("/admin").status_code == 200
    resp = http.get("/admin/github-app/installed?installation_id=1&setup_action=install", follow_redirects=False)
    assert resp.headers["location"] == "/admin?installed=1"


# --- repositories and Jenkins sync ---

class FakeSync:
    def __init__(self, result=None, error=None):
        self.payloads = []
        self.result = result or {"credentials": [], "created": [], "updated": [], "deleted": [], "errors": []}
        self.error = error

    def __call__(self, jenkins, payload):
        self.payloads.append(payload)
        if self.error:
            raise self.error
        return self.result


def admin_with_repos(sync=None, jenkins=object(), permissions=None):
    client = FakeAppClient(42, "pem", repos={"acme/web": 1, "acme/api": 1, "bob/tool": 2},
                           permissions=permissions or {})
    sync = sync or FakeSync()
    http, backend, store, exchange, _ = make(client=client, jenkins=jenkins, jenkins_sync=sync,
                                             jenkins_public_url="http://ci.example:8081/")
    create_app(http, backend)
    return http, backend, store, exchange, sync


def test_repos_lists_installed_repos_off_by_default():
    http, *_ = admin_with_repos()
    data = http.get("/admin/api/repos").json()
    assert [r["id"] for r in data["repos"]] == ["acme/api", "acme/web", "bob/tool"]
    assert not any(r["review"] for r in data["repos"])
    assert data["last_sync"] is None


def test_saving_turns_review_on_and_syncs_jenkins():
    http, backend, store, _, sync = admin_with_repos()
    data = http.post("/admin/api/repos", json={"repos": {"acme/web": {"review": True}, "bob/tool": {"review": True}}}).json()
    payload = sync.payloads[-1]
    assert [j["repo"] for j in payload["jobs"]] == ["acme/web", "bob/tool"]
    assert payload["app"]["owners"] == ["acme", "bob"] and payload["app"]["id"] == "42"
    assert payload["reindex_secret"] == "reindex-secret"
    web = next(r for r in data["repos"] if r["id"] == "acme/web")
    assert web["review"] and web["job_url"] == "http://ci.example:8081/job/acme_web/"
    assert data["last_sync"]["ok"] is True

    # Turning one off removes it from the next sync (Jenkins then deletes its job).
    http.post("/admin/api/repos", json={"repos": {"acme/web": {"review": False}}})
    assert [j["repo"] for j in sync.payloads[-1]["jobs"]] == ["bob/tool"]


def test_saving_a_repo_the_app_is_not_installed_on_is_refused():
    http, backend, store, _, sync = admin_with_repos()
    resp = http.post("/admin/api/repos", json={"repos": {"evil/repo": {"review": True}}})
    assert resp.status_code == 400 and not sync.payloads


def test_repo_uninstalled_on_github_drops_out_of_the_sync():
    http, backend, store, _, sync = admin_with_repos()
    http.post("/admin/api/repos", json={"repos": {"acme/web": {"review": True}, "bob/tool": {"review": True}}})
    del backend.client().repos["bob/tool"]
    http.post("/admin/api/sync")
    assert [j["repo"] for j in sync.payloads[-1]["jobs"]] == ["acme/web"]


def test_sync_errors_are_reported_not_raised():
    sync = FakeSync(result={"credentials": [], "created": [], "updated": [], "deleted": [],
                            "errors": ["managed pipeline 'aivertical-pr-review' is missing"]})
    http, *_ = admin_with_repos(sync=sync)
    data = http.post("/admin/api/repos", json={"repos": {"acme/web": {"review": True}}}).json()
    assert data["last_sync"]["ok"] is False and "missing" in data["last_sync"]["message"]

    http2, *_ = admin_with_repos(sync=FakeSync(error=ConnectionRefusedError("down")))
    data = http2.post("/admin/api/sync").json()
    assert data["last_sync"] == {"ok": False, "message": "Couldn't reach Jenkins: ConnectionRefusedError",
                                 "at": data["last_sync"]["at"]}


def test_without_jenkins_password_sync_explains_what_to_set():
    http, *_ = admin_with_repos(jenkins=None)
    data = http.post("/admin/api/sync").json()
    assert data["last_sync"]["ok"] is False and "JENKINS_ADMIN_PASSWORD" in data["last_sync"]["message"]


def test_repo_routes_are_admin_only():
    http, backend, store, exchange, sync = admin_with_repos()
    stranger = TestClient(http.app)
    assert stranger.get("/admin/api/repos").status_code == 401
    exchange.return_value = "dave"
    sign_in(stranger)
    assert stranger.get("/admin/api/repos").status_code == 403
    assert stranger.post("/admin/api/repos", json={"repos": {"acme/web": {"review": True}}}).status_code == 403
    assert stranger.post("/admin/api/sync").status_code == 403
    assert not sync.payloads


# --- chatbot switch ---

def save(http, repos):
    return http.post("/admin/api/repos", json={"repos": repos})


def test_chat_switch_queues_indexing_and_removal_without_touching_jenkins():
    http, backend, store, _, sync = admin_with_repos()
    backend.index_jobs = jobs = MagicMock()
    jobs.status.return_value = {"state": "queued"}
    data = save(http, {"acme/web": {"chat": True}}).json()
    web = next(r for r in data["repos"] if r["id"] == "acme/web")
    assert web["chat"] and not web["review"] and web["index"] == {"state": "queued"}
    jobs.enqueue.assert_called_once_with("acme/web")
    assert backend.chat_repos() == {"acme/web"} and not sync.payloads

    save(http, {"acme/web": {"chat": False}})
    jobs.discard.assert_called_once_with("acme/web")
    assert backend.chat_repos() == set()


def test_changing_one_switch_leaves_the_other_alone():
    http, backend, store, _, sync = admin_with_repos()
    save(http, {"acme/web": {"review": True}})
    save(http, {"acme/web": {"chat": True}})
    assert backend.repo_settings()["acme/web"] == {"review": True, "chat": True}
    assert len(sync.payloads) == 1


def test_failed_jenkins_sync_is_retried_by_the_next_save():
    http, backend, store, _, sync = admin_with_repos(sync=FakeSync(error=ConnectionError("down")))
    save(http, {"acme/web": {"review": True}})
    save(http, {"acme/web": {"chat": True}})
    assert len(sync.payloads) == 2


def test_repos_from_env_are_shown_as_on_and_locked():
    client = FakeAppClient(42, "pem", repos={"org/a": 1, "acme/web": 1})
    http, backend, *_ = make(client=client)
    create_app(http, backend)
    data = http.get("/admin/api/repos").json()
    by_id = {r["id"]: r for r in data["repos"]}
    assert by_id["org/a"]["chat"] and by_id["org/a"]["chat_locked"]
    assert not by_id["acme/web"]["chat"] and not by_id["acme/web"]["chat_locked"]
    assert data["env_repos"] == ["org/b"]  # in REPOS, App not installed there


def test_index_status_is_admin_only():
    http, *_ = admin_with_repos()
    assert http.get("/admin/api/index-status").status_code == 200
    assert TestClient(http.app).get("/admin/api/index-status").status_code == 401


# --- AI model ---

GROQ = {"base_url": "https://api.groq.com/openai/v1/", "model": "m1", "api_key": "k-groq", "allow_cloud": True}


def test_ai_settings_start_from_env_and_never_show_the_key():
    http, backend, store, _, sync = admin_with_repos()
    view = http.get("/admin/api/llm").json()
    assert view == {"base_url": "http://localhost:11434/v1", "model": "m", "allow_cloud": False,
                    "has_key": False, "source": "env"}
    resp = http.post("/admin/api/llm", json=GROQ)
    assert resp.json()["llm"] == {"base_url": "https://api.groq.com/openai/v1", "model": "m1", "allow_cloud": True,
                                  "has_key": True, "source": "page"}
    assert "k-groq" not in resp.text
    assert b"k-groq" not in "".join(store._db.iterdump()).encode()
    assert backend.llm_config()["api_key"] == "k-groq"
    assert sync.payloads[-1]["llm"]["api_key"] == "k-groq"


def test_saved_key_is_kept_for_the_same_server_only():
    http, backend, *_ = admin_with_repos()
    http.post("/admin/api/llm", json=GROQ)
    same = http.post("/admin/api/llm", json={**GROQ, "model": "m2", "api_key": ""})
    assert same.status_code == 200 and backend.llm_config()["api_key"] == "k-groq"
    for url in ("https://evil.example/v1", "https://api.groq.com:8443/openai/v1", "https://api.groq.com.evil.example/v1"):
        for path in ("/admin/api/llm", "/admin/api/llm/test"):
            resp = http.post(path, json={**GROQ, "base_url": url, "api_key": ""})
            assert resp.status_code == 400 and "API key" in resp.json()["detail"]
    http.post("/admin/api/llm", json={"base_url": "http://ollama:11434/v1", "model": "q"})
    assert backend.llm_config()["api_key"] == ""


@pytest.mark.parametrize("change", [
    {"allow_cloud": False}, {"base_url": "http://api.groq.com/v1"}, {"base_url": "file:///etc/passwd"},
    {"base_url": "https://user:pw@api.groq.com/v1"}, {"base_url": "https://api.groq.com/v1?x=1"},
    {"base_url": "http://169.254.169.254/v1"}, {"base_url": "https://x:99999/v1"}, {"base_url": ""},
    {"model": ""}, {"model": "a b"}, {"api_key": "a\nb"}, {"api_key": ""}])
def test_bad_ai_settings_are_refused_and_not_saved(change):
    http, backend, *_ = admin_with_repos()
    assert http.post("/admin/api/llm", json={**GROQ, **change}).status_code == 400
    assert backend.llm_view()["source"] == "env"


def test_ai_settings_survive_a_failed_jenkins_sync():
    http, backend, *_ = admin_with_repos(sync=FakeSync(error=OSError("down")))
    resp = http.post("/admin/api/llm", json=GROQ).json()
    assert resp["llm"]["source"] == "page" and resp["last_sync"]["ok"] is False


def test_chat_uses_the_saved_ai_settings():
    http, backend, *_ = admin_with_repos()
    http.post("/admin/api/llm", json=GROQ)
    seen = []
    svc = _services()
    svc.llm = lambda messages, base_url, model, key: seen.append((base_url, model, key)) or "hi"
    chat = TestClient(create_public_app(backend._settings, svc, backend))
    chat.cookies = http.cookies
    chat.post("/api/ask", json={"repo_id": "org/a", "question": "q", "mode": "explain"})
    assert seen == [("https://api.groq.com/openai/v1", "m1", "k-groq")]


# --- health ---

def test_health_reports_each_part_and_hides_raw_errors(monkeypatch):
    jenkins = MagicMock()
    jenkins.count_jobs.side_effect = OSError("secret detail")
    http, backend, *_ = admin_with_repos(jenkins=jenkins)
    backend.count_collections = lambda: 1
    monkeypatch.setattr("scripts.chatbot_llm.check", lambda config: ("warn", "no model"))
    resp = http.get("/admin/api/health")
    states = {c["name"]: c["state"] for c in resp.json()["checks"]}
    assert states == {"GitHub App": "ok", "Sign-in": "ok", "Jenkins": "error", "AI model": "warn", "Search database": "ok",
                      "Chatbot index": "ok"}
    assert "secret detail" not in resp.text


def test_ai_and_health_routes_are_admin_only():
    http, backend, _, exchange, _ = admin_with_repos()
    exchange.return_value = "mallory"
    stranger = TestClient(http.app)
    for expected in (401, 403):
        assert stranger.get("/admin/api/llm").status_code == expected
        assert stranger.get("/admin/api/health").status_code == expected
        assert stranger.post("/admin/api/llm", json=GROQ).status_code == expected
        assert stranger.post("/admin/api/llm/test", json=GROQ).status_code == expected
        sign_in(stranger)
