"""Admin page: create the GitHub App, then manage the platform from the
browser instead of .env files and Jenkins screens.

Who is an admin:
- whoever created the GitHub App (a user-owned App's owner, or the person
  who finished setup and signed in), and
- anyone with admin rights on a repo the App is installed on.
Before the App exists there is nobody to check, so a one-time setup code,
printed in the chatbot's log at startup, unlocks the page. Without it, the
first stranger to reach a fresh team server could create the App and become
its admin.

Requests that change things are JSON POSTs. The session cookie is
SameSite=Lax, so another site can't send them with the admin's cookie.
"""
import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from typing import Optional

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

from scripts.chatbot_auth import exchange_code_for_username, is_valid_username
from scripts.github_app import (GitHubAppClient, GitHubAppError, build_manifest, convert_manifest,
                                install_url, is_valid_app_name, manifest_form_action)

log = logging.getLogger("chatbot")

APP_KEY = "github_app"                  # public fields
APP_SECRETS_KEY = "github_app.secrets"  # client_secret + private key, encrypted
ADMINS_KEY = "admin.users"
ADMIN_CACHE_SECONDS = 5 * 60
ADMIN_FAILED_CHECK_CACHE_SECONDS = 60
MAX_REPOS_CHECKED = 50

# Error keys the admin page turns into messages. Only these keys ever go into
# the URL, never GitHub's raw text.
ERRORS = {"state", "setup", "conversion"}


class AdminBackend:
    def __init__(self, store, settings, client_factory=GitHubAppClient, convert=convert_manifest,
                 exchange=exchange_code_for_username, clock=time.monotonic):
        self._store = store
        self._settings = settings
        self._client_factory = client_factory
        self._convert = convert
        self._exchange = exchange
        self._clock = clock
        self._client = None
        self._admin_cache = {}  # username -> (expires_at, bool)
        self._lock = threading.Lock()
        self.setup_code = None if self.app_config() else secrets.token_urlsafe(9)

    # --- GitHub App ---

    def app_config(self) -> Optional[dict]:
        """The App's public fields, or None before it exists (or when its
        stored secrets can no longer be decrypted)."""
        app = self._store.get(APP_KEY)
        if not app or not self._store.get(APP_SECRETS_KEY):
            return None
        return app

    def app_public(self) -> Optional[dict]:
        app = self.app_config()
        if not app:
            return None
        slug = urllib.parse.quote(app["slug"])
        if app.get("owner_type") == "Organization":
            settings_url = f"https://github.com/organizations/{urllib.parse.quote(app['owner'])}/settings/apps/{slug}"
        else:
            settings_url = f"https://github.com/settings/apps/{slug}"
        return {k: app[k] for k in ("id", "slug", "name", "html_url", "owner", "owner_type")} | {
            "install_url": install_url(app["slug"]),
            "settings_url": settings_url,
        }

    def client(self) -> Optional[GitHubAppClient]:
        app = self.app_config()
        if not app:
            return None
        with self._lock:
            if self._client is None or self._client.app_id != app["id"]:
                self._client = self._client_factory(app["id"], self._store.get(APP_SECRETS_KEY)["pem"])
            return self._client

    def setup_needed(self) -> bool:
        return self.app_config() is None

    def check_setup_code(self, code: str) -> bool:
        return bool(self.setup_code) and isinstance(code, str) and hmac.compare_digest(
            code.strip().encode(), self.setup_code.encode())

    def manifest(self, owner_type: str, org: str, name: str, state: str):
        if owner_type not in ("user", "org"):
            raise GitHubAppError("owner must be 'user' or 'org'")
        if not is_valid_app_name(name):
            raise GitHubAppError("App name: 1-34 letters, digits, spaces, dots, dashes or underscores")
        action = manifest_form_action(owner_type, org, state)
        return action, build_manifest(self._settings.public_url, name)

    def complete(self, code: str) -> dict:
        app = self._convert(code)
        secret_fields = {"client_secret": app.pop("client_secret"), "pem": app.pop("pem")}
        self._store.set(APP_SECRETS_KEY, secret_fields, secret=True)
        self._store.set(APP_KEY, app)
        with self._lock:
            self._client = None
            self._admin_cache.clear()
        self.setup_code = None
        log.info("GitHub App %s (id %s) created by the admin page, owner %s", app["slug"], app["id"], app["owner"])
        return self.app_public()

    # --- sign-in ---

    def login_client(self):
        """(client_id, client_secret) to sign in with: the GitHub App's once it
        exists, else the OAuth App from .env (older installs), else None."""
        app = self.app_config()
        if app:
            return app["client_id"], self._store.get(APP_SECRETS_KEY)["client_secret"]
        if self._settings.oauth_client_id and self._settings.oauth_client_secret:
            return self._settings.oauth_client_id, self._settings.oauth_client_secret
        return None

    def exchange_code(self, code: str):
        client = self.login_client()
        if not client:
            return None
        return self._exchange(code, client[0], client[1], self._settings.redirect_uri)

    def on_login(self, username: str, setup_unlocked: bool) -> None:
        """The person who unlocked setup and then signed in through the new App
        becomes its first admin (matters for org-owned Apps, whose owner is the
        organization, not a person)."""
        if setup_unlocked and self.app_config() and not self._store.get(ADMINS_KEY):
            self._store.set(ADMINS_KEY, [username.lower()])
            log.info("%s is the first admin", username)
        with self._lock:
            self._admin_cache.pop(username.lower(), None)

    # --- who is admin ---

    def is_admin(self, username: str) -> bool:
        if not is_valid_username(username):
            return False
        user = username.lower()
        app = self.app_config()
        if not app:
            return False
        if user in self._store.get(ADMINS_KEY, []):
            return True
        if app.get("owner_type") == "User" and app.get("owner", "").lower() == user:
            return True
        now = self._clock()
        with self._lock:
            cached = self._admin_cache.get(user)
            if cached and now < cached[0]:
                return cached[1]
        result, complete = self._is_repo_admin(user)
        ttl = ADMIN_CACHE_SECONDS if complete else ADMIN_FAILED_CHECK_CACHE_SECONDS
        with self._lock:
            self._admin_cache[user] = (now + ttl, result)
        return result

    def _is_repo_admin(self, user: str):
        client = self.client()
        try:
            repos = client.installed_repos()
        except Exception:
            log.exception("listing the GitHub App's repositories failed")
            return False, False
        complete = True
        for repo_id, installation_id in list(repos.items())[:MAX_REPOS_CHECKED]:
            permission = client.repo_permission(repo_id, user, installation_id)
            if permission == "admin":
                return True, True
            complete = complete and permission is not None
        return False, complete


class SetupCodeBody(BaseModel):
    code: str


class ManifestBody(BaseModel):
    owner_type: str = "user"
    org: str = ""
    name: str


def register_admin_routes(app, settings, admin: AdminBackend, static_dir: str) -> None:

    def session_user(request: Request) -> Optional[str]:
        user = request.session.get("user")
        return user if is_valid_username(user) else None

    @app.get("/admin")
    def admin_page():
        return FileResponse(os.path.join(static_dir, "admin.html"))

    @app.get("/admin/api/status")
    def status(request: Request):
        user = session_user(request)
        setup_needed = admin.setup_needed()
        is_admin = bool(user) and not setup_needed and admin.is_admin(user)
        return {
            "user": user,
            "setup_needed": setup_needed,
            "setup_unlocked": setup_needed and request.session.get("setup_ok") is True,
            "is_admin": is_admin,
            "can_sign_in": admin.login_client() is not None,
            "app": admin.app_public() if is_admin else None,
            "public_url": settings.public_url,
        }

    @app.post("/admin/api/setup-code")
    def setup_code(body: SetupCodeBody, request: Request):
        if not admin.setup_needed():
            raise HTTPException(status_code=409, detail="the GitHub App already exists")
        if not admin.check_setup_code(body.code):
            raise HTTPException(status_code=403, detail="wrong setup code")
        request.session["setup_ok"] = True
        return {"ok": True}

    @app.post("/admin/api/github-app/manifest")
    def manifest(body: ManifestBody, request: Request):
        if not admin.setup_needed():
            raise HTTPException(status_code=409, detail="the GitHub App already exists")
        if not request.session.get("setup_ok"):
            raise HTTPException(status_code=403, detail="enter the setup code first")
        state = secrets.token_urlsafe(32)
        try:
            action, manifest_doc = admin.manifest(body.owner_type, body.org.strip(), body.name.strip(), state)
        except GitHubAppError as e:
            raise HTTPException(status_code=400, detail=str(e))
        request.session["manifest_state"] = state
        return {"action": action, "manifest": json.dumps(manifest_doc)}

    def back_to_admin(**query):
        suffix = ("?" + urllib.parse.urlencode(query)) if query else ""
        return RedirectResponse("/admin" + suffix, status_code=302)

    @app.get("/admin/github-app/created")
    def created(request: Request, code: str = "", state: str = ""):
        expected = request.session.pop("manifest_state", None)
        if not expected or not state or not hmac.compare_digest(expected, state) or not code:
            return back_to_admin(error="state")
        if not request.session.get("setup_ok") or not admin.setup_needed():
            return back_to_admin(error="setup")
        try:
            admin.complete(code)
        except Exception:
            log.exception("creating the GitHub App from the manifest failed")
            return back_to_admin(error="conversion")
        # Sign in through the new App right away: that tells us who the
        # first admin is, and proves the App's sign-in works.
        return RedirectResponse("/login?next=/admin", status_code=302)

    @app.get("/admin/github-app/installed")
    def installed():
        # GitHub sends people here after they install the App or change its
        # repos. Nothing to trust in the query: the admin page re-reads the
        # installations from GitHub.
        return back_to_admin(installed="1")
