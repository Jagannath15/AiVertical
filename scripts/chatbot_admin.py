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
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

from scripts import chatbot_llm
from scripts.chatbot_auth import exchange_code_for_username, is_valid_username
from scripts.github_app import (GitHubAppClient, GitHubAppError, build_manifest, convert_manifest,
                                install_url, is_public, is_valid_app_name, manifest_form_action)
from scripts.jenkins_sync import build_payload, job_name
from scripts.jenkins_sync import sync as _default_sync

log = logging.getLogger("chatbot")

APP_KEY = "github_app"                  # public fields
APP_SECRETS_KEY = "github_app.secrets"  # client_secret + private key, encrypted
ADMINS_KEY = "admin.users"
REPOS_KEY = "repos"                     # repo_id -> {"review": bool, "chat": bool}
LAST_SYNC_KEY = "jenkins.last_sync"
LLM_KEY = "llm"                         # base_url, model, api_key, allow_cloud; encrypted
HEALTH_TIMEOUT_SECONDS = 20
ADMIN_CACHE_SECONDS = 5 * 60
ADMIN_FAILED_CHECK_CACHE_SECONDS = 60
MAX_REPOS_CHECKED = 50

# Error keys the admin page turns into messages. Only these keys ever go into
# the URL, never GitHub's raw text.
ERRORS = {"state", "setup", "conversion"}


class AdminBackend:
    def __init__(self, store, settings, client_factory=GitHubAppClient, convert=convert_manifest,
                 exchange=exchange_code_for_username, clock=time.monotonic,
                 jenkins=None, jenkins_sync=None, jenkins_public_url=""):
        self._store = store
        self._settings = settings
        self._jenkins = jenkins                  # jenkins_sync.JenkinsClient, or None
        self._jenkins_sync = jenkins_sync or _default_sync
        self.jenkins_public_url = jenkins_public_url.rstrip("/")
        self._client_factory = client_factory
        self._convert = convert
        self._exchange = exchange
        self._clock = clock
        self.index_jobs = None  # chatbot_index_jobs.IndexJobs, set by the server
        self.count_collections = None  # () -> int, asks Qdrant; set by the server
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
                self._client = self._client_factory(app["id"], self._store.get(APP_SECRETS_KEY)["pem"],
                                                    app["owner"])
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
        # Members of an organization can sign in through its private App.
        return action, build_manifest(self._settings.public_url, name, public=owner_type == "user")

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
        """(client_id, client_secret) to sign in with: the OAuth App from .env if
        there is one, since every GitHub account can use it, else the GitHub
        App's (a private one only lets its owner in), else None."""
        if self._settings.oauth_client_id and self._settings.oauth_client_secret:
            return self._settings.oauth_client_id, self._settings.oauth_client_secret
        app = self.app_config()
        if app:
            return app["client_id"], self._store.get(APP_SECRETS_KEY)["client_secret"]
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

    # --- repositories and Jenkins ---

    def repo_settings(self) -> dict:
        return self._store.get(REPOS_KEY, {})

    def chat_repos(self) -> set:
        """Repos switched on for the chatbot here (not the ones in REPOS)."""
        if not self.app_config():
            return set()
        return {r for r, v in self.repo_settings().items() if v.get("chat")}

    def index_status(self) -> dict:
        repos = self.chat_repos() | set(self._settings.normalized_repos)
        return {r: self.index_jobs.status(r) for r in repos} if self.index_jobs else {}

    def repo_list(self) -> list:
        """Every repo the App is installed on, with its settings. A repo
        removed from the installation on GitHub simply drops off the list."""
        installed = self.client().installed_repos()
        config = self.repo_settings()
        in_env = set(self._settings.normalized_repos)
        index = self.index_status()
        out = []
        for repo_id in sorted(installed):
            review = bool(config.get(repo_id, {}).get("review"))
            out.append({
                "id": repo_id,
                "review": review,
                "chat": bool(config.get(repo_id, {}).get("chat")) or repo_id in in_env,
                "chat_locked": repo_id in in_env,  # REPOS in .env keeps it on
                "index": index.get(repo_id),
                "job_url": f"{self.jenkins_public_url}/job/{job_name(repo_id)}/"
                if review and self.jenkins_public_url else None,
            })
        return out

    def save_repos(self, changes: dict) -> dict:
        installed = self.client().installed_repos()
        unknown = [r for r in changes if r.lower() not in installed]
        if unknown:
            raise ValueError(f"the GitHub App isn't installed on: {', '.join(sorted(unknown))}")
        config = self.repo_settings()
        chat_before = self.chat_repos()
        review_changed = False
        for repo_id, values in changes.items():
            repo = config.setdefault(repo_id.lower(), {})
            for key in ("review", "chat"):
                if values.get(key) is not None:
                    changed = bool(repo.get(key)) != bool(values[key])
                    review_changed = review_changed or (changed and key == "review")
                    repo[key] = bool(values[key])
        self._store.set(REPOS_KEY, config)
        if self.index_jobs:
            chat = self.chat_repos()
            for repo_id in sorted(chat - chat_before):
                self.index_jobs.enqueue(repo_id)
            for repo_id in sorted(chat_before - chat):
                self.index_jobs.discard(repo_id)
        last = self.last_sync()
        if review_changed or (last and not last["ok"]):
            return self.sync_jenkins(installed)
        return last

    def sync_jenkins(self, installed: dict = None) -> dict:
        """Makes Jenkins match the settings. The outcome is stored, so the
        page can show the last sync even after a reload."""
        if installed is None:
            try:
                installed = self.client().installed_repos()
            except Exception:
                log.exception("listing the GitHub App's repositories failed")
                return self._synced({"ok": False, "message": "Couldn't list the App's repositories on GitHub."})
        if self._jenkins is None:
            outcome = {"ok": False, "message": "Jenkins isn't connected: set JENKINS_ADMIN_PASSWORD "
                                               "for the chatbot service."}
        else:
            review = [r for r, v in self.repo_settings().items() if v.get("review") and r in installed]
            app = self.app_config()
            try:
                payload = build_payload(app["id"], self._store.get(APP_SECRETS_KEY)["pem"], review,
                                        self._settings.reindex_secret, llm=self._store.get(LLM_KEY))
                result = self._jenkins_sync(self._jenkins, payload)
                ok = not result.get("errors")
                outcome = {"ok": ok, "result": result,
                           "message": "Jenkins is up to date." if ok else "; ".join(result["errors"])}
            except Exception as e:
                log.exception("Jenkins sync failed")
                outcome = {"ok": False, "message": f"Couldn't reach Jenkins: {type(e).__name__}"}
        return self._synced(outcome)

    def _synced(self, outcome: dict) -> dict:
        outcome["at"] = time.time()
        self._store.set(LAST_SYNC_KEY, outcome)
        return outcome

    def last_sync(self) -> Optional[dict]:
        return self._store.get(LAST_SYNC_KEY)

    # --- AI model ---

    def llm_config(self) -> dict:
        """What to call the AI with: the admin page's settings, else .env's."""
        return self._store.get(LLM_KEY) or self._settings.llm_config

    def llm_view(self) -> dict:
        """The settings without the key."""
        config = self.llm_config()
        return {"base_url": config.get("base_url", ""), "model": config.get("model", ""),
                "allow_cloud": bool(config.get("allow_cloud")), "has_key": bool(config.get("api_key")),
                "source": "page" if self._store.get(LLM_KEY) else "env"}

    def resolve_llm(self, base_url: str, model: str, api_key: str, allow_cloud: bool) -> dict:
        return chatbot_llm.resolve(base_url, model, api_key, allow_cloud, self.llm_config())

    def save_llm(self, config: dict) -> dict:
        """Used by the chatbot from the next question on, and by Jenkins from
        the next build on."""
        self._store.set(LLM_KEY, config, secret=True)
        return self.sync_jenkins()

    # --- health ---

    def _check_github(self):
        count = len(self.client().installed_repos())
        if not count:
            return "warn", "Connected, but the App isn't installed on any repository."
        return "ok", f"The App can reach {count} repositor{'y' if count == 1 else 'ies'}"

    def _check_sign_in(self):
        app = self.app_config()
        if (self._settings.oauth_client_id and self._settings.oauth_client_secret) or is_public(app["slug"]):
            return "ok", "Open to any GitHub account. People only see repositories they can open on GitHub."
        who = f"members of {app['owner']}" if app.get("owner_type") == "Organization" else app["owner"]
        return "warn", (f"Only {who} can sign in; others get a 404 from GitHub. To let them in, open the App's "
                        "settings on GitHub, then Advanced, then “Make public”.")

    def _check_jenkins(self):
        if self._jenkins is None:
            return "warn", "Not connected: set JENKINS_ADMIN_PASSWORD for the chatbot service."
        jobs = self._jenkins.count_jobs()
        last = self.last_sync()
        if last and not last["ok"]:
            return "error", "Running, but the last sync failed. Use “Sync Jenkins again” under Repositories."
        return "ok", f"Running, {jobs} review job{'' if jobs == 1 else 's'}"

    def _check_qdrant(self):
        self.count_collections()
        return "ok", "Running"

    def _check_indexing(self):
        status = self.index_status()
        states = [(s or {}).get("state") for s in status.values()]
        failed = sorted(r for r, s in status.items() if s and s["state"] == "failed")
        if failed:
            return "error", f"Failed for {', '.join(failed)}. See the chatbot's log."
        busy = sum(s in ("queued", "indexing") for s in states)
        if busy:
            return "ok", f"Working on {busy} of {len(states)}"
        if not states:
            return "ok", "No repository switched on for the chatbot"
        return "ok", f"{states.count('ready')} of {len(states)} ready"

    def health(self) -> list:
        """One entry per part of the platform, checked at the same time."""
        checks = [
            ("GitHub App", self._check_github, "GitHub didn't answer, or refused the App."),
            ("Sign-in", self._check_sign_in, "GitHub didn't say whether others can sign in."),
            ("Jenkins", self._check_jenkins, "Jenkins didn't answer, or refused the password."),
            ("AI model", lambda: chatbot_llm.check(self.llm_config()), "The check failed."),
            ("Search database", self._check_qdrant, "Qdrant didn't answer. The chatbot can't search."),
            ("Chatbot index", self._check_indexing, "The check failed."),
        ]
        pool = ThreadPoolExecutor(len(checks))
        deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
        futures = [pool.submit(check) for _, check, _ in checks]
        out = []
        for (name, _, failed), future in zip(checks, futures):
            try:
                state, detail = future.result(timeout=max(0, deadline - time.monotonic()))
            except Exception:
                log.warning("health check failed: %s", name, exc_info=True)
                state, detail = "error", failed
            out.append({"name": name, "state": state, "detail": detail})
        pool.shutdown(wait=False)
        return out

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


class RepoSettingsBody(BaseModel):
    # None = leave as it is
    review: Optional[bool] = None
    chat: Optional[bool] = None


class ReposBody(BaseModel):
    repos: dict[str, RepoSettingsBody]


class LLMBody(BaseModel):
    base_url: str
    model: str
    api_key: str = ""  # blank = keep the saved one (same server only)
    allow_cloud: bool = False


def register_admin_routes(app, settings, admin: AdminBackend, static_dir: str) -> None:

    def session_user(request: Request) -> Optional[str]:
        user = request.session.get("user")
        return user if is_valid_username(user) else None

    def require_admin(request: Request) -> str:
        user = session_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="not logged in")
        if admin.setup_needed() or not admin.is_admin(user):
            raise HTTPException(status_code=403, detail="admins only")
        return user

    def repos_view() -> dict:
        try:
            repos = admin.repo_list()
        except Exception:
            log.exception("listing the GitHub App's repositories failed")
            raise HTTPException(status_code=502, detail="Couldn't list the App's repositories on GitHub. Try again.")
        listed = {r["id"] for r in repos}
        return {"repos": repos, "last_sync": admin.last_sync(), "jenkins_url": admin.jenkins_public_url or None,
                # Indexed with CHATBOT_CLONE_TOKEN, and not covered by the App.
                "env_repos": [r for r in settings.normalized_repos if r not in listed]}

    @app.get("/admin/api/index-status")
    def index_status(request: Request):
        require_admin(request)
        return {"index": admin.index_status()}

    @app.get("/admin/api/repos")
    def get_repos(request: Request):
        require_admin(request)
        return repos_view()

    @app.post("/admin/api/repos")
    def save_repos(body: ReposBody, request: Request):
        user = require_admin(request)
        try:
            admin.save_repos({k: v.model_dump(exclude_none=True) for k, v in body.repos.items()})
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        log.info("%s changed repository settings: %s", user,
                 {k: v.model_dump(exclude_none=True) for k, v in body.repos.items()})
        return repos_view()

    @app.post("/admin/api/sync")
    def resync(request: Request):
        require_admin(request)
        admin.sync_jenkins()
        return repos_view()

    def resolve_llm(body: LLMBody) -> dict:
        try:
            return admin.resolve_llm(body.base_url, body.model, body.api_key, body.allow_cloud)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/admin/api/llm")
    def get_llm(request: Request):
        require_admin(request)
        return admin.llm_view()

    @app.post("/admin/api/llm")
    def save_llm(body: LLMBody, request: Request):
        user = require_admin(request)
        config = resolve_llm(body)
        last_sync = admin.save_llm(config)
        log.info("%s set the AI model to %s at %s", user, config["model"], config["base_url"])
        return {"llm": admin.llm_view(), "last_sync": last_sync}

    @app.post("/admin/api/llm/test")
    def test_llm(body: LLMBody, request: Request):
        require_admin(request)
        return chatbot_llm.try_chat(resolve_llm(body))

    @app.get("/admin/api/health")
    def health(request: Request):
        require_admin(request)
        return {"checks": admin.health()}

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
