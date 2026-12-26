"""GitHub OAuth (identity only) + server-side per-repo permission checks.

OAuth is used ONLY to learn who the user is (`read:user` scope). Classic
OAuth Apps have no read-only private-repo scope - `repo` would grant write to
everything the user can see - so repo access is instead checked server-side
with the chatbot's own read-only PAT (see the design doc's Access control
section). The user's OAuth token is used once and discarded.
"""
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
OAUTH_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
TIMEOUT_SECONDS = 15
PERMISSION_TTL_SECONDS = 15 * 60
# A result with failed checks is still cached (failed repos = no access),
# but only briefly: during a GitHub outage this stops every request from
# re-running N slow checks and burning the PAT's rate limit, while a
# recovered GitHub is picked up within a minute.
INCOMPLETE_TTL_SECONDS = 60

# GitHub logins: alphanumeric or single hyphens, max 39 chars. Validated
# before it is ever interpolated into an API URL path.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GRANTING_PERMISSIONS = {"admin", "maintain", "write", "triage", "read"}


def is_valid_username(username) -> bool:
    return isinstance(username, str) and bool(_USERNAME_RE.match(username))


def authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "read:user",
        "state": state,
        "allow_signup": "false",
    })
    return f"{OAUTH_AUTHORIZE_URL}?{query}"


def _request_json(req: urllib.request.Request, timeout: int):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def exchange_code_for_username(code: str, client_id: str, client_secret: str, redirect_uri: str,
                               timeout: int = TIMEOUT_SECONDS):
    """Returns the GitHub login for this OAuth code, or None on any failure.
    The access token obtained here never leaves this function."""
    try:
        data = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        }).encode()
        token_req = urllib.request.Request(
            OAUTH_TOKEN_URL, data=data, method="POST",
            headers={"Accept": "application/json"},
        )
        access_token = _request_json(token_req, timeout).get("access_token")
        if not access_token:
            return None
        user_req = urllib.request.Request(f"{API}/user", headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        login = _request_json(user_req, timeout).get("login")
        return login if is_valid_username(login) else None
    except Exception:
        return None


def has_repo_access(repo_id: str, username: str, pat: str, timeout: int = TIMEOUT_SECONDS):
    """True/False when GitHub answered; None when the check itself failed
    (network, rate limit, bad PAT). Callers treat None as no access but must
    not cache it - otherwise one GitHub blip locks a user out for a TTL."""
    if not is_valid_username(username):
        return False
    owner, repo = repo_id.split("/", 1)
    url = (f"{API}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
           f"/collaborators/{urllib.parse.quote(username)}/permission")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        body = _request_json(req, timeout)
    except urllib.error.HTTPError as e:
        # 404: user is not a collaborator (or repo invisible to the PAT).
        return False if e.code == 404 else None
    except Exception:
        return None
    return body.get("permission") in GRANTING_PERMISSIONS


class PermissionCache:
    """username -> set of allowed repo_ids, refreshed after `ttl` seconds.

    In-memory: a restart empties it, which only forces a fresh check (fails
    safe). Known trade-off (design doc): a user removed on GitHub keeps
    access for up to `ttl`. A result where any check failed counts those
    repos as no-access and is kept for `incomplete_ttl` only.

    `repos` is a list, or a function returning one: the admin page changes
    it while running, and an entry made for another list is not reused."""

    def __init__(self, repos, pat: str, ttl: float = PERMISSION_TTL_SECONDS,
                 check=has_repo_access, clock=time.monotonic,
                 incomplete_ttl: float = INCOMPLETE_TTL_SECONDS):
        self._repos = repos if callable(repos) else lambda: repos
        self._pat = pat
        self._ttl = ttl
        self._incomplete_ttl = incomplete_ttl
        self._check = check
        self._clock = clock
        self._entries = {}      # username -> (expires_at, allowed, repos checked)
        self._generation = {}   # username -> int, bumped by invalidate()
        self._lock = threading.Lock()

    def allowed_repos(self, username: str) -> set:
        now = self._clock()
        repos = sorted({r.lower() for r in self._repos()})
        with self._lock:
            entry = self._entries.get(username)
            if entry and now < entry[0] and entry[2] == repos:
                return set(entry[1])
            generation = self._generation.get(username, 0)

        # Checks run in parallel: with N repos and a slow GitHub, sequential
        # checks would make a request wait N x the per-request timeout.
        workers = max(1, min(8, len(repos)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda r: self._check(r, username, self._pat), repos))

        allowed = {repo for repo, ok in zip(repos, results) if ok is True}
        complete = all(r is not None for r in results)
        expires = now + (self._ttl if complete else self._incomplete_ttl)
        with self._lock:
            # Skip the write if invalidate() ran while we were checking -
            # otherwise this older result would undo a fresh login's re-check.
            if self._generation.get(username, 0) == generation:
                self._entries[username] = (expires, frozenset(allowed), repos)
        return allowed

    def invalidate(self, username: str) -> None:
        with self._lock:
            self._entries.pop(username, None)
            self._generation[username] = self._generation.get(username, 0) + 1
