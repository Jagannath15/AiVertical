import io
import json
import urllib.error
import urllib.parse
from unittest.mock import patch, MagicMock

from scripts.chatbot_auth import (
    PermissionCache,
    authorize_url,
    exchange_code_for_username,
    has_repo_access,
    is_valid_username,
)


def _resp(payload):
    m = MagicMock()
    m.read.return_value = json.dumps(payload).encode()
    m.__enter__ = lambda s: s
    m.__exit__ = lambda s, *a: False
    return m


def _http_error(code):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(b""))


# --- authorize_url ---

def test_authorize_url_requests_identity_scope_only():
    url = authorize_url("cid", "https://bot/cb", "st8")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert q["scope"] == ["read:user"]
    assert q["state"] == ["st8"]
    assert q["client_id"] == ["cid"]
    assert q["redirect_uri"] == ["https://bot/cb"]


# --- username validation ---

def test_username_validation():
    assert is_valid_username("octo-cat")
    assert not is_valid_username("../admin")
    assert not is_valid_username("a/b")
    assert not is_valid_username("-bad")
    assert not is_valid_username("x" * 40)
    assert not is_valid_username(None)


# --- exchange_code_for_username ---

def test_exchange_returns_login_and_uses_user_token_not_pat():
    seen = []

    def fake_urlopen(req, timeout):
        seen.append(req)
        if "access_token" in req.full_url:
            return _resp({"access_token": "user-tok"})
        return _resp({"login": "alice"})

    with patch("scripts.chatbot_auth.urllib.request.urlopen", side_effect=fake_urlopen):
        assert exchange_code_for_username("code", "cid", "csecret", "https://bot/cb") == "alice"
    assert seen[1].get_header("Authorization") == "Bearer user-tok"


def test_exchange_returns_none_without_access_token():
    with patch("scripts.chatbot_auth.urllib.request.urlopen", return_value=_resp({"error": "bad_verification_code"})):
        assert exchange_code_for_username("code", "cid", "cs", "r") is None


def test_exchange_returns_none_on_network_error():
    with patch("scripts.chatbot_auth.urllib.request.urlopen", side_effect=OSError("down")):
        assert exchange_code_for_username("code", "cid", "cs", "r") is None


def test_exchange_rejects_invalid_login():
    def fake_urlopen(req, timeout):
        if "access_token" in req.full_url:
            return _resp({"access_token": "t"})
        return _resp({"login": "../evil"})

    with patch("scripts.chatbot_auth.urllib.request.urlopen", side_effect=fake_urlopen):
        assert exchange_code_for_username("c", "i", "s", "r") is None


# --- has_repo_access ---

def test_has_repo_access_true_for_read_permission():
    with patch("scripts.chatbot_auth.urllib.request.urlopen", return_value=_resp({"permission": "read"})) as m:
        assert has_repo_access("org/repo", "alice", "pat") is True
    req = m.call_args[0][0]
    assert req.full_url.endswith("/repos/org/repo/collaborators/alice/permission")
    assert req.get_header("Authorization") == "Bearer pat"


def test_has_repo_access_false_for_none_permission():
    with patch("scripts.chatbot_auth.urllib.request.urlopen", return_value=_resp({"permission": "none"})):
        assert has_repo_access("org/repo", "alice", "pat") is False


def test_has_repo_access_false_on_404():
    with patch("scripts.chatbot_auth.urllib.request.urlopen", side_effect=_http_error(404)):
        assert has_repo_access("org/repo", "alice", "pat") is False


def test_has_repo_access_none_on_other_errors():
    with patch("scripts.chatbot_auth.urllib.request.urlopen", side_effect=_http_error(403)):
        assert has_repo_access("org/repo", "alice", "pat") is None
    with patch("scripts.chatbot_auth.urllib.request.urlopen", side_effect=OSError()):
        assert has_repo_access("org/repo", "alice", "pat") is None


def test_has_repo_access_rejects_invalid_username_without_request():
    with patch("scripts.chatbot_auth.urllib.request.urlopen") as m:
        assert has_repo_access("org/repo", "a/../b", "pat") is False
    m.assert_not_called()


# --- PermissionCache ---

def test_cache_returns_only_granted_repos():
    check = lambda repo, user, pat: repo == "org/a"
    cache = PermissionCache(["org/a", "org/b"], "pat", check=check)
    assert cache.allowed_repos("alice") == {"org/a"}


def test_cache_reuses_result_within_ttl_and_refreshes_after():
    calls = []
    now = [0.0]

    def check(repo, user, pat):
        calls.append(repo)
        return True

    cache = PermissionCache(["org/a"], "pat", ttl=100, check=check, clock=lambda: now[0])
    cache.allowed_repos("alice")
    now[0] = 50
    cache.allowed_repos("alice")
    assert len(calls) == 1
    now[0] = 150
    cache.allowed_repos("alice")
    assert len(calls) == 2


def test_cache_keeps_incomplete_results_only_briefly():
    results = iter([None, True])
    calls = []
    now = [0.0]

    def check(repo, user, pat):
        calls.append(repo)
        return next(results)

    cache = PermissionCache(["org/a"], "pat", check=check, clock=lambda: now[0], incomplete_ttl=60)
    assert cache.allowed_repos("alice") == set()   # error -> fail closed
    now[0] = 30
    assert cache.allowed_repos("alice") == set()   # cached briefly, no new GitHub call
    assert len(calls) == 1
    now[0] = 61
    assert cache.allowed_repos("alice") == {"org/a"}  # re-checked after the short TTL
    assert len(calls) == 2


def test_cache_checks_repos_in_parallel():
    import threading
    barrier = threading.Barrier(3, timeout=5)

    def check(repo, user, pat):
        barrier.wait()  # deadlocks (BrokenBarrierError) if checks ran sequentially
        return True

    cache = PermissionCache(["org/a", "org/b", "org/c"], "pat", check=check)
    assert cache.allowed_repos("alice") == {"org/a", "org/b", "org/c"}


def test_invalidate_during_check_is_not_overwritten_by_stale_result():
    holder = {}

    def check(repo, user, pat):
        holder["cache"].invalidate(user)  # a fresh login lands mid-check
        return True

    calls = []
    cache = PermissionCache(["org/a"], "pat", check=lambda *a: calls.append(1) or check(*a))
    holder["cache"] = cache
    cache.allowed_repos("alice")
    cache.allowed_repos("alice")
    assert len(calls) == 2  # stale result was not cached; second call re-checked


def test_cache_normalizes_repo_case():
    cache = PermissionCache(["Org/Repo"], "pat", check=lambda *a: True)
    assert cache.allowed_repos("alice") == {"org/repo"}


def test_cache_invalidate():
    calls = []
    cache = PermissionCache(["org/a"], "pat", check=lambda *a: calls.append(1) or True)
    cache.allowed_repos("alice")
    cache.invalidate("alice")
    cache.allowed_repos("alice")
    assert len(calls) == 2
