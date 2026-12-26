import pytest

from scripts.chatbot_server import load_settings

ENV = {
    "REPOS": "Org/A, org/b",
    "CHATBOT_CLONE_TOKEN": "pat",
    "GITHUB_OAUTH_CLIENT_ID": "cid",
    "GITHUB_OAUTH_CLIENT_SECRET": "cs",
    "CHATBOT_PUBLIC_URL": "https://bot.example.com/",
    "CHATBOT_SESSION_SECRET": "x" * 32,
    "LLM_BASE_URL": "https://api.openai.com/v1",
    "LLM_MODEL": "gpt",
}


def test_load_settings_parses_and_normalizes():
    s = load_settings(ENV)
    assert s.repos == ["org/a", "org/b"]
    assert s.redirect_uri == "https://bot.example.com/oauth/callback"
    assert s.llm_config["allow_cloud"] is False
    assert s.reindex_secret == ""


@pytest.mark.parametrize("key", ["CHATBOT_CLONE_TOKEN", "CHATBOT_SESSION_SECRET"])
def test_load_settings_refuses_to_start_without_required(key):
    env = dict(ENV)
    env[key] = ""
    with pytest.raises(SystemExit):
        load_settings(env)


def test_load_settings_oauth_app_is_optional():
    # The admin page's GitHub App takes over sign-in, so a fresh install
    # starts without the OAuth App variables.
    env = {k: v for k, v in ENV.items() if not k.startswith("GITHUB_OAUTH_")}
    s = load_settings(env)
    assert s.oauth_client_id == "" and s.oauth_client_secret == ""


def test_build_admin_logs_a_setup_code_on_a_fresh_install(tmp_path, caplog):
    from scripts.chatbot_server import build_admin
    settings = load_settings(ENV)
    with caplog.at_level("WARNING"):
        admin = build_admin(settings, env={"CHATBOT_DATA_DIR": str(tmp_path)})
    assert admin.setup_code and admin.setup_code in caplog.text
    assert (tmp_path / "settings.db").exists()


def test_load_settings_rejects_short_session_secret():
    with pytest.raises(SystemExit):
        load_settings(dict(ENV, CHATBOT_SESSION_SECRET="short"))


def test_load_settings_rejects_invalid_repo_id():
    with pytest.raises(ValueError):
        load_settings(dict(ENV, REPOS="org/../x"))


def test_repos_and_clone_token_are_optional_together():
    assert load_settings(dict(ENV, REPOS="", CHATBOT_CLONE_TOKEN="")).repos == []


# --- build_services: App repos next to REPOS ---

class FakeAdmin:
    def __init__(self, repos, permission="read"):
        self.repos, self.permission, self.index_jobs = set(repos), permission, None
        self.cloned = []

    def chat_repos(self):
        return set(self.repos)

    def client(self):
        return self

    def installation_for(self, repo_id):
        return 7

    def clone_token(self, repo_id):
        self.cloned.append(repo_id)
        return "app-token"

    def repo_permission(self, repo_id, username, installation_id):
        if isinstance(self.permission, Exception):
            raise self.permission
        return self.permission


@pytest.fixture
def built(monkeypatch, tmp_path):
    import scripts.chatbot_index_jobs as index_jobs
    import scripts.chatbot_indexer as indexer
    import scripts.chatbot_server as server
    pytest.importorskip("qdrant_client")
    seen = []
    monkeypatch.setattr(index_jobs.IndexJobs, "start_checking", lambda *a, **k: None)
    monkeypatch.setattr(indexer, "reindex_repo",
                        lambda repo, token, *a, **k: seen.append((repo, token)) or {"files_indexed": 1})
    monkeypatch.setattr(server, "has_repo_access", lambda repo, user, pat: pat == "pat" and repo == "org/a")

    def build(admin):
        services, jobs = server.build_services(
            load_settings(ENV), admin, env={**ENV, "CHATBOT_CLONE_ROOT": str(tmp_path), "CHATBOT_GRAPH_DIR": str(tmp_path)})
        return services, jobs, seen
    return build


def test_app_repos_use_app_tokens_and_env_repos_keep_the_pat(built):
    admin = FakeAdmin({"acme/web"})
    services, jobs, seen = built(admin)
    assert services.configured_repos() == {"org/a", "org/b", "acme/web"}
    for repo in ("org/a", "acme/web"):
        services.reindex(repo)
    while jobs.run_next():
        pass
    assert seen == [("org/a", "pat"), ("acme/web", "app-token")]
    assert admin.cloned == ["acme/web"] and admin.index_jobs is jobs


def test_access_to_app_repos_is_checked_through_the_app(built):
    admin = FakeAdmin({"acme/web"})
    services, _, _ = built(admin)
    assert services.allowed_repos("alice") == {"org/a", "acme/web"}
    admin.repos.add("acme/api")  # switched on while running: no 15-minute wait
    assert services.allowed_repos("alice") == {"org/a", "acme/web", "acme/api"}


@pytest.mark.parametrize("permission", ["none", None, RuntimeError("GitHub down")])
def test_app_repo_access_fails_closed(built, permission):
    services, _, _ = built(FakeAdmin({"acme/web"}, permission))
    assert services.allowed_repos("alice") == {"org/a"}
