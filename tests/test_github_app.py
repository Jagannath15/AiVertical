import json
import urllib.error

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from scripts.github_app import (APP_PERMISSIONS, GitHubAppClient, GitHubAppError, app_jwt, build_manifest,
                                convert_manifest, install_url, is_public, is_valid_app_name, manifest_form_action)


@pytest.fixture(scope="module")
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    return pem, key.public_key()


def _http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "err", {}, None)


# --- manifest ---

def test_manifest_points_every_url_at_this_server_and_asks_least_privilege():
    m = build_manifest("https://bot.example.com/", "AiVertical-x")
    assert m["name"] == "AiVertical-x"
    assert m["redirect_url"] == "https://bot.example.com/admin/github-app/created"
    assert m["callback_urls"] == ["https://bot.example.com/oauth/callback"]
    assert m["setup_url"] == "https://bot.example.com/admin/github-app/installed"
    assert m["default_permissions"] == APP_PERMISSIONS
    assert APP_PERMISSIONS == {"contents": "read", "metadata": "read",
                               "pull_requests": "write", "statuses": "write"}
    assert m["public"] is True  # others could not sign in otherwise
    assert build_manifest("https://bot.example.com", "x", public=False)["public"] is False
    assert "hook_attributes" not in m and m["default_events"] == []
    json.dumps(m)  # must serialize for the form post


def test_manifest_form_action_for_user_and_org():
    assert manifest_form_action("user", "", "st") == "https://github.com/settings/apps/new?state=st"
    assert manifest_form_action("org", "my-org", "st") == \
        "https://github.com/organizations/my-org/settings/apps/new?state=st"
    with pytest.raises(GitHubAppError):
        manifest_form_action("org", "../evil", "st")


@pytest.mark.parametrize("name,ok", [("AiVertical-ab12", True), ("My App 2", True), ("", False),
                                     ("x" * 35, False), (" lead", False), ("bad/name", False)])
def test_app_name_validation(name, ok):
    assert is_valid_app_name(name) is ok


def test_install_url():
    assert install_url("my-app") == "https://github.com/apps/my-app/installations/new"


# --- manifest conversion ---

CONVERSION = {"id": 42, "slug": "aiv-x", "name": "AiVertical-x", "client_id": "Iv1.abc",
              "client_secret": "csec", "pem": "PEM", "webhook_secret": None,
              "html_url": "https://github.com/apps/aiv-x", "owner": {"login": "alice", "type": "User"}}


def test_convert_manifest_posts_code_and_returns_credentials():
    calls = []

    def request(method, url, **kw):
        calls.append((method, url, kw))
        return CONVERSION

    app = convert_manifest("abc123", request=request)
    assert calls == [("POST", "https://api.github.com/app-manifests/abc123/conversions", {})]
    assert app == {"id": 42, "slug": "aiv-x", "name": "AiVertical-x", "html_url": "https://github.com/apps/aiv-x",
                   "owner": "alice", "owner_type": "User", "client_id": "Iv1.abc",
                   "client_secret": "csec", "pem": "PEM"}


@pytest.mark.parametrize("code", ["", "../x", "a b", "a/b"])
def test_convert_manifest_rejects_odd_codes_without_calling_github(code):
    def request(*a, **kw):
        raise AssertionError("must not call GitHub")
    with pytest.raises(GitHubAppError):
        convert_manifest(code, request=request)


def test_convert_manifest_expired_code_and_incomplete_reply():
    def expired(*a, **kw):
        raise _http_error(404)
    with pytest.raises(GitHubAppError, match="single-use"):
        convert_manifest("abc", request=expired)
    with pytest.raises(GitHubAppError, match="pem"):
        convert_manifest("abc", request=lambda *a, **kw: dict(CONVERSION, pem=""))


# --- JWT and installation tokens ---

def test_app_jwt_is_rs256_signed_with_backdated_iat(keypair):
    pem, public = keypair
    token = app_jwt(42, pem, now=1_000_000)
    claims = jwt.decode(token, public, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims == {"iat": 999_940, "exp": 1_000_540, "iss": "42"}


class FakeGitHub:
    def __init__(self, repos_per_install=None, permissions=None):
        self.calls = []
        self.repos = repos_per_install or {}
        self.permissions = permissions or {}
        self.token_n = 0

    def __call__(self, method, url, token=None, body=None):
        self.calls.append((method, url))
        if url.endswith("/users/acme/installation"):
            raise _http_error(404)  # an organization, not a user
        if url.endswith("/orgs/acme/installation"):
            return {"id": 1, "account": {"login": "Acme"}}
        if "/access_tokens" in url:
            self.token_n += 1
            return {"token": f"tok{self.token_n}", "expires_at": "2026-12-12T11:00:00Z"}
        if "/installation/repositories" in url:
            inst = int(token[3:]) if token.startswith("tok") else 0
            page = int(url.rsplit("page=", 1)[1])
            all_repos = self.repos[sorted(self.repos)[inst - 1]]
            return {"repositories": [{"full_name": r} for r in all_repos[(page - 1) * 100: page * 100]]}
        if "/permission" in url:
            user = url.split("/collaborators/")[1].split("/")[0]
            result = self.permissions.get(user, 404)
            if isinstance(result, int):
                raise _http_error(result)
            return {"permission": result}
        raise AssertionError(url)


T0 = 1_797_069_600.0  # 2026-12-12T10:00:00Z


def test_installation_token_is_cached_until_five_minutes_before_expiry(keypair):
    fake = FakeGitHub()
    now = [T0]
    client = GitHubAppClient(42, keypair[0], "acme", request=fake, clock=lambda: now[0])
    assert client.token_for(7) == "tok1"
    now[0] = T0 + 50 * 60          # 10 min left: still cached
    assert client.token_for(7) == "tok1"
    now[0] = T0 + 56 * 60          # 4 min left: refreshed
    assert client.token_for(7) == "tok2"


def test_installed_repos_maps_every_repo_to_its_installation(keypair):
    fake = FakeGitHub(repos_per_install={1: ["Acme/A"] + [f"acme/r{i}" for i in range(130)]})
    client = GitHubAppClient(42, keypair[0], "acme", request=fake, clock=lambda: T0)
    repos = client.installed_repos()
    assert repos["acme/a"] == 1 and repos["acme/r129"] == 1 and len(repos) == 131  # needed 2 pages


def test_installations_by_strangers_are_ignored(keypair):
    # Anyone can install a public App; an admin of an installed repo is an
    # admin here, so only the owner's own installation may count.
    def request(method, url, token=None, body=None):
        return {"id": 666, "account": {"login": "mallory"}}

    client = GitHubAppClient(42, keypair[0], "acme", request=request, clock=lambda: T0)
    assert client.installed_repos() == {}
    with pytest.raises(GitHubAppError, match="owner"):
        client.installation_for("mallory/own-repo")


def test_is_public_reads_a_404_as_private():
    def private(*a):
        raise _http_error(404)
    assert is_public("x", request=lambda *a: {}) is True
    assert is_public("x", request=private) is False


def test_repo_permission(keypair):
    fake = FakeGitHub(permissions={"alice": "admin", "bob": "write", "eve": 500})
    client = GitHubAppClient(42, keypair[0], "acme", request=fake, clock=lambda: T0)
    assert client.repo_permission("org/a", "alice", 1) == "admin"
    assert client.repo_permission("org/a", "bob", 1) == "write"
    assert client.repo_permission("org/a", "nobody", 1) == "none"   # 404
    assert client.repo_permission("org/a", "eve", 1) is None        # check failed
    assert client.repo_permission("org/a", "../x", 1) == "none"     # never sent
    assert not any("../x" in url for _, url in fake.calls)


# --- chatbot: one repo at a time ---

def test_clone_token_is_limited_to_one_repo_and_read_only(keypair):
    calls = []

    def request(method, url, token=None, body=None):
        calls.append((method, url, body))
        return {"id": 7, "account": {"login": "acme"}} if url.endswith("/installation") else {"token": "ghs_x", "expires_at": "2030-01-01T00:00:00Z"}

    c = GitHubAppClient(42, keypair[0], "acme", request=request)
    assert c.clone_token("acme/web") == "ghs_x"
    assert calls == [
        ("GET", "https://api.github.com/repos/acme/web/installation", None),
        ("POST", "https://api.github.com/app/installations/7/access_tokens",
         {"repositories": ["web"], "permissions": {"contents": "read"}})]


def test_installation_is_cached_and_missing_one_is_explained(keypair):
    calls = []

    def request(method, url, token=None, body=None):
        calls.append(url)
        if "gone" in url:
            raise _http_error(404)
        return {"id": 7, "account": {"login": "acme"}}

    c = GitHubAppClient(42, keypair[0], "acme", request=request)
    assert c.installation_for("acme/web") == c.installation_for("acme/web") == 7
    assert len(calls) == 1
    with pytest.raises(GitHubAppError, match="isn't installed on acme/gone"):
        c.installation_for("acme/gone")
