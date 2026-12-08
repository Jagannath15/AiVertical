"""Per-repo CodeGraphContext wrapper.

CodeGraphContext (github.com/CodeGraphContext/CodeGraphContext) is CLI-only
(`cgc`/`codegraphcontext`, no documented Python library API) and its
documented storage model is one shared graph store per backend - no
documented per-repo DB file/path option. To get true per-repo isolation
anyway (required: a cross-repo query leak would violate this project's
access-control design), each repo's `cgc` invocation gets its own fake HOME
directory via the subprocess env - CodeGraphContext's embedded backends
(KuzuDB on Windows, FalkorDB Lite on Unix) default to storing under
~/.codegraphcontext/, so redirecting HOME per repo gives each one an
entirely separate store without depending on an undocumented CGC flag.
"""
import os
import re
import subprocess

# Minimal allowlist, not a copy of the whole environment: CGC is an Alpha-
# status tool, and the chatbot process's environment holds CHATBOT_CLONE_TOKEN
# today and will hold OAuth secrets once Plan B exists. A full os.environ
# copy would hand all of that to every repo's cgc subprocess.
_ALLOWED_ENV_KEYS = ("PATH", "LANG", "LC_ALL")


def _repo_path_component(repo_id: str) -> str:
    return repo_id.replace("/", "__")


def _run_codegraphcontext(repo_path: str, graph_path: str) -> None:
    os.makedirs(graph_path, exist_ok=True)
    env = {k: os.environ[k] for k in _ALLOWED_ENV_KEYS if k in os.environ}
    env["HOME"] = graph_path
    subprocess.run(["cgc", "index", repo_path], env=env, check=True)


def build_repo_graph(repo_id: str, repo_path: str, graph_dir: str) -> str:
    graph_path = os.path.join(graph_dir, _repo_path_component(repo_id))
    _run_codegraphcontext(repo_path, graph_path)
    return graph_path


# Structural queries the chatbot can make, mapped to `cgc analyze <sub>`.
# Checked against the codegraphcontext 0.6.13 CLI source: these subcommands
# only print Rich tables (no JSON output), so their plain text is handed to
# the LLM as context as-is rather than parsed - parsing a table format an
# Alpha-status tool may change would fail silently.
_QUERY_KINDS = {"callers": "callers", "calls": "calls", "deps": "deps"}
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,199}$")
QUERY_TIMEOUT_SECONDS = 30
MAX_GRAPH_OUTPUT_CHARS = 4000


def query_repo_graph(repo_id: str, graph_dir: str, kind: str, identifier: str,
                     timeout: int = QUERY_TIMEOUT_SECONDS):
    """Returns cgc's text output for this repo's own graph store, or None
    when the query can't or shouldn't run (unknown kind, unsafe identifier,
    repo never indexed, cgc missing/failing/timing out). None just means the
    answer gets no structural context - never an error to the user."""
    if kind not in _QUERY_KINDS or not _IDENTIFIER_RE.match(identifier or ""):
        return None
    graph_path = os.path.join(graph_dir, _repo_path_component(repo_id))
    if not os.path.isdir(graph_path):
        return None

    env = {k: os.environ[k] for k in _ALLOWED_ENV_KEYS if k in os.environ}
    env.update({"HOME": graph_path, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"})
    try:
        proc = subprocess.run(
            # `--` so an identifier can never be read as a cgc option.
            ["cgc", "analyze", _QUERY_KINDS[kind], "--", identifier],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    output = proc.stdout.strip()
    if not output:
        return None
    if len(output) > MAX_GRAPH_OUTPUT_CHARS:
        output = output[:MAX_GRAPH_OUTPUT_CHARS] + "\n[truncated]"
    return output
