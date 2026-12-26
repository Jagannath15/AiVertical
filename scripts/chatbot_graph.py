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
import shutil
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


def remove_repo_graph(repo_id: str, graph_dir: str) -> None:
    graph_path = os.path.join(graph_dir, _repo_path_component(repo_id))
    if os.path.isdir(graph_path):
        shutil.rmtree(graph_path)


# Structural queries the chatbot can make, mapped to `cgc analyze <sub>`.
# Checked against the codegraphcontext 0.6.13 CLI source AND a live run:
# these subcommands only print Rich tables (no JSON output), the results
# table goes to STDERR while startup chatter ("Initializing services...")
# goes to stdout, and "no results" is a plain sentence, not an error exit.
# So: capture both streams, keep only the text from a recognised results
# header onward, and treat anything else - including a format change in
# this Alpha-status tool - as "no graph context" rather than passing noise
# to the LLM.
_QUERY_KINDS = {"callers": "callers", "calls": "calls", "deps": "deps"}
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,199}$")
_RESULT_HEADER_RE = re.compile(
    r"^(?:Functions that call '|Function '.*' calls:|Files that import '|Modules commonly imported)")
_BORDER_CHARS = "\u2500\u2502\u250c\u2510\u2514\u2518\u251c\u2524\u252c\u2534\u253c\u256d\u256e\u256f\u2570\u2501\u2503\u2547\u2548\u2549\u254a\u2521\u2529\u250f\u2513\u2517\u251b\u2523\u252b\u2533\u253b\u254b"
QUERY_TIMEOUT_SECONDS = 30
MAX_GRAPH_OUTPUT_CHARS = 4000


def extract_graph_results(output: str, repo_path: str = None):
    """The results section of cgc's combined output, or None when there is
    none (no matches, startup noise only, or an unrecognised format).
    Absolute clone paths are rewritten repo-relative so server filesystem
    layout never reaches the LLM or the user."""
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if _RESULT_HEADER_RE.match(line.strip())), None)
    if start is None:
        return None
    # Compact Rich's table: drop pure border rows, turn cell separators into
    # " | " and collapse padding - otherwise most of the prompt budget below
    # is spent on spaces and box-drawing characters.
    compact = []
    for line in lines[start:]:
        if not line.strip() or not line.strip(_BORDER_CHARS + " "):
            continue
        cells = [c.strip() for c in line.strip().strip("\u2502").split("\u2502")]
        compact.append(" | ".join(cells) if len(cells) > 1 else cells[0])
    text = "\n".join(compact)
    if repo_path:
        prefix = os.path.realpath(repo_path).rstrip(os.sep) + os.sep
        text = text.replace(prefix, "").replace(repo_path.rstrip(os.sep) + os.sep, "")
    if len(text) > MAX_GRAPH_OUTPUT_CHARS:
        text = text[:MAX_GRAPH_OUTPUT_CHARS] + "\n[truncated]"
    return text


def query_repo_graph(repo_id: str, graph_dir: str, kind: str, identifier: str,
                     timeout: int = QUERY_TIMEOUT_SECONDS, repo_path: str = None):
    """Returns the results text for this repo's own graph store, or None
    when the query can't or shouldn't run (unknown kind, unsafe identifier,
    repo never indexed, cgc missing/failing/timing out) or found nothing.
    None just means the answer gets no structural context - never an error
    to the user. repo_path (the clone dir) is stripped from result paths."""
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
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return extract_graph_results(proc.stdout or "", repo_path)
