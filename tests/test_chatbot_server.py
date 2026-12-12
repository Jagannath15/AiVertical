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


@pytest.mark.parametrize("key", ["REPOS", "CHATBOT_CLONE_TOKEN", "CHATBOT_SESSION_SECRET"])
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


# --- index_all_on_start ---

from scripts.chatbot_server import index_all_on_start


def test_index_on_start_indexes_every_repo():
    seen = []
    result = index_all_on_start(["a/x", "b/y"], lambda r: seen.append(r) or {"n": 1}, sleep=lambda s: None)
    assert seen == ["a/x", "b/y"]
    assert result == {"a/x": {"n": 1}, "b/y": {"n": 1}}


def test_index_on_start_retries_with_backoff_then_succeeds():
    calls, sleeps = [], []

    def flaky(repo):
        calls.append(repo)
        if len(calls) < 3:
            raise ConnectionError("qdrant not ready")
        return {"n": 2}

    result = index_all_on_start(["a/x"], flaky, attempts=5, first_delay=5, sleep=sleeps.append)
    assert result == {"a/x": {"n": 2}}
    assert sleeps == [5, 10]


def test_index_on_start_gives_up_on_one_repo_but_continues():
    def reindex(repo):
        if repo == "bad/repo":
            raise RuntimeError("clone failed")
        return {"n": 1}

    sleeps = []
    result = index_all_on_start(["bad/repo", "good/repo"], reindex, attempts=3, sleep=sleeps.append)
    assert result == {"bad/repo": None, "good/repo": {"n": 1}}
    assert len(sleeps) == 2
