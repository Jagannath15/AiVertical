"""AI review of the PR diff - OpenAI-compatible endpoint, gated by LLM_ALLOW_CLOUD.

Never fails the build on its own: a down/misconfigured/refused LLM writes
findings/ai_review.json with skipped=true instead of raising.
"""
import ipaddress
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from scripts.call_graph import build_graph, callers_of
from scripts import xlang_call_graph

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
TIMEOUT_SECONDS = 30
# Mostly waiting for rate limits: a free plan reviews about two chunks a
# minute. Must leave the other stages room in the pipeline's 30 minutes.
TOTAL_BUDGET_SECONDS = 900
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 20
MIN_LINES_TO_SPLIT = 20
MAX_CALLERS_SHOWN = 10
# Sent on every LLM request. Some providers (e.g. Groq, behind Cloudflare)
# reject urllib's default "Python-urllib/x.y" agent with 403 / error 1010.
LLM_USER_AGENT = "AiVertical/1.0"

_REVIEWABLE_PATTERNS = [
    "*.py", "*.js", "*.ts", "*.go", "*.java", "*.rb", "*.c", "*.cpp", "*.cs",
    "*.php", "*.sh", "*.jsx", "*.tsx", "*.dart", "*.kt", "*.swift", "*.rs",
    "Dockerfile", "Jenkinsfile",
]

_VALID_SEVERITIES = {"low", "medium", "high"}
_VALID_CATEGORIES = {"security", "bug", "style", "other"}

_FINDING_SYSTEM_PROMPT = (
    "You are a code reviewer. Review the diff below. Respond with ONLY a JSON "
    'array of findings, no other text, no markdown code fences. Each finding: '
    '{"file": str, "line": int, "severity": "low"|"medium"|"high", '
    '"category": "security"|"bug"|"style"|"other", "message": str}. '
    "An empty array [] means no findings."
)

_TEST_PATH_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|[._-](test|spec)\.[^./]+$", re.I)

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def is_cloud_endpoint(base_url: str) -> bool:
    """True unless the LLM host is clearly on this machine or a private
    network. Inside docker-compose, `localhost` is the container itself, so
    a local Ollama/vLLM is reached as `host.docker.internal`, a compose
    service name (`ollama`) or a private IP - all of which count as local.
    Any public DNS name counts as cloud (conservative: an internal server
    with a public-looking name needs LLM_ALLOW_CLOUD=true). No DNS lookup is
    done, so a name can't be made to look local by its resolver."""
    hostname = (urllib.parse.urlparse(base_url).hostname or "").lower().rstrip(".")
    if not hostname:
        return True
    if hostname in _LOCAL_HOSTS:
        return False
    try:
        ip = ipaddress.ip_address(hostname)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        pass
    if "." not in hostname:
        return False  # single-label name: a compose service / LAN host
    return not hostname.endswith((".internal", ".local", ".localhost", ".lan", ".home.arpa"))


def _split_hunks(diff_text: str) -> list:
    lines = diff_text.splitlines(keepends=True)
    hunks = []
    current = []
    for line in lines:
        if line.startswith("@@") and current:
            hunks.append("".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        hunks.append("".join(current))
    return hunks


def _split_hunk(hunk: str, max_lines: int) -> list:
    """Cuts one long hunk (typically a new file) into hunks of at most
    max_lines, each with its own header so line numbers stay right."""
    lines = hunk.splitlines(keepends=True)
    match = _HUNK_RE.match(lines[0])
    if not match:
        return ["".join(lines[:max_lines])]
    old, new = int(match.group(1)), int(match.group(2))
    size = max(1, max_lines - 1)
    pieces = []
    for i in range(1, len(lines), size):
        body = lines[i:i + size]
        old_count = sum(not line.startswith(("+", "\\")) for line in body)
        new_count = sum(not line.startswith(("-", "\\")) for line in body)
        pieces.append(f"@@ -{old},{old_count} +{new},{new_count} @@\n" + "".join(body))
        old += old_count
        new += new_count
    return pieces


def build_chunks(file_diffs: dict, max_lines: int = 300) -> list:
    chunks = []
    for file_path, diff_text in file_diffs.items():
        total_lines = len(diff_text.splitlines())
        if total_lines <= max_lines:
            chunks.append({"file": file_path, "diff": diff_text, "chunk_index": 0, "chunk_count": 1})
            continue

        hunks = _split_hunks(diff_text)
        packed = []
        current_lines = []
        for hunk in hunks:
            hunk_line_count = len(hunk.splitlines())
            if hunk_line_count > max_lines:
                if current_lines:
                    packed.append("".join(current_lines))
                    current_lines = []
                packed.extend(_split_hunk(hunk, max_lines))
                continue
            candidate = current_lines + hunk.splitlines(keepends=True)
            if len(candidate) > max_lines and current_lines:
                packed.append("".join(current_lines))
                current_lines = list(hunk.splitlines(keepends=True))
            else:
                current_lines = candidate
        if current_lines:
            packed.append("".join(current_lines))

        file_chunks = [
            {"file": file_path, "diff": d, "chunk_index": i, "chunk_count": len(packed)}
            for i, d in enumerate(packed)
        ]
        chunks.extend(file_chunks)
    return chunks


def split_chunk(chunk: dict) -> list:
    """Smaller chunks for one the provider refused as too large, or [] when
    it can't get any smaller."""
    lines = len(chunk["diff"].splitlines())
    if lines < MIN_LINES_TO_SPLIT:
        return []
    parts = build_chunks({chunk["file"]: chunk["diff"]}, max_lines=lines // 2 + 1)
    return parts if len(parts) > 1 else []


def get_changed_files(merge_base: str) -> list:
    """Changed reviewable files in merge_base..HEAD, deleted files excluded (mirrors scan_code.sh)."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=d", f"{merge_base}..HEAD", "--"] + _REVIEWABLE_PATTERNS,
        capture_output=True, text=True,
    )
    return [f for f in result.stdout.splitlines() if f]


def get_file_diff(file_path: str, merge_base: str) -> str:
    result = subprocess.run(
        ["git", "diff", f"{merge_base}..HEAD", "--", file_path],
        capture_output=True, text=True,
    )
    return result.stdout


def _hunk_new_line_ranges(diff_text: str) -> list:
    """[(start, end_exclusive), ...] for each hunk's new-side line range."""
    ranges = []
    for line in diff_text.splitlines():
        m = _HUNK_HEADER_RE.match(line)
        if m:
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) else 1
            ranges.append((start, start + count))
    return ranges


def _changed_function_qualnames(chunk: dict, graph: dict) -> list:
    """Qualnames defined in chunk['file'] whose def line falls inside this
    chunk's hunk ranges - not every function in the file (that would blow
    up the prompt and send far more repo-wide symbol names than intended)."""
    if not chunk["file"].endswith(".py"):
        return []
    prefix = chunk["file"] + ":"
    ranges = _hunk_new_line_ranges(chunk["diff"])
    result = []
    for qualname, loc in graph.get("locations", {}).items():
        if not loc.startswith(prefix):
            continue
        lineno = int(loc.rsplit(":", 1)[1])
        if not ranges or any(start <= lineno < end for start, end in ranges):
            result.append(qualname)
    return result


def _callers_line(target: str, callers: list) -> str:
    shown = callers[:MAX_CALLERS_SHOWN]
    suffix = f", ... +{len(callers) - MAX_CALLERS_SHOWN} more" if len(callers) > MAX_CALLERS_SHOWN else ""
    return f"Callers: {target} is called by: {', '.join(shown)}{suffix}"


def build_prompt(chunk: dict, graph: dict = None, xlang_index: dict = None) -> str:
    parts = [_FINDING_SYSTEM_PROMPT, f"\nFile: {chunk['file']}", "```diff", chunk["diff"], "```"]
    if graph is not None:
        for qualname in _changed_function_qualnames(chunk, graph):
            callers = callers_of(graph, qualname)
            if callers:
                parts.append(_callers_line(qualname, callers))
    if xlang_index is not None and xlang_call_graph.family_of(chunk["file"]):
        # Same symbol-only context as the Python graph above, for JS/TS, Go,
        # Java/C#, Ruby and PHP (scripts/xlang_call_graph.py).
        ranges = _hunk_new_line_ranges(chunk["diff"])
        for name in xlang_call_graph.changed_definitions(xlang_index, chunk["file"], ranges):
            callers = xlang_call_graph.callers_of(xlang_index, chunk["file"], name)
            if callers:
                parts.append(_callers_line(f"{chunk['file']}:{name}", callers))
    return "\n".join(parts)


def chunk_contains_secret(diff_text: str) -> bool:
    """Scans the exact payload we're about to send to the LLM - not just
    what Gitleaks' git-log-based Scan Secrets stage already checked, which
    only covers added lines in merge_base..HEAD, not removed lines or the
    surrounding diff context lines `git diff` also includes. Fails CLOSED:
    if the check itself can't run (gitleaks missing/erroring), treat as
    containing a secret rather than assume clean."""
    tmp_path = None
    report_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as tf:
            tf.write(diff_text)
            tmp_path = tf.name
        report_path = tmp_path + ".report.json"
        result = subprocess.run(
            [
                "gitleaks", "detect", "--no-git", "--source", tmp_path,
                "--report-format", "json", "--report-path", report_path,
                "--redact", "--no-banner",
            ],
            capture_output=True, text=True,
        )
        return result.returncode != 0
    except Exception:
        return True
    finally:
        for p in (tmp_path, report_path):
            if p:
                try:
                    os.remove(p)
                except OSError:
                    pass


def _extract_json_array(text: str) -> str:
    """Strip markdown code fences and surrounding prose real providers often
    add even when told not to - without this, every fenced response gets
    dropped as a parse failure and misreported as 'nothing found'."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:] if lines else lines
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines)
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    return text


def _normalize_finding(item):
    """Keep only well-shaped dicts; drop anything else rather than crash
    post_comment.py downstream (a hallucinated or injected non-dict entry
    must not take down the whole build)."""
    if not isinstance(item, dict):
        return None
    file_ = item.get("file")
    if not isinstance(file_, str) or not file_:
        return None
    try:
        line = int(item.get("line", 0))
    except (TypeError, ValueError):
        line = 0
    severity = str(item.get("severity", "low")).lower()
    if severity not in _VALID_SEVERITIES:
        severity = "low"
    category = str(item.get("category", "other")).lower()
    if category not in _VALID_CATEGORIES:
        category = "other"
    message = str(item.get("message", ""))[:500]
    return {"file": file_, "line": line, "severity": severity, "category": category, "message": message}


class LLMRefused(Exception):
    """The provider answered, but with an HTTP error."""
    def __init__(self, status: int, retry_after=None):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after  # seconds, or None


def _retry_after(headers):
    try:
        return max(1.0, float(headers.get("retry-after")))
    except (AttributeError, TypeError, ValueError):
        return None


def call_llm(prompt: str, base_url: str, model: str, api_key: str, timeout: int = TIMEOUT_SECONDS):
    """Returns a normalized findings list (possibly empty), or None on any
    network/timeout/parse failure. Raises LLMRefused when the provider answers
    with an HTTP error, so the caller can wait or split. None and [] are deliberately distinct:
    None means 'this chunk was never reviewed', [] means 'reviewed, nothing
    found' - callers must not conflate the two (see main())."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                 "User-Agent": LLM_USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
        content = body["choices"][0]["message"]["content"]
        raw = json.loads(_extract_json_array(content))
        if not isinstance(raw, list):
            return None
        return [n for n in (_normalize_finding(item) for item in raw) if n is not None]
    except urllib.error.HTTPError as e:
        raise LLMRefused(e.code, _retry_after(e.headers))
    except Exception:
        return None


def review_chunks(chunks: list, ask, clock=time.monotonic, sleep=time.sleep) -> dict:
    """Reviews chunks one by one: waits when the provider's rate limit is
    reached, and splits a chunk it calls too large. `ask(chunk)` returns
    what call_llm does. Stops when TOTAL_BUDGET_SECONDS would be exceeded."""
    todo = deque(chunks)
    total = len(todo)
    findings, reviewed, secret_skipped = [], 0, 0
    reasons = []

    def note(reason):
        if reason not in reasons:
            reasons.append(reason)

    deadline = clock() + TOTAL_BUDGET_SECONDS
    while todo:
        if clock() >= deadline:
            note("time limit reached")
            break
        chunk = todo.popleft()
        if chunk.get("secret") or chunk_contains_secret(chunk["diff"]):
            secret_skipped += 1
            note("possible secrets not sent")
            continue
        try:
            result = ask(chunk)
        except LLMRefused as e:
            if e.status == 429:
                wait = e.retry_after or DEFAULT_RATE_LIMIT_WAIT_SECONDS
                if clock() + wait >= deadline:
                    note("AI provider's rate limit reached")
                    break
                print(f"AI review: rate limit, waiting {wait:.0f}s ({reviewed}/{total} parts done)", flush=True)
                sleep(wait)
                todo.appendleft(chunk)
                continue
            if e.status == 413:
                parts = split_chunk(chunk)
                if parts:
                    todo.extendleft(reversed(parts))
                    total += len(parts) - 1
                else:
                    note("some parts too large for the AI provider")
                continue
            print(f"AI review: the provider answered HTTP {e.status}", flush=True)
            note(f"AI provider error (HTTP {e.status})")
            if e.status in (401, 403, 404):
                break  # wrong key, model or address: the rest would fail too
            continue
        if result is None:
            note("AI provider unavailable or invalid response")
        else:
            reviewed += 1
            findings.extend(result)
    print(f"AI review: {reviewed}/{total} parts reviewed" + (f" ({'; '.join(reasons)})" if reasons else ""), flush=True)
    return {"findings": findings, "reviewed": reviewed, "total": total,
            "secret_skipped": secret_skipped, "reason": "; ".join(reasons)}


def main():
    base_url = os.environ.get("LLM_BASE_URL", "")
    model = os.environ.get("LLM_MODEL", "")
    api_key = os.environ.get("LLM_API_KEY", "")
    allow_cloud = os.environ.get("LLM_ALLOW_CLOUD", "false").lower() == "true"
    merge_base = os.environ.get("MERGE_BASE", "HEAD^")

    os.makedirs("findings", exist_ok=True)

    if is_cloud_endpoint(base_url) and not allow_cloud:
        with open("findings/ai_review.json", "w") as f:
            json.dump({"skipped": True, "reason": "cloud LLM not allowed (LLM_ALLOW_CLOUD=false)"}, f)
        return

    # Tests last: if time runs out, they are what goes unreviewed.
    changed_files = sorted(get_changed_files(merge_base), key=lambda f: bool(_TEST_PATH_RE.search(f)))
    file_diffs = {f: get_file_diff(f, merge_base) for f in changed_files}
    chunks = build_chunks(file_diffs)
    # A cut can run through a multi-line key, leaving two halves that no longer
    # look like a secret - so a file sent in parts is also scanned whole.
    split_files = {c["file"] for c in chunks if c["chunk_count"] > 1}
    with_secret = {f for f in split_files if chunk_contains_secret(file_diffs[f])}
    for c in chunks:
        c["secret"] = c["file"] in with_secret

    graph = None
    xlang_index = None
    if changed_files:
        try:
            graph = build_graph(".")
        except Exception:
            graph = None
        if any(xlang_call_graph.family_of(f) for f in changed_files):
            try:
                xlang_index = xlang_call_graph.build_index(".")
            except Exception:
                xlang_index = None

    outcome = review_chunks(
        chunks, lambda chunk: call_llm(build_prompt(chunk, graph, xlang_index), base_url, model, api_key))
    chunks_reviewed = outcome["reviewed"]
    chunks_total = outcome["total"]
    secret_skipped = outcome["secret_skipped"]
    result = {"skipped": False, "findings": outcome["findings"]}

    if chunks_total > 0 and chunks_reviewed == 0:
        # Nothing was actually reviewed - this must read "skipped", never
        # "clean" (CLAUDE.md: LLM down/timeout -> comment says AI review
        # was skipped, not that it found nothing).
        if secret_skipped == chunks_total:
            reason = f"all {chunks_total} chunk(s) contained possible secrets - not sent to LLM"
        else:
            reason = f"none of {chunks_total} chunk(s) reviewed: {outcome['reason']}"
        result = {"skipped": True, "reason": reason}
    elif chunks_reviewed < chunks_total:
        result["partial"] = True
        result["chunks_reviewed"] = chunks_reviewed
        result["chunks_total"] = chunks_total
        result["reason"] = outcome["reason"]

    with open("findings/ai_review.json", "w") as f:
        json.dump(result, f)


if __name__ == "__main__":
    main()
