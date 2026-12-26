"""Runs the chatbot: public app on CHATBOT_PORT, internal reindex app on
CHATBOT_INTERNAL_PORT, both in ONE process. One process matters: each repo's
CodeGraphContext store is an embedded DB, and the design doc relies on only
the chatbot's own process ever touching it (indexing and querying alike).

    python -m scripts.chatbot_server
"""
import asyncio
import logging
import os
import threading
import time

from scripts.chatbot_app import Services, Settings, create_internal_app, create_public_app
from scripts.chatbot_auth import PermissionCache, exchange_code_for_username

# GITHUB_OAUTH_CLIENT_ID/SECRET are optional: the admin page's GitHub App
# handles sign-in once it exists.
_REQUIRED = (
    "REPOS",
    "CHATBOT_CLONE_TOKEN",
    "CHATBOT_PUBLIC_URL",
    "CHATBOT_SESSION_SECRET",
)
MIN_SESSION_SECRET_CHARS = 32


def load_settings(env=os.environ) -> Settings:
    missing = [k for k in _REQUIRED if not env.get(k, "").strip()]
    if missing:
        raise SystemExit(f"missing required environment variables: {', '.join(missing)}")
    if len(env["CHATBOT_SESSION_SECRET"]) < MIN_SESSION_SECRET_CHARS:
        raise SystemExit(f"CHATBOT_SESSION_SECRET must be at least {MIN_SESSION_SECRET_CHARS} characters")

    from scripts.chatbot_indexer import _validate_repo_id
    repos = [_validate_repo_id(r.strip()) for r in env["REPOS"].split(",") if r.strip()]

    return Settings(
        repos=repos,
        oauth_client_id=env.get("GITHUB_OAUTH_CLIENT_ID", "").strip(),
        oauth_client_secret=env.get("GITHUB_OAUTH_CLIENT_SECRET", "").strip(),
        public_url=env["CHATBOT_PUBLIC_URL"],
        session_secret=env["CHATBOT_SESSION_SECRET"],
        reindex_secret=env.get("CHATBOT_REINDEX_SECRET", ""),
        llm_config={
            "base_url": env.get("LLM_BASE_URL", ""),
            "model": env.get("LLM_MODEL", ""),
            "api_key": env.get("LLM_API_KEY", ""),
            "allow_cloud": env.get("LLM_ALLOW_CLOUD", "false").lower() == "true",
        },
    )


def build_services(settings: Settings, env=os.environ) -> Services:
    from qdrant_client import QdrantClient

    from scripts.chatbot_embed import embed_texts
    from scripts.chatbot_graph import query_repo_graph
    from scripts.chatbot_indexer import reindex_repo
    from scripts.chatbot_qdrant import search_chunks

    token = env["CHATBOT_CLONE_TOKEN"]
    clone_root = env.get("CHATBOT_CLONE_ROOT", "/app/repos")
    graph_dir = env.get("CHATBOT_GRAPH_DIR", "/app/graphs")
    qdrant = QdrantClient(host=env.get("QDRANT_HOST", "qdrant"), port=int(env.get("QDRANT_PORT", "6333")))
    permissions = PermissionCache(settings.normalized_repos, token)

    def exchange_code(code):
        return exchange_code_for_username(
            code, settings.oauth_client_id, settings.oauth_client_secret, settings.redirect_uri)

    def clone_dir_for(repo_id):
        return os.path.join(clone_root, repo_id.replace("/", "__"))

    def reindex(repo_id):
        return reindex_repo(repo_id, token, clone_dir_for(repo_id), graph_dir, qdrant)

    return Services(
        allowed_repos=permissions.allowed_repos,
        invalidate_permissions=permissions.invalidate,
        exchange_code=exchange_code,
        embed_question=lambda text: embed_texts([text])[0],
        search=lambda repo_id, vector, limit: search_chunks(qdrant, repo_id, vector, limit),
        graph_query=lambda repo_id, kind, ident: query_repo_graph(
            repo_id, graph_dir, kind, ident, repo_path=clone_dir_for(repo_id)),
        reindex=reindex,
    )


def build_admin(settings: Settings, env=os.environ):
    from scripts.chatbot_admin import AdminBackend
    from scripts.chatbot_store import SettingsStore

    data_dir = env.get("CHATBOT_DATA_DIR", "/app/data")
    os.makedirs(data_dir, exist_ok=True)
    store = SettingsStore(os.path.join(data_dir, "settings.db"), settings.session_secret)
    jenkins = None
    if env.get("JENKINS_ADMIN_PASSWORD", "").strip():
        from scripts.jenkins_sync import JenkinsClient
        jenkins = JenkinsClient(env.get("JENKINS_INTERNAL_URL", "http://jenkins:8080"),
                                env.get("JENKINS_ADMIN_USER", "admin"), env["JENKINS_ADMIN_PASSWORD"].strip())
    admin = AdminBackend(store, settings, jenkins=jenkins,
                         jenkins_public_url=env.get("JENKINS_URL", "http://localhost:8080"))
    if admin.setup_code:
        # Like Jenkins' initial admin password: only someone who can read
        # this server's logs can start setup.
        logging.getLogger("chatbot").warning(
            "Admin setup code: %s  (enter it at %s/admin to create the GitHub App)",
            admin.setup_code, settings.public_url.rstrip("/"))
    return admin


def index_all_on_start(repos, reindex, attempts: int = 5, first_delay: float = 5.0, sleep=time.sleep) -> dict:
    """Indexes every configured repo once at startup, so a fresh deployment
    answers questions without anyone calling the reindex endpoint by hand.
    Qdrant may still be booting (compose's depends_on doesn't wait for it to
    be ready), so each repo is retried with backoff: 5, 10, 20, 40 s. A repo
    that still fails is logged and left for the next merge-to-main trigger.
    Returns {repo_id: stats dict, or None if it failed}."""
    log = logging.getLogger("chatbot")
    results = {}
    for repo_id in repos:
        delay = first_delay
        for attempt in range(1, attempts + 1):
            try:
                results[repo_id] = reindex(repo_id)
                log.info("startup index %s finished: %s", repo_id, results[repo_id])
                break
            except Exception as e:
                if attempt == attempts:
                    log.error("startup index %s failed after %d attempts: %s", repo_id, attempts, e)
                    results[repo_id] = None
                else:
                    log.warning("startup index %s attempt %d failed (%s), retrying in %.0fs",
                                repo_id, attempt, e, delay)
                    sleep(delay)
                    delay *= 2
    return results


async def _serve(public_app, internal_app, public_port: int, internal_port: int) -> None:
    import uvicorn

    servers = [
        uvicorn.Server(uvicorn.Config(public_app, host="0.0.0.0", port=public_port, proxy_headers=False)),
        uvicorn.Server(uvicorn.Config(internal_app, host="0.0.0.0", port=internal_port)),
    ]
    await asyncio.gather(*(s.serve() for s in servers))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    if not settings.reindex_secret:
        logging.warning("CHATBOT_REINDEX_SECRET is unset - the reindex endpoint will refuse every request")
    services = build_services(settings)
    admin = build_admin(settings)
    if os.environ.get("CHATBOT_INDEX_ON_START", "true").lower() == "true":
        # Background thread: the web UI is up immediately; questions about a
        # repo get answers once its first index finishes (see the logs).
        threading.Thread(target=index_all_on_start, args=(settings.normalized_repos, services.reindex),
                         name="startup-index", daemon=True).start()
    asyncio.run(_serve(
        create_public_app(settings, services, admin),
        create_internal_app(settings, services),
        int(os.environ.get("CHATBOT_PORT", "3000")),
        int(os.environ.get("CHATBOT_INTERNAL_PORT", "8001")),
    ))


if __name__ == "__main__":
    main()
