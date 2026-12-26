"""Runs the chatbot: public app on CHATBOT_PORT, internal reindex app on
CHATBOT_INTERNAL_PORT, both in ONE process. One process matters: each repo's
CodeGraphContext store is an embedded DB, and the design doc relies on only
the chatbot's own process ever touching it (indexing and querying alike).

    python -m scripts.chatbot_server
"""
import asyncio
import logging
import os

from scripts.chatbot_app import Services, Settings, create_internal_app, create_public_app
from scripts.chatbot_auth import (GRANTING_PERMISSIONS, PermissionCache, exchange_code_for_username,
                                  has_repo_access)

# GITHUB_OAUTH_CLIENT_ID/SECRET, REPOS and CHATBOT_CLONE_TOKEN are optional:
# the admin page's GitHub App handles sign-in and repository access.
_REQUIRED = (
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
    repos = [_validate_repo_id(r.strip()) for r in env.get("REPOS", "").split(",") if r.strip()]
    if repos and not env.get("CHATBOT_CLONE_TOKEN", "").strip():
        raise SystemExit("REPOS needs CHATBOT_CLONE_TOKEN to read those repositories. Set it, or leave REPOS "
                         "blank and choose repositories on the admin page.")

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


def build_services(settings: Settings, admin=None, env=os.environ):
    """(Services, IndexJobs). Repos switched on at /admin are read through the
    GitHub App; repos in REPOS keep using CHATBOT_CLONE_TOKEN."""
    from qdrant_client import QdrantClient

    from scripts.chatbot_clone import head_commit, list_files
    from scripts.chatbot_embed import embed_texts
    from scripts.chatbot_graph import query_repo_graph
    from scripts.chatbot_index_jobs import IndexJobs
    from scripts.chatbot_indexer import reindex_repo, remove_repo
    from scripts.chatbot_qdrant import search_chunks

    pat = env.get("CHATBOT_CLONE_TOKEN", "").strip()
    clone_root = env.get("CHATBOT_CLONE_ROOT", "/app/repos")
    graph_dir = env.get("CHATBOT_GRAPH_DIR", "/app/graphs")
    qdrant = QdrantClient(host=env.get("QDRANT_HOST", "qdrant"), port=int(env.get("QDRANT_PORT", "6333")))

    def app_repos():
        return admin.chat_repos() if admin is not None else set()

    def configured_repos():
        return set(settings.normalized_repos) | app_repos()

    def check_access(repo_id, username, token):
        if repo_id not in app_repos():
            return has_repo_access(repo_id, username, token)
        client = admin.client()
        try:
            permission = client.repo_permission(repo_id, username, client.installation_for(repo_id))
        except Exception:
            return None  # treated as no access, and re-checked soon
        return None if permission is None else permission in GRANTING_PERMISSIONS

    permissions = PermissionCache(configured_repos, pat, check=check_access)

    def exchange_code(code):
        return exchange_code_for_username(
            code, settings.oauth_client_id, settings.oauth_client_secret, settings.redirect_uri)

    def clone_dir_for(repo_id):
        return os.path.join(clone_root, repo_id.replace("/", "__"))

    def reindex(repo_id):
        token = admin.client().clone_token(repo_id) if repo_id in app_repos() else pat
        stats = reindex_repo(repo_id, token, clone_dir_for(repo_id), graph_dir, qdrant)
        return {**stats, "commit": head_commit(clone_dir_for(repo_id))}

    jobs = IndexJobs(
        reindex,
        remove=lambda repo_id: remove_repo(repo_id, clone_dir_for(repo_id), graph_dir, qdrant),
        enabled=lambda repo_id: repo_id in configured_repos())
    if admin is not None:
        admin.index_jobs = jobs
        admin.count_collections = lambda: len(qdrant.get_collections().collections)
        jobs.start_checking(app_repos, lambda repo_id: admin.client().head_commit(repo_id),
                            lambda repo_id: head_commit(clone_dir_for(repo_id)))

    return Services(
        allowed_repos=permissions.allowed_repos,
        invalidate_permissions=permissions.invalidate,
        exchange_code=exchange_code,
        embed_question=lambda text: embed_texts([text])[0],
        search=lambda repo_id, vector, limit: search_chunks(qdrant, repo_id, vector, limit),
        graph_query=lambda repo_id, kind, ident: query_repo_graph(
            repo_id, graph_dir, kind, ident, repo_path=clone_dir_for(repo_id)),
        reindex=jobs.enqueue,
        configured_repos=configured_repos,
        repo_files=lambda repo_id: list_files(clone_dir_for(repo_id)),
    ), jobs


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
    admin = build_admin(settings)
    services, jobs = build_services(settings, admin)
    if os.environ.get("CHATBOT_INDEX_ON_START", "true").lower() == "true":
        # Runs in the background: the web UI is up immediately; questions about
        # a repo get answers once its first index finishes (see the logs).
        for repo_id in sorted(services.configured_repos()):
            jobs.enqueue(repo_id)
    jobs.start()
    asyncio.run(_serve(
        create_public_app(settings, services, admin),
        create_internal_app(settings, services),
        int(os.environ.get("CHATBOT_PORT", "3000")),
        int(os.environ.get("CHATBOT_INTERNAL_PORT", "8001")),
    ))


if __name__ == "__main__":
    main()
