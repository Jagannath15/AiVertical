"""Check the configuration before the first `docker compose up`.

    python3 scripts/preflight.py            # all checks
    python3 scripts/preflight.py --offline  # skip the GitHub / LLM calls

Reads .env (plus the real environment, which wins), then checks every
setting the stack needs, calls GitHub to confirm each token can do its job,
and checks that the LLM endpoint answers. Each line is OK / WARN / FAIL with
the fix; exit status 1 if anything FAILed. Never prints a secret's value.

Stdlib only, so it runs on the host before anything is installed.
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.ai_review import is_cloud_endpoint  # noqa: E402
from scripts.setup_env import TARGET as ENV_PATH, is_placeholder, parse_env  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JCASC_PATH = os.path.join(ROOT, "jenkins", "casc", "jenkins.yaml")
API = "https://api.github.com"
TIMEOUT = 15
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

OK, WARN, FAIL, SKIP = "OK", "WARN", "FAIL", "SKIP"


class Report:
    def __init__(self):
        self.items = []

    def add(self, status, title, detail=""):
        self.items.append((status, title, detail))

    @property
    def failed(self):
        return any(s == FAIL for s, _, _ in self.items)

    def render(self):
        lines = []
        for status, title, detail in self.items:
            lines.append(f"[{status:<4}] {title}")
            if detail:
                lines.extend("         " + d for d in detail.splitlines())
        counts = {s: sum(1 for i in self.items if i[0] == s) for s in (OK, WARN, FAIL, SKIP)}
        lines.append("")
        lines.append(f"{counts[OK]} ok, {counts[WARN]} warnings, {counts[FAIL]} failed, {counts[SKIP]} skipped")
        return "\n".join(lines)


def http_get(url, token=None, timeout=TIMEOUT):
    """(status, headers, parsed JSON or None). status 0 = network error.
    The single network entry point - tests replace it."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "aivertical-preflight"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            return resp.status, dict(resp.headers), data
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), None
    except Exception:
        return 0, {}, None


# ── Settings in .env ─────────────────────────────────────────────────────────

def check_settings(v: dict, report: Report, jcasc_text: str = None) -> None:
    def val(key):
        value = v.get(key, "")
        return "" if is_placeholder(value) else value

    pw = val("JENKINS_ADMIN_PASSWORD")
    if not pw:
        report.add(FAIL, "JENKINS_ADMIN_PASSWORD is not set", "Run: python3 scripts/setup_env.py")
    elif len(pw) < 12:
        report.add(WARN, "JENKINS_ADMIN_PASSWORD is short", "Use at least 12 characters (setup_env.py generates 32).")
    else:
        report.add(OK, "Jenkins admin password set")

    gh_repo = val("GH_REPO")
    if not _REPO_RE.match(gh_repo):
        report.add(FAIL, "GH_REPO must be org/repo", f"Currently: {gh_repo or '(blank)'}")
    else:
        report.add(OK, f"GH_REPO = {gh_repo}")
        if jcasc_text is not None:
            m = re.search(r"(?:url|remote)\('https://github\.com/([^']+?)(?:\.git)?'\)", jcasc_text)
            if m and m.group(1).lower() != gh_repo.lower():
                report.add(FAIL, "Jenkins job points at a different repo than GH_REPO",
                           f"jenkins/casc/jenkins.yaml clones {m.group(1)}; .env says {gh_repo}.\n"
                           "Edit the remote(...) line in jenkins.yaml, or fix GH_REPO.")

    repos = [r.strip() for r in val("REPOS").split(",") if r.strip()]
    bad = [r for r in repos if not _REPO_RE.match(r)]
    if bad:
        report.add(FAIL, "REPOS must be comma-separated org/repo entries", f"Invalid: {', '.join(bad)}")
    elif not repos:
        report.add(OK, "Chatbot repositories will be chosen on the admin page")
    else:
        report.add(OK, f"Chatbot indexes {len(repos)} repo(s): {', '.join(repos)}")

    required = {
        "CHATBOT_REINDEX_SECRET": "run python3 scripts/setup_env.py to generate it",
    }
    if repos:  # the admin page's GitHub App needs no token here
        required["CHATBOT_CLONE_TOKEN"] = "needed for REPOS: fine-grained read-only PAT (FIRST_RUN step 2)"
    for key, how in required.items():
        if val(key):
            report.add(OK, f"{key} set")
        else:
            report.add(FAIL, f"{key} is not set", how)

    # Sign-in: the admin page's GitHub App, or (older installs) an OAuth App.
    oauth_id, oauth_secret = val("GITHUB_OAUTH_CLIENT_ID"), val("GITHUB_OAUTH_CLIENT_SECRET")
    if oauth_id and oauth_secret:
        report.add(OK, "OAuth App set for sign-in (the admin page's GitHub App replaces it once created)")
    elif oauth_id or oauth_secret:
        report.add(FAIL, "Only one of GITHUB_OAUTH_CLIENT_ID / GITHUB_OAUTH_CLIENT_SECRET is set",
                   "Set both, or leave both blank and create the GitHub App at /admin after starting.")
    else:
        report.add(OK, "Sign-in will use the admin page's GitHub App",
                   "After starting, open /admin with the setup code from: docker compose logs chatbot")

    session = val("CHATBOT_SESSION_SECRET")
    if len(session) < 32:
        report.add(FAIL, "CHATBOT_SESSION_SECRET must be at least 32 characters",
                   "Run: python3 scripts/setup_env.py (the chatbot refuses to start otherwise)")
    else:
        report.add(OK, "Chatbot session secret set")

    public = val("CHATBOT_PUBLIC_URL") or "http://localhost:3000"
    if not re.match(r"^https?://[^/\s]+", public):
        report.add(FAIL, "CHATBOT_PUBLIC_URL must start with http:// or https://", public)
    else:
        port = val("CHATBOT_PORT") or "3000"
        parsed = urllib.parse.urlparse(public)
        detail = f"Register this exact callback in the GitHub OAuth App:\n  {public.rstrip('/')}/oauth/callback"
        if parsed.hostname in ("localhost", "127.0.0.1") and str(parsed.port or "") != port:
            report.add(WARN, "CHATBOT_PUBLIC_URL port differs from CHATBOT_PORT",
                       f"The UI is published on port {port}, but the URL says {parsed.port or 'default'}.\n" + detail)
        else:
            report.add(OK, f"Chatbot URL {public}", detail)


def check_llm_settings(v: dict, report: Report) -> bool:
    """Returns True when LLM calls are enabled (so the endpoint should be probed)."""
    base = v.get("LLM_BASE_URL", "").strip()
    allow = v.get("LLM_ALLOW_CLOUD", "false").strip().lower() == "true"
    if not base or not v.get("LLM_MODEL", "").strip():
        report.add(WARN, "LLM not configured",
                   "AI review will be 'skipped' and the chatbot will only list matching files.")
        return False
    host = urllib.parse.urlparse(base).hostname or ""
    if host in ("localhost", "127.0.0.1", "::1"):
        report.add(FAIL, f"LLM_BASE_URL uses {host}, which inside a container is the container itself",
                   "For an LLM running on this computer use http://host.docker.internal:<port>/v1\n"
                   "(docker-compose.yml already maps host.docker.internal for both containers).")
        return False
    if is_cloud_endpoint(base) and not allow:
        report.add(WARN, f"{host} is a cloud LLM and LLM_ALLOW_CLOUD=false",
                   "AI review will be 'skipped' and the chatbot won't call the LLM.\n"
                   "Set LLM_ALLOW_CLOUD=true to allow it (diffs and retrieved code are sent to the provider).")
        return False
    report.add(OK, f"LLM: {v.get('LLM_MODEL')} at {host} ({'cloud, allowed' if is_cloud_endpoint(base) else 'local/private'})")
    return True


# ── Live checks ──────────────────────────────────────────────────────────────

def check_jenkins_token(v: dict, report: Report, get=http_get) -> None:
    token, repo = v.get("GITHUB_TOKEN", "").strip(), v.get("GH_REPO", "").strip()
    if not token:
        report.add(SKIP, "Jenkins GitHub PAT (GITHUB_TOKEN) not in .env, so not checked",
                   "Optional: add it to .env to verify it before pasting it into Jenkins.")
        return
    status, headers, data = get(f"{API}/repos/{repo}", token)
    if status == 401:
        report.add(FAIL, "Jenkins PAT is invalid or expired", "Create a new classic PAT with the `repo` scope.")
        return
    if status != 200 or not isinstance(data, dict):
        report.add(FAIL, f"Jenkins PAT can't read {repo} (HTTP {status or 'network error'})",
                   "Check the repo name and that the token's owner can access it.")
        return
    scopes = {s.strip() for s in headers.get("X-OAuth-Scopes", headers.get("x-oauth-scopes", "")).split(",") if s.strip()}
    perms = data.get("permissions") or {}
    if token.startswith("ghp_") and "repo" not in scopes:
        report.add(FAIL, "Jenkins PAT lacks the `repo` scope", f"Scopes: {', '.join(sorted(scopes)) or 'none'}")
    elif perms and not perms.get("push"):
        report.add(FAIL, f"Jenkins PAT's user can't write to {repo}",
                   "Posting PR comments and commit statuses needs write access.")
    else:
        report.add(OK, f"Jenkins PAT can read and write {repo}",
                   "Store it in Jenkins twice: github-checkout (Username with password) and github-token (Secret text).")


def check_clone_token(v: dict, report: Report, get=http_get) -> None:
    token = v.get("CHATBOT_CLONE_TOKEN", "").strip()
    repos = [r.strip() for r in v.get("REPOS", "").split(",") if r.strip() and not is_placeholder(r)]
    if not token or not repos:
        report.add(SKIP, "Chatbot clone token not checked (token or REPOS missing)")
        return
    if token.startswith("ghp_"):
        report.add(WARN, "CHATBOT_CLONE_TOKEN is a classic PAT",
                   "Classic tokens reach every repo the user can see. Use a fine-grained, read-only token\n"
                   "limited to the REPOS list (FIRST_RUN step 2).")
    status, _, user = get(f"{API}/user", token)
    if status != 200 or not isinstance(user, dict):
        report.add(FAIL, f"CHATBOT_CLONE_TOKEN is invalid or expired (HTTP {status or 'network error'})")
        return
    login = user.get("login", "")
    for repo in repos:
        status, _, data = get(f"{API}/repos/{repo}", token)
        if status != 200 or not isinstance(data, dict):
            report.add(FAIL, f"Clone token can't read {repo} (HTTP {status or 'network error'})",
                       "Add this repo to the fine-grained token's repository access (Contents: read).")
            continue
        status, _, perm = get(f"{API}/repos/{repo}/collaborators/{login}/permission", token)
        if status != 200:
            report.add(FAIL, f"Clone token can't check collaborator permissions on {repo} (HTTP {status or 'network error'})",
                       "Without this, every user gets 'no access' to this repo (the check fails closed).")
            continue
        if not data.get("private", True):
            report.add(WARN, f"{repo} is public: anyone who can sign in with GitHub can ask about it",
                       "They can also spend your LLM budget. Keep public repos out of REPOS if that matters.")
        else:
            report.add(OK, f"Clone token can read {repo} and check who has access")


def check_llm_endpoint(v: dict, report: Report, get=http_get) -> None:
    base = v["LLM_BASE_URL"].rstrip("/")
    status, _, data = get(f"{base}/models", v.get("LLM_API_KEY", "").strip() or None)
    if status == 200:
        models = [m.get("id") for m in (data or {}).get("data", []) if isinstance(m, dict)]
        if models and v["LLM_MODEL"] not in models:
            report.add(WARN, f"LLM endpoint answers, but doesn't list model {v['LLM_MODEL']}",
                       "Check LLM_MODEL. Some providers don't list every model, so this may be fine.")
        else:
            report.add(OK, "LLM endpoint answers with this key")
    elif status in (401, 403):
        report.add(FAIL, f"LLM endpoint rejected the API key (HTTP {status})", "Check LLM_API_KEY.")
    elif status == 0:
        host = urllib.parse.urlparse(base).hostname
        report.add(WARN if not is_cloud_endpoint(base) else FAIL, f"Can't reach the LLM at {host} from here",
                   "For host.docker.internal / service names this is expected outside Docker; "
                   "otherwise check LLM_BASE_URL.\n"
                   "Ollama on Linux listens on 127.0.0.1 only: start it with OLLAMA_HOST=0.0.0.0 "
                   "so containers can reach it.")
    else:
        report.add(WARN, f"LLM endpoint returned HTTP {status} for /models", "Some servers don't implement /models.")


# ── Local machine ────────────────────────────────────────────────────────────

def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def check_machine(v: dict, report: Report, run=subprocess.run, free=port_free, env_path=ENV_PATH) -> None:
    try:
        out = run(["docker", "compose", "version"], capture_output=True, text=True, timeout=20)
        if out.returncode == 0:
            report.add(OK, out.stdout.strip().splitlines()[0] if out.stdout.strip() else "Docker Compose available")
        else:
            report.add(FAIL, "`docker compose` isn't working", (out.stderr or "").strip()[:300] or "Is Docker running?")
    except (OSError, subprocess.SubprocessError):
        report.add(FAIL, "Docker isn't installed or not on PATH", "Install Docker Desktop (docs/MANUAL_STEPS.md section 0).")

    for port, what in ((8080, "Jenkins UI"), (50000, "Jenkins agents"), (6333, "Qdrant (localhost only)"), (int(v.get("CHATBOT_PORT") or 3000), "chatbot UI")):
        if not free(port):
            report.add(WARN, f"Port {port} ({what}) is already in use",
                       "Fine if it's this stack already running; otherwise stop whatever uses it.")
    if os.path.exists(env_path) and os.name == "posix" and os.stat(env_path).st_mode & 0o077:
        report.add(WARN, ".env is readable by other users", "Run: chmod 600 .env")


def load_values(env_path=ENV_PATH, environ=os.environ) -> dict:
    values = {}
    if os.path.exists(env_path):
        with open(env_path) as f:
            values = parse_env(f.read())
    for key in list(values) + ["LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_ALLOW_CLOUD"]:
        if environ.get(key):
            values[key] = environ[key]  # docker compose gives the shell environment priority too
    return values


def run_checks(v: dict, offline: bool, get=http_get, jcasc_text=None, machine=True) -> Report:
    report = Report()
    check_settings(v, report, jcasc_text)
    llm_enabled = check_llm_settings(v, report)
    if machine:
        check_machine(v, report)
    if offline:
        report.add(SKIP, "GitHub and LLM checks skipped (--offline)")
    else:
        check_jenkins_token(v, report, get)
        check_clone_token(v, report, get)
        if llm_enabled:
            check_llm_endpoint(v, report, get)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline", action="store_true", help="skip GitHub/LLM network checks")
    args = parser.parse_args(argv)
    if not os.path.exists(ENV_PATH):
        print("No .env yet. Run: python3 scripts/setup_env.py")
        return 1
    jcasc = open(JCASC_PATH).read() if os.path.exists(JCASC_PATH) else None
    report = run_checks(load_values(), args.offline, jcasc_text=jcasc)
    print(report.render())
    if report.failed:
        print("\nFix the FAIL lines above, then run this again.")
        return 1
    print("\nReady. Next: docker compose up -d --build   (see docs/FIRST_RUN.md)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
