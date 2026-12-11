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


@pytest.mark.parametrize("key", ["REPOS", "CHATBOT_CLONE_TOKEN", "GITHUB_OAUTH_CLIENT_SECRET", "CHATBOT_SESSION_SECRET"])
def test_load_settings_refuses_to_start_without_required(key):
    env = dict(ENV)
    env[key] = ""
    with pytest.raises(SystemExit):
        load_settings(env)


def test_load_settings_rejects_short_session_secret():
    with pytest.raises(SystemExit):
        load_settings(dict(ENV, CHATBOT_SESSION_SECRET="short"))


def test_load_settings_rejects_invalid_repo_id():
    with pytest.raises(ValueError):
        load_settings(dict(ENV, REPOS="org/../x"))
