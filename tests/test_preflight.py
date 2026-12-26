from unittest.mock import MagicMock

import pytest

from scripts import preflight
from scripts.preflight import (
    FAIL, OK, SKIP, WARN, Report, check_clone_token, check_jenkins_token, check_llm_endpoint,
    check_llm_settings, check_machine, check_settings, load_values, run_checks,
)

GOOD = {
    "JENKINS_ADMIN_PASSWORD": "x" * 32,
    "GH_REPO": "acme/app",
    "REPOS": "acme/app,acme/lib",
    "CHATBOT_CLONE_TOKEN": "github_pat_abc",
    "GITHUB_OAUTH_CLIENT_ID": "Ov23li",
    "GITHUB_OAUTH_CLIENT_SECRET": "sec",
    "CHATBOT_REINDEX_SECRET": "r" * 40,
    "CHATBOT_SESSION_SECRET": "s" * 40,
    "CHATBOT_PUBLIC_URL": "http://localhost:3000",
    "CHATBOT_PORT": "3000",
    "LLM_BASE_URL": "https://api.openai.com/v1",
    "LLM_MODEL": "gpt-4o",
    "LLM_API_KEY": "sk-x",
    "LLM_ALLOW_CLOUD": "true",
}
JCASC = "url('https://github.com/acme/app.git')"


def statuses(report, needle=None):
    return [s for s, t, _ in report.items if needle is None or needle in t]


def fake_github(routes):
    """routes: {url_suffix: (status, headers, data)}; unmatched -> 404."""
    calls = []

    def get(url, token=None, timeout=None):
        calls.append((url, token))
        for suffix, resp in routes.items():
            if url.endswith(suffix):
                return resp
        return 404, {}, None
    get.calls = calls
    return get


# --- settings ---

def test_good_settings_have_no_failures():
    r = Report()
    check_settings(GOOD, r, JCASC)
    assert FAIL not in statuses(r)
    assert any("/oauth/callback" in d for _, _, d in r.items)


@pytest.mark.parametrize("key,value", [
    ("JENKINS_ADMIN_PASSWORD", ""), ("GH_REPO", "YOUR_ORG/YOUR_REPO"), ("REPOS", "acme/app,bad"),
    ("CHATBOT_CLONE_TOKEN", ""), ("GITHUB_OAUTH_CLIENT_SECRET", ""), ("GITHUB_OAUTH_CLIENT_ID", ""),
    ("CHATBOT_SESSION_SECRET", "short"),
    ("CHATBOT_REINDEX_SECRET", ""), ("CHATBOT_PUBLIC_URL", "localhost:3000"),
])
def test_each_bad_setting_fails(key, value):
    r = Report()
    check_settings(dict(GOOD, **{key: value}), r, JCASC)
    assert FAIL in statuses(r)


def test_repos_and_clone_token_may_be_left_blank_for_the_admin_page():
    r = Report()
    check_settings(dict(GOOD, REPOS="", CHATBOT_CLONE_TOKEN=""), r, JCASC)
    assert FAIL not in statuses(r)
    assert statuses(r, "chosen on the admin page") == [OK]


def test_oauth_app_may_be_left_blank_for_the_admin_page():
    r = Report()
    check_settings(dict(GOOD, GITHUB_OAUTH_CLIENT_ID="", GITHUB_OAUTH_CLIENT_SECRET=""), r, JCASC)
    assert FAIL not in statuses(r)
    assert statuses(r, "admin page's GitHub App") == [OK]


def test_jcasc_repo_mismatch_fails():
    r = Report()
    check_settings(GOOD, r, "url('https://github.com/other/repo.git')")
    assert statuses(r, "different repo") == [FAIL]


@pytest.mark.parametrize("jcasc,expected", [
    ("remote('https://github.com/acme/app.git')", []),          # multibranch git source, match
    ("remote('https://github.com/other/repo.git')", [FAIL]),    # multibranch git source, mismatch
])
def test_jcasc_multibranch_remote_line_is_checked(jcasc, expected):
    r = Report()
    check_settings(GOOD, r, jcasc)
    assert statuses(r, "different repo") == expected


def test_public_url_port_mismatch_warns():
    r = Report()
    check_settings(dict(GOOD, CHATBOT_PUBLIC_URL="http://localhost:8000"), r, JCASC)
    assert statuses(r, "port differs") == [WARN]


# --- LLM settings ---

def test_llm_localhost_inside_container_fails():
    r = Report()
    assert check_llm_settings(dict(GOOD, LLM_BASE_URL="http://localhost:11434/v1"), r) is False
    assert statuses(r) == [FAIL]
    assert "host.docker.internal" in r.items[0][2]


def test_llm_cloud_not_allowed_warns_and_skips_probe():
    r = Report()
    assert check_llm_settings(dict(GOOD, LLM_ALLOW_CLOUD="false"), r) is False
    assert statuses(r) == [WARN]


def test_llm_local_docker_host_enabled():
    r = Report()
    assert check_llm_settings(dict(GOOD, LLM_BASE_URL="http://host.docker.internal:11434/v1",
                                   LLM_ALLOW_CLOUD="false"), r) is True
    assert statuses(r) == [OK]


# --- Jenkins PAT ---

def test_jenkins_token_skipped_when_absent():
    r = Report()
    check_jenkins_token(dict(GOOD, GITHUB_TOKEN=""), r, get=fake_github({}))
    assert statuses(r) == [SKIP]


def test_jenkins_token_ok_and_never_sent_elsewhere():
    get = fake_github({"/repos/acme/app": (200, {"X-OAuth-Scopes": "repo, workflow"}, {"permissions": {"push": True}})})
    r = Report()
    check_jenkins_token(dict(GOOD, GITHUB_TOKEN="ghp_x"), r, get=get)
    assert statuses(r) == [OK]
    assert all(url.startswith("https://api.github.com/") for url, _ in get.calls)


@pytest.mark.parametrize("resp,needle", [
    ((401, {}, None), "invalid"),
    ((404, {}, None), "can't read"),
    ((200, {"X-OAuth-Scopes": "public_repo"}, {"permissions": {"push": True}}), "lacks the `repo` scope"),
    ((200, {"X-OAuth-Scopes": "repo"}, {"permissions": {"push": False}}), "can't write"),
])
def test_jenkins_token_failures(resp, needle):
    r = Report()
    check_jenkins_token(dict(GOOD, GITHUB_TOKEN="ghp_x"), r, get=fake_github({"/repos/acme/app": resp}))
    assert statuses(r) == [FAIL] and needle in r.items[0][1]


# --- clone token ---

def _clone_routes(**over):
    routes = {
        "/user": (200, {}, {"login": "bot"}),
        "/repos/acme/app": (200, {}, {"private": True}),
        "/repos/acme/lib": (200, {}, {"private": True}),
        "/repos/acme/app/collaborators/bot/permission": (200, {}, {"permission": "read"}),
        "/repos/acme/lib/collaborators/bot/permission": (200, {}, {"permission": "read"}),
    }
    routes.update(over)
    return routes


def test_clone_token_all_ok():
    r = Report()
    check_clone_token(GOOD, r, get=fake_github(_clone_routes()))
    assert statuses(r) == [OK, OK]


def test_clone_token_classic_warns():
    r = Report()
    check_clone_token(dict(GOOD, CHATBOT_CLONE_TOKEN="ghp_x"), r, get=fake_github(_clone_routes()))
    assert statuses(r)[0] == WARN


def test_clone_token_invalid():
    r = Report()
    check_clone_token(GOOD, r, get=fake_github(_clone_routes(**{"/user": (401, {}, None)})))
    assert statuses(r) == [FAIL]


def test_clone_token_missing_repo_and_permission_endpoint():
    routes = _clone_routes(**{"/repos/acme/lib": (404, {}, None),
                              "/repos/acme/app/collaborators/bot/permission": (403, {}, None)})
    r = Report()
    check_clone_token(GOOD, r, get=fake_github(routes))
    assert statuses(r) == [FAIL, FAIL]


def test_clone_token_public_repo_warns():
    r = Report()
    check_clone_token(GOOD, r, get=fake_github(_clone_routes(**{"/repos/acme/app": (200, {}, {"private": False})})))
    assert statuses(r) == [WARN, OK]


# --- LLM endpoint ---

@pytest.mark.parametrize("resp,expected", [
    ((200, {}, {"data": [{"id": "gpt-4o"}]}), OK),
    ((200, {}, {"data": [{"id": "other"}]}), WARN),
    ((401, {}, None), FAIL),
    ((0, {}, None), FAIL),
    ((404, {}, None), WARN),
])
def test_llm_endpoint(resp, expected):
    r = Report()
    check_llm_endpoint(GOOD, r, get=fake_github({"/models": resp}))
    assert statuses(r) == [expected]


def test_llm_endpoint_unreachable_private_host_only_warns():
    r = Report()
    check_llm_endpoint(dict(GOOD, LLM_BASE_URL="http://host.docker.internal:11434/v1"), r,
                       get=fake_github({"/models": (0, {}, None)}))
    assert statuses(r) == [WARN]


# --- machine ---

def test_machine_checks(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1")
    env.chmod(0o644)
    r = Report()
    check_machine(GOOD, r, run=lambda *a, **k: MagicMock(returncode=0, stdout="Docker Compose version v2.30\n"),
                  free=lambda p: p != 8080, env_path=str(env))
    assert statuses(r) == [OK, WARN, WARN]


def test_machine_docker_missing():
    r = Report()
    def boom(*a, **k):
        raise FileNotFoundError()
    check_machine(GOOD, r, run=boom, free=lambda p: True, env_path="/nonexistent")
    assert statuses(r) == [FAIL]


# --- whole run ---

def test_offline_run_makes_no_network_calls():
    get = fake_github({})
    report = run_checks(GOOD, offline=True, get=get, jcasc_text=JCASC, machine=False)
    assert get.calls == []
    assert not report.failed


def test_report_never_prints_secret_values():
    v = dict(GOOD, GITHUB_TOKEN="ghp_SUPERSECRETVALUE", CHATBOT_CLONE_TOKEN="github_pat_SECRET2")
    routes = _clone_routes()
    routes["/repos/acme/app"] = (200, {"X-OAuth-Scopes": "repo"}, {"permissions": {"push": True}, "private": True})
    text = run_checks(v, offline=False, get=fake_github(routes), jcasc_text=JCASC, machine=False).render()
    for secret in ("SUPERSECRETVALUE", "SECRET2", "sk-x", "r" * 40, "s" * 40, "x" * 32):
        assert secret not in text


def test_load_values_env_overrides_file(tmp_path):
    p = tmp_path / ".env"
    p.write_text("GH_REPO=a/b\nLLM_MODEL=m1\n")
    v = load_values(str(p), environ={"LLM_MODEL": "m2", "UNRELATED": "x"})
    assert v == {"GH_REPO": "a/b", "LLM_MODEL": "m2"}
