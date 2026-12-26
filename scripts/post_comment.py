"""Aggregate scanner findings, post one PR comment, set jenkins/pr-check status."""
import json
import os
import sys

from scripts.github_api import post_pr_comment, set_commit_status

STATUS_CONTEXT = "jenkins/pr-check"

_FINDING_FILES = {
    "secrets": "secrets.json",
    "semgrep": "semgrep.json",
    "trivy": "trivy.json",
    "linters": "linters.json",
    "tests": "tests.json",
    "ai_review": "ai_review.json",
}


# GitHub refuses comments over 65,536 characters.
MAX_ADVISORY = 20
MAX_BLOCKING_CHARS = 12000


def _is_blocking_ai(f: dict) -> bool:
    return f.get("severity") == "high" and f.get("category") == "security"


def _ai_line(f: dict) -> str:
    message = " ".join(str(f.get("message", "")).split())
    if len(message) > 600:
        message = message[:600] + "…"
    return f"- **{f.get('severity','?')}/{f.get('category','?')}** `{f.get('file','?')}:{f.get('line','?')}` {message}"


def _findings_section(title: str, blocking: list, advisory: list) -> str:
    """What blocks the merge is listed in the open and before everything else;
    the rest is folded away and may be shortened. Never shortens silently."""
    out = ""
    if blocking:
        shown, size = [], 0
        for line in blocking:
            size += len(line) + 1
            if shown and size > MAX_BLOCKING_CHARS:
                break
            shown.append(line)
        if len(shown) < len(blocking):
            shown.append(f"- …and **{len(blocking) - len(shown)} more blocking**, which didn't fit here")
        out += f"\n**{title}: blocking ({len(blocking)})**\n\n" + "\n".join(shown) + "\n"
    if advisory:
        shown = advisory[:MAX_ADVISORY]
        if len(advisory) > MAX_ADVISORY:
            shown = shown + [f"- …and {len(advisory) - MAX_ADVISORY} more advisory"]
        out += f"\n<details><summary>{title}: advisory ({len(advisory)})</summary>\n\n" + "\n".join(shown) + "\n\n</details>\n"
    return out


def load_findings(findings_dir: str) -> dict:
    result = {}
    for key, fname in _FINDING_FILES.items():
        path = os.path.join(findings_dir, fname)
        if os.path.exists(path):
            with open(path) as f:
                result[key] = json.load(f)
        else:
            result[key] = None
    return result


def determine_status(findings: dict):
    secrets = findings.get("secrets") or {}
    if secrets.get("error"):
        return "failure", f"Secret scan could not be verified: {secrets['error']}"
    if secrets.get("found"):
        count = secrets.get("count", 1)
        return "failure", f"Secret(s) detected ({count} found) — merge blocked"

    semgrep = findings.get("semgrep") or {}
    for err in semgrep.get("errors", []):
        if err.get("type") == "ScanFailed":
            return "failure", f"Code scan error: {err.get('message', 'semgrep failed')}"
    for r in semgrep.get("results", []):
        if (r.get("extra") or {}).get("severity") == "ERROR":
            return "failure", f"Semgrep ERROR finding in {r.get('path','?')}:{r.get('start',{}).get('line','?')}"

    trivy = findings.get("trivy") or {}
    if trivy.get("error"):
        return "failure", f"Dependency scan error: {trivy['error']}"
    for res in trivy.get("Results", []):
        for v in res.get("Vulnerabilities") or []:
            if v.get("Severity") == "CRITICAL":
                return "failure", f"Trivy CRITICAL: {v.get('VulnerabilityID','?')} in {v.get('PkgName','?')}"

    linters = findings.get("linters") or {}
    if linters and not linters.get("passed", True):
        return "failure", f"Linter/tests failed ({linters.get('tool','?')})"

    tests = findings.get("tests") or {}
    if tests and not tests.get("passed", True):
        return "failure", f"Tests failed ({tests.get('tool','?')})"

    ai_review = findings.get("ai_review") or {}
    for f in ai_review.get("findings", []):
        if _is_blocking_ai(f):
            return "failure", f"AI review: high-confidence security finding in {f.get('file','?')}:{f.get('line','?')}"

    # A green check must not claim more than was looked at.
    if ai_review.get("skipped"):
        return "success", "Passed, but without an AI review"
    if ai_review.get("partial"):
        return "success", (f"Passed, but the AI reviewed only {ai_review.get('chunks_reviewed', '?')} of "
                           f"{ai_review.get('chunks_total', '?')} parts")
    return "success", "All checks passed"


def _emoji(passed):
    return "✅" if passed else "🔴"


def _secrets_row(s):
    if s is None:
        return "| Secrets (Gitleaks) | ⚠️ skipped | — |"
    if s.get("found"):
        rules = ", ".join(s.get("rules", []))
        return f"| Secrets (Gitleaks) | 🔴 **{s['count']} found** | {rules} |"
    return "| Secrets (Gitleaks) | ✅ clean | — |"


def _semgrep_row(s):
    if s is None:
        return "| Code (Semgrep) | ⚠️ skipped | — |"
    errors = [r for r in s.get("results", []) if (r.get("extra") or {}).get("severity") == "ERROR"]
    warnings = [r for r in s.get("results", []) if (r.get("extra") or {}).get("severity") in ("WARNING", "INFO")]
    if errors:
        return f"| Code (Semgrep) | 🔴 {len(errors)} ERROR, {len(warnings)} advisory | blocking |"
    if warnings:
        return f"| Code (Semgrep) | ⚠️ {len(warnings)} advisory | non-blocking |"
    return "| Code (Semgrep) | ✅ clean | — |"


def _trivy_row(t):
    if t is None:
        return "| Dependencies (Trivy) | ⚠️ skipped | — |"
    crits, highs = 0, 0
    for res in t.get("Results", []):
        for v in res.get("Vulnerabilities") or []:
            if v.get("Severity") == "CRITICAL":
                crits += 1
            elif v.get("Severity") == "HIGH":
                highs += 1
    if crits:
        return f"| Dependencies (Trivy) | 🔴 {crits} CRITICAL, {highs} HIGH | blocking |"
    if highs:
        return f"| Dependencies (Trivy) | ⚠️ {highs} HIGH | advisory |"
    return "| Dependencies (Trivy) | ✅ clean | — |"


def _linters_row(l):
    if l is None:
        return "| Linters / Tests | ⚠️ skipped | — |"
    icon = "✅" if l.get("passed") else "🔴"
    status = "passed" if l.get("passed") else "**failed**"
    return f"| Linters / Tests | {icon} {status} ({l.get('tool','?')}) | {'—' if l.get('passed') else 'blocking'} |"


def _tests_row(t):
    if t is None:
        return "| Tests | ⚠️ skipped | — |"
    icon = "✅" if t.get("passed") else "🔴"
    status = "passed" if t.get("passed") else "**failed**"
    return f"| Tests | {icon} {status} ({t.get('tool','?')}) | {'—' if t.get('passed') else 'blocking'} |"


def _tests_details(t):
    if not t or t.get("passed") or not t.get("output"):
        return ""
    out = t["output"][:2000]
    return f"\n<details><summary>Test output</summary>\n\n```\n{out}\n```\n\n</details>\n"


def _ai_review_row(a):
    if a is None:
        return "| AI Review | ⚠️ Phase 3 (not yet enabled) | advisory |"
    if a.get("skipped"):
        return f"| AI Review | ⚠️ skipped ({a.get('reason','?')}) | advisory |"
    findings = a.get("findings", [])
    blocking = [f for f in findings if _is_blocking_ai(f)]
    advisory_count = len(findings) - len(blocking)
    partial_suffix = ""
    if a.get("partial"):
        why = f", {a['reason']}" if a.get("reason") else ""
        partial_suffix = f" (partial: {a.get('chunks_reviewed','?')}/{a.get('chunks_total','?')} chunks reviewed{why})"
    if blocking:
        return f"| AI Review | 🔴 {len(blocking)} blocking, {advisory_count} advisory{partial_suffix} | blocking |"
    if findings:
        return f"| AI Review | ⚠️ {len(findings)} advisory{partial_suffix} | advisory |"
    if a.get("partial"):
        return f"| AI Review | ⚠️ 0 findings{partial_suffix} | advisory |"
    return "| AI Review | ✅ clean | — |"


def _ai_review_details(a):
    if not a or a.get("skipped") or not a.get("findings"):
        return ""
    order = {"high": 0, "medium": 1, "low": 2}
    advisory = sorted((f for f in a["findings"] if not _is_blocking_ai(f)), key=lambda f: order.get(f.get("severity"), 3))
    return _findings_section("AI review findings", [_ai_line(f) for f in a["findings"] if _is_blocking_ai(f)],
                             [_ai_line(f) for f in advisory])


def _semgrep_details(s):
    if not s or not s.get("results"):
        return ""
    blocking, advisory = [], []
    for r in s["results"]:
        severity = (r.get("extra") or {}).get("severity", "?")
        line = f"- `{r.get('path','?')}:{r.get('start',{}).get('line','?')}` [{r.get('check_id','?')}] {severity}"
        (blocking if severity == "ERROR" else advisory).append(line)
    return _findings_section("Semgrep findings", blocking, advisory)


def _trivy_details(t):
    if not t:
        return ""
    blocking, advisory = [], []
    for res in t.get("Results", []):
        for v in res.get("Vulnerabilities") or []:
            if v.get("Severity") in ("CRITICAL", "HIGH"):
                line = f"- **{v.get('Severity')}** {v.get('VulnerabilityID','?')} in `{v.get('PkgName','?')}` {v.get('InstalledVersion','?')}"
                (blocking if v.get("Severity") == "CRITICAL" else advisory).append(line)
    return _findings_section("Trivy vulnerabilities", blocking, advisory)


def _linters_details(l):
    if not l or l.get("passed") or not l.get("output"):
        return ""
    out = l["output"][:2000]
    return f"\n<details><summary>Linter output</summary>\n\n```\n{out}\n```\n\n</details>\n"


def build_comment(findings: dict) -> str:
    state, desc = determine_status(findings)
    icon = "✅" if state == "success" else "🔴"

    table = "\n".join([
        "| Check | Result | Notes |",
        "|-------|--------|-------|",
        _secrets_row(findings.get("secrets")),
        _semgrep_row(findings.get("semgrep")),
        _trivy_row(findings.get("trivy")),
        _linters_row(findings.get("linters")),
        _tests_row(findings.get("tests")),
        _ai_review_row(findings.get("ai_review")),
    ])

    details = (
        _semgrep_details(findings.get("semgrep"))
        + _trivy_details(findings.get("trivy"))
        + _linters_details(findings.get("linters"))
        + _tests_details(findings.get("tests"))
        + _ai_review_details(findings.get("ai_review"))
    )

    return (
        f"## {icon} AI Vertical PR Check — `jenkins/pr-check`\n\n"
        f"**{desc}**\n\n"
        f"{table}\n"
        f"{details}"
        f"\n*Status check: `jenkins/pr-check`*"
    )


def main():
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GH_REPO", "")
    sha = os.environ.get("GIT_COMMIT", "")
    pr_number_str = os.environ.get("PR_NUMBER", "")

    if not pr_number_str:
        print("PR_NUMBER not set, skipping comment/status")
        return

    findings = load_findings("findings")
    state, desc = determine_status(findings)
    comment = build_comment(findings)
    # The workspace is deleted after the build; the log keeps the full list.
    for f in (findings.get("ai_review") or {}).get("findings") or []:
        print(_ai_line(f))

    try:
        post_pr_comment(repo, int(pr_number_str), comment, token)
    except Exception as e:
        print(f"WARNING: could not post PR comment: {e}", file=sys.stderr)

    if not sha:
        print("ERROR: GIT_COMMIT not set, cannot set status check", file=sys.stderr)
        sys.exit(1)

    try:
        set_commit_status(repo, sha, state, desc[:140], STATUS_CONTEXT, token)
    except Exception as e:
        print(f"WARNING: could not set commit status: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
