"""FastAPI apps for the code chatbot.

Two apps, served on two ports by scripts/chatbot_server.py:
- public:   login/logout, the chat page, /api/me, /api/ask
- internal: POST /internal/reindex/{owner}/{repo} - its port is never
            published by docker-compose (design doc: the reindex trigger
            must only be reachable inside the docker network). Putting it
            on a separate app, not just a separate route, means a reverse
            proxy or port mapping in front of the public app can't expose it
            by accident.

Every external effect (GitHub, Qdrant, embeddings, CodeGraphContext, LLM,
reindexing) is injected via `Services`, so the access-control logic here is
tested without any network.
"""
import hmac
import json
import logging
import os
import secrets
from dataclasses import dataclass, field
from typing import Callable, Optional

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from scripts.chatbot_answer import MAX_QUESTION_CHARS, MODES, answer_question, classify_question, stream_answer
from scripts.chatbot_auth import authorize_url, is_valid_username

log = logging.getLogger("chatbot")

# Served at /static/<name>. "no-cache" = ask every time, so a page never runs
# with an older version of its script after an update.
STATIC_FILES = {"theme.css": "text/css", "city.js": "text/javascript"}
STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "chatbot", "static")
SESSION_MAX_AGE_SECONDS = 8 * 60 * 60
SEARCH_LIMIT = 8
# Where /login may send people back to afterwards. A fixed list, so the
# parameter can't be used to redirect to another site.
LOGIN_NEXT_PATHS = ("/", "/admin")


@dataclass
class Settings:
    repos: list
    public_url: str
    session_secret: str
    # The OAuth App from .env. Optional: once the admin page has created the
    # GitHub App, sign-in uses that App instead.
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    reindex_secret: str = ""
    llm_config: dict = field(default_factory=dict)

    @property
    def redirect_uri(self) -> str:
        return self.public_url.rstrip("/") + "/oauth/callback"

    @property
    def normalized_repos(self) -> list:
        return [r.strip().lower() for r in self.repos if r.strip()]


@dataclass
class Services:
    allowed_repos: Callable[[str], set]            # username -> repo_ids
    invalidate_permissions: Callable[[str], None]  # username -> None
    exchange_code: Callable[[str], Optional[str]]  # oauth code -> username
    embed_question: Callable[[str], list]          # text -> vector
    search: Callable[[str, list, int], list]       # repo_id, vector, limit -> chunks
    graph_query: Callable[[str, str, str], Optional[str]]  # repo_id, kind, ident
    reindex: Callable[[str], object]               # repo_id -> queued or done
    llm: Optional[Callable] = None
    llm_stream: Optional[Callable] = None
    # Repos open to questions right now; None = Settings.repos, fixed.
    configured_repos: Optional[Callable[[], set]] = None
    repo_files: Optional[Callable[[str], dict]] = None  # repo_id -> chatbot_clone.list_files()


class AskRequest(BaseModel):
    repo_id: str
    question: str
    mode: str = "explain"


def _configured(settings: Settings, services: Services) -> set:
    return set(services.configured_repos() if services.configured_repos else settings.normalized_repos)


def _current_user(request: Request) -> str:
    user = request.session.get("user")
    if not is_valid_username(user):
        raise HTTPException(status_code=401, detail="not logged in")
    return user


def create_public_app(settings: Settings, services: Services, admin=None) -> FastAPI:
    """`admin` (scripts.chatbot_admin.AdminBackend) adds the admin page and
    lets sign-in use the GitHub App. Without it, sign-in uses the .env
    OAuth App only."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="chatbot_session",
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="lax",
        https_only=settings.public_url.startswith("https://"),
    )

    # Asked per question, so a change on the admin page applies at once.
    llm_config = admin.llm_config if admin is not None else (lambda: settings.llm_config)

    def user_repos(user: str) -> set:
        # Intersection, recomputed per request: a repo switched off
        # stops being askable immediately, whatever the cache says.
        return set(services.allowed_repos(user)) & _configured(settings, services)

    @app.get("/healthz")
    def healthz():
        # Liveness only (used by docker-compose's healthcheck): no auth, no
        # dependency calls, nothing about repos or users.
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    @app.get("/static/{name}")
    def static_file(name: str):
        if name not in STATIC_FILES:
            raise HTTPException(status_code=404)
        return FileResponse(os.path.join(STATIC_DIR, name), media_type=STATIC_FILES[name],
                            headers={"Cache-Control": "no-cache"})

    @app.get("/login")
    def login(request: Request, next: str = "/"):
        if admin is not None:
            client = admin.login_client()
            client_id = client[0] if client else ""
        else:
            client_id = settings.oauth_client_id
        if not client_id:
            raise HTTPException(status_code=503,
                                detail="Sign-in isn't set up yet: an admin needs to create the GitHub App at /admin")
        state = secrets.token_urlsafe(32)
        request.session["oauth_state"] = state
        request.session["login_next"] = next if next in LOGIN_NEXT_PATHS else "/"
        return RedirectResponse(authorize_url(client_id, settings.redirect_uri, state), status_code=302)

    @app.get("/oauth/callback")
    def oauth_callback(request: Request, code: str = "", state: str = ""):
        expected = request.session.pop("oauth_state", None)
        if not expected or not state or not hmac.compare_digest(expected, state) or not code:
            raise HTTPException(status_code=400, detail="invalid OAuth state")
        username = admin.exchange_code(code) if admin is not None else services.exchange_code(code)
        if not username:
            raise HTTPException(status_code=401, detail="GitHub login failed")
        next_path = request.session.get("login_next", "/")
        setup_unlocked = bool(request.session.get("setup_ok"))
        request.session.clear()
        request.session["user"] = username
        # A fresh login always re-checks access instead of trusting an
        # older cache entry.
        services.invalidate_permissions(username)
        if admin is not None:
            admin.on_login(username, setup_unlocked)
        return RedirectResponse(next_path if next_path in LOGIN_NEXT_PATHS else "/", status_code=302)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return Response(status_code=204)

    @app.get("/api/me")
    def me(request: Request):
        user = _current_user(request)
        return {"user": user, "repos": sorted(user_repos(user))}

    @app.get("/api/files")
    def files(repo_id: str, request: Request):
        repo_id = repo_id.strip().lower()
        if repo_id not in user_repos(_current_user(request)):
            raise HTTPException(status_code=403, detail="no access to this repository")
        return services.repo_files(repo_id) if services.repo_files else {"files": [], "total": 0}

    def prepare(body: AskRequest, request: Request) -> dict:
        """Login, input and per-repo access checks, then retrieval - shared
        by both ask endpoints so they can never drift apart. Raises
        HTTPException, so the streaming endpoint fails with a real status
        code before any streamed byte is sent."""
        user = _current_user(request)
        question = body.question.strip()
        if not question or len(question) > MAX_QUESTION_CHARS:
            raise HTTPException(status_code=400, detail=f"question must be 1-{MAX_QUESTION_CHARS} characters")
        mode = body.mode if body.mode in MODES else "explain"

        repo_id = body.repo_id.strip().lower()
        # Server-side check on EVERY request, before any Qdrant/graph access -
        # the client-supplied repo_id is never trusted.
        if repo_id not in user_repos(user):
            raise HTTPException(status_code=403, detail="no access to this repository")

        try:
            vector = services.embed_question(question)
            chunks = services.search(repo_id, vector, SEARCH_LIMIT)
        except Exception:
            log.exception("retrieval failed for %s", repo_id)
            raise HTTPException(status_code=503, detail="search is unavailable, try again later")

        graph_text = None
        structural = classify_question(question)
        if structural:
            graph_text = services.graph_query(repo_id, *structural)
        return {"repo_id": repo_id, "question": question, "mode": mode,
                "chunks": chunks, "graph_text": graph_text}

    @app.post("/api/ask")
    def ask(body: AskRequest, request: Request):
        p = prepare(body, request)
        kwargs = {"llm": services.llm} if services.llm else {}
        result = answer_question(p["question"], p["chunks"], p["graph_text"], p["mode"],
                                 llm_config(), **kwargs)
        result["repo_id"] = p["repo_id"]
        result["used_graph"] = p["graph_text"] is not None
        return result

    @app.post("/api/ask/stream")
    def ask_stream(body: AskRequest, request: Request):
        p = prepare(body, request)
        kwargs = {"streamer": services.llm_stream} if services.llm_stream else {}

        def ndjson():
            for event in stream_answer(p["question"], p["chunks"], p["graph_text"], p["mode"],
                                       llm_config(), **kwargs):
                if event["type"] == "meta":
                    event.update(repo_id=p["repo_id"], used_graph=p["graph_text"] is not None)
                yield json.dumps(event) + "\n"

        return StreamingResponse(ndjson(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    if admin is not None:
        from scripts.chatbot_admin import register_admin_routes
        register_admin_routes(app, settings, admin, STATIC_DIR)

    return app


def create_internal_app(settings: Settings, services: Services) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def run_reindex(repo_id: str) -> None:
        try:
            services.reindex(repo_id)
            log.info("reindex %s requested", repo_id)
        except Exception:
            log.exception("reindex %s failed", repo_id)

    @app.post("/internal/reindex/{owner}/{repo}", status_code=202)
    def reindex(owner: str, repo: str, background: BackgroundTasks,
                x_reindex_secret: str = Header(default="")):
        # Fail closed: an unset server secret disables the endpoint rather
        # than accepting an empty header.
        if not settings.reindex_secret:
            raise HTTPException(status_code=503, detail="reindex endpoint is not configured")
        if not hmac.compare_digest(x_reindex_secret.encode(), settings.reindex_secret.encode()):
            raise HTTPException(status_code=401, detail="bad reindex secret")
        repo_id = f"{owner}/{repo}".lower()
        if repo_id not in _configured(settings, services):
            raise HTTPException(status_code=404, detail="the chatbot is not enabled for this repository")
        background.add_task(run_reindex, repo_id)
        return {"accepted": repo_id}

    return app
