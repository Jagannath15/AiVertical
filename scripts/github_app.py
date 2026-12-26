"""GitHub App helpers for the admin page.

One GitHub App replaces the three hand-made credentials (Jenkins PAT,
chatbot read-only PAT, OAuth App): it signs users in, and its short-lived
installation tokens give exactly the repo access it was installed with.

The App is created with GitHub's manifest flow: the admin page posts a
manifest (name, URLs, permissions) to github.com, the person confirms there,
and GitHub redirects back with a one-time code that this module trades for
the App's id, client secret and private key. Nobody copies a secret by hand.
https://docs.github.com/apps/sharing-github-apps/registering-a-github-app-from-a-manifest
"""
import datetime
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import jwt

API = "https://api.github.com"
WEB = "https://github.com"
TIMEOUT_SECONDS = 15
USER_AGENT = "AiVertical/1.0"

# Least privilege for everything the platform does: Jenkins clones code,
# comments on PRs and sets the jenkins/pr-check status; the chatbot clones
# code and checks who may see which repo (metadata).
APP_PERMISSIONS = {
    "contents": "read",
    "metadata": "read",
    "pull_requests": "write",
    "statuses": "write",
}

_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
# GitHub App names: at most 34 characters.
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,33}$")
# Refresh an installation token this long before GitHub expires it (1 h).
TOKEN_REFRESH_MARGIN_SECONDS = 5 * 60
INSTALLATION_CACHE_SECONDS = 5 * 60


class GitHubAppError(Exception):
    pass


def is_valid_login(login) -> bool:
    return isinstance(login, str) and bool(_LOGIN_RE.match(login))


def is_valid_app_name(name) -> bool:
    return isinstance(name, str) and bool(_APP_NAME_RE.match(name)) and name == name.strip()


def request_json(method: str, url: str, token: str = None, body=None, timeout: int = TIMEOUT_SECONDS):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def build_manifest(public_url: str, name: str, public: bool = True) -> dict:
    base = public_url.rstrip("/")
    # No webhook: GitHub refuses webhook URLs it can't reach (localhost), and
    # Jenkins already discovers new commits by scanning every minute.
    return {
        "name": name,
        "url": base,
        "redirect_url": f"{base}/admin/github-app/created",
        "callback_urls": [f"{base}/oauth/callback"],
        "setup_url": f"{base}/admin/github-app/installed",
        "setup_on_update": True,
        # Only its owner can sign in through a private App (everyone else gets a
        # 404 from GitHub). Being public also lets strangers install it, which
        # gives them nothing: GitHubAppClient ignores their installations.
        "public": public,
        "default_permissions": dict(APP_PERMISSIONS),
        "default_events": [],
    }


def manifest_form_action(owner_type: str, org: str, state: str) -> str:
    query = urllib.parse.urlencode({"state": state})
    if owner_type == "org":
        if not is_valid_login(org):
            raise GitHubAppError("invalid organization name")
        return f"{WEB}/organizations/{urllib.parse.quote(org)}/settings/apps/new?{query}"
    return f"{WEB}/settings/apps/new?{query}"


def is_public(slug: str, request=request_json) -> bool:
    """Whether anyone can sign in through the App, or only its owner."""
    try:
        request("GET", f"{API}/apps/{urllib.parse.quote(slug)}")  # no token: private Apps read as 404
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def convert_manifest(code: str, request=request_json) -> dict:
    """Trades the one-time manifest code for the new App's credentials."""
    if not isinstance(code, str) or not _CODE_RE.match(code):
        raise GitHubAppError("invalid manifest code")
    try:
        data = request("POST", f"{API}/app-manifests/{code}/conversions")
    except urllib.error.HTTPError as e:
        raise GitHubAppError(f"GitHub refused the manifest code (HTTP {e.code}); it is single-use "
                             "and expires after an hour") from e
    missing = [k for k in ("id", "slug", "client_id", "client_secret", "pem") if not data.get(k)]
    if missing:
        raise GitHubAppError(f"GitHub's reply is missing {', '.join(missing)}")
    owner = data.get("owner") or {}
    return {
        "id": int(data["id"]),
        "slug": data["slug"],
        "name": data.get("name") or data["slug"],
        "html_url": data.get("html_url") or f"{WEB}/apps/{data['slug']}",
        "owner": owner.get("login", ""),
        "owner_type": owner.get("type", ""),
        "client_id": data["client_id"],
        "client_secret": data["client_secret"],
        "pem": data["pem"],
    }


def install_url(slug: str) -> str:
    return f"{WEB}/apps/{urllib.parse.quote(slug)}/installations/new"


def app_jwt(app_id: int, pem: str, now: float = None) -> str:
    """App-level JWT (RS256, max 10 min). iat is backdated 60 s for clock skew."""
    now = int(time.time() if now is None else now)
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, pem, algorithm="RS256")


def _parse_expiry(text: str) -> float:
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc).timestamp()


class GitHubAppClient:
    """API access as the App: lists installations and hands out cached
    installation tokens (valid 1 h at GitHub, refreshed 5 min early).

    Only installations on `owner`, the account the App belongs to, count.
    Anyone can install a public App on a repo of their own, and an admin of
    an installed repo is an admin of this platform."""

    def __init__(self, app_id: int, pem: str, owner: str, request=request_json, clock=time.time):
        self.app_id = app_id
        self._owner = owner.lower()
        self._pem = pem
        self._request = request
        self._clock = clock
        self._tokens = {}  # installation_id -> (token, expires_at)
        self._installation_ids = {}  # repo_id -> (installation_id, expires_at)
        self._lock = threading.Lock()

    def _jwt(self) -> str:
        return app_jwt(self.app_id, self._pem, now=self._clock())

    def installations(self) -> list:
        # Looked up by account, not by listing: strangers' installations could
        # fill any number of pages.
        found = []
        for kind in ("users", "orgs"):
            try:
                data = self._request("GET", f"{API}/{kind}/{urllib.parse.quote(self._owner)}/installation",
                                     token=self._jwt())
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                continue
            if self._is_owner(data):
                found.append({"id": int(data["id"]), "account": data["account"]["login"]})
                break
        return found

    def _is_owner(self, installation) -> bool:
        login = ((installation or {}).get("account") or {}).get("login", "")
        return bool(login) and login.lower() == self._owner

    def token_for(self, installation_id: int) -> str:
        with self._lock:
            cached = self._tokens.get(installation_id)
            if cached and cached[1] - TOKEN_REFRESH_MARGIN_SECONDS > self._clock():
                return cached[0]
        data = self._request("POST", f"{API}/app/installations/{int(installation_id)}/access_tokens",
                             token=self._jwt())
        token, expires = data["token"], _parse_expiry(data["expires_at"])
        with self._lock:
            self._tokens[installation_id] = (token, expires)
        return token

    def installation_repos(self, installation_id: int, max_pages: int = 10) -> list:
        token = self.token_for(installation_id)
        repos = []
        for page in range(1, max_pages + 1):
            data = self._request("GET", f"{API}/installation/repositories?per_page=100&page={page}", token=token)
            batch = (data or {}).get("repositories", [])
            repos += [r["full_name"].lower() for r in batch]
            if len(batch) < 100:
                break
        return repos

    def installed_repos(self) -> dict:
        """repo_id -> installation_id, across every installation."""
        out = {}
        for inst in self.installations():
            for repo in self.installation_repos(inst["id"]):
                out[repo] = inst["id"]
        return out

    @staticmethod
    def _repo_url(repo_id: str) -> str:
        owner, repo = repo_id.split("/", 1)
        return f"{API}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"

    def installation_for(self, repo_id: str) -> int:
        """The installation that covers this repo. Raises GitHubAppError when
        the App isn't installed on it."""
        with self._lock:
            cached = self._installation_ids.get(repo_id)
            if cached and cached[1] > self._clock():
                return cached[0]
        try:
            data = self._request("GET", f"{self._repo_url(repo_id)}/installation", token=self._jwt())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise GitHubAppError(f"the GitHub App isn't installed on {repo_id}") from e
            raise
        if not self._is_owner(data):
            raise GitHubAppError(f"{repo_id} doesn't belong to the GitHub App's owner")
        installation_id = int(data["id"])
        with self._lock:
            self._installation_ids[repo_id] = (installation_id, self._clock() + INSTALLATION_CACHE_SECONDS)
        return installation_id

    def clone_token(self, repo_id: str) -> str:
        """A token that can only read this one repo. The App itself may also
        write PR comments and statuses; the clone never needs that."""
        data = self._request(
            "POST", f"{API}/app/installations/{self.installation_for(repo_id)}/access_tokens", token=self._jwt(),
            body={"repositories": [repo_id.split("/", 1)[1]], "permissions": {"contents": "read"}})
        return data["token"]

    def head_commit(self, repo_id: str):
        """SHA of the newest commit on the default branch."""
        data = self._request("GET", f"{self._repo_url(repo_id)}/commits?per_page=1",
                             token=self.token_for(self.installation_for(repo_id)))
        return data[0]["sha"] if data else None

    def repo_permission(self, repo_id: str, username: str, installation_id: int):
        """The user's permission on the repo ('admin', 'write', 'read', 'none'),
        or None when the check itself failed."""
        if not is_valid_login(username):
            return "none"
        owner, repo = repo_id.split("/", 1)
        url = (f"{API}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
               f"/collaborators/{urllib.parse.quote(username)}/permission")
        try:
            return (self._request("GET", url, token=self.token_for(installation_id)) or {}).get("permission")
        except urllib.error.HTTPError as e:
            return "none" if e.code == 404 else None
        except Exception:
            return None
