import json
import os
import tempfile
from unittest.mock import patch

from scripts.post_comment import load_findings, determine_status, build_comment, main


def _write(d, name, data):
    with open(os.path.join(d, name), "w") as f:
        json.dump(data, f)


def test_determine_status_fails_on_secret():
    findings = {
        "secrets": {"found": True, "count": 1, "rules": []},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, desc = determine_status(findings)
    assert state == "failure"
    assert "secret" in desc.lower()


def test_determine_status_success_when_clean():
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, _ = determine_status(findings)
    assert state == "success"


def test_determine_status_fails_on_semgrep_error():
    findings = {
        "secrets": {"found": False},
        "semgrep": {
            "results": [
                {
                    "extra": {"severity": "ERROR"},
                    "check_id": "x",
                    "path": "f.py",
                    "start": {"line": 1},
                }
            ],
            "errors": [],
        },
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, _ = determine_status(findings)
    assert state == "failure"


def test_determine_status_fails_on_trivy_critical():
    vuln = {
        "Severity": "CRITICAL",
        "PkgName": "pkg",
        "InstalledVersion": "1.0",
        "VulnerabilityID": "CVE-X",
    }
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": [{"Vulnerabilities": [vuln]}]},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, _ = determine_status(findings)
    assert state == "failure"


def test_load_findings_returns_none_for_missing_file():
    with tempfile.TemporaryDirectory() as d:
        result = load_findings(d)
    assert result["semgrep"] is None


def test_build_comment_contains_all_sections():
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    comment = build_comment(findings)
    assert "AI Review" in comment
    assert "Phase 3" in comment
    assert "jenkins/pr-check" in comment


def test_determine_status_fails_when_secret_scan_unverified():
    findings = {
        "secrets": {"found": None, "error": "gitleaks scan could not be verified (exit 127)"},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, desc = determine_status(findings)
    assert state == "failure"
    assert "could not be verified" in desc


def test_determine_status_fails_when_trivy_errored():
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": [], "error": "trivy scan failed (exit 127)"},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, desc = determine_status(findings)
    assert state == "failure"
    assert "trivy" in desc.lower() or "dependency" in desc.lower()


def test_determine_status_fails_when_semgrep_scan_failed():
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": [{"type": "ScanFailed", "message": "semgrep did not produce output"}]},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
    }
    state, desc = determine_status(findings)
    assert state == "failure"


def test_determine_status_fails_when_tests_failed():
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
        "tests": {"passed": False, "tool": "pytest", "output": "1 failed"},
    }
    state, desc = determine_status(findings)
    assert state == "failure"
    assert "test" in desc.lower()


def test_determine_status_ignores_missing_tests_key():
    findings = {
        "secrets": {"found": False},
        "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []},
        "linters": {"passed": True, "tool": "none", "output": ""},
        "tests": None,
    }
    state, _ = determine_status(findings)
    assert state == "success"


def test_build_comment_with_populated_findings_shows_specifics():
    findings = {
        "secrets": {"found": False},
        "semgrep": {
            "results": [
                {"extra": {"severity": "ERROR"}, "check_id": "python.lang.security.audit.foo", "path": "app.py", "start": {"line": 10}}
            ],
            "errors": [],
        },
        "trivy": {
            "Results": [
                {"Vulnerabilities": [{"Severity": "CRITICAL", "VulnerabilityID": "CVE-2024-0001", "PkgName": "libfoo", "InstalledVersion": "1.0"}]}
            ]
        },
        "linters": {"passed": False, "tool": "flake8", "output": "app.py:1: E501 line too long"},
        "tests": {"passed": False, "tool": "pytest", "output": "1 failed, 2 passed"},
    }
    comment = build_comment(findings)
    assert "python.lang.security.audit.foo" in comment
    assert "CVE-2024-0001" in comment
    assert "E501" in comment
    assert "pytest" in comment


def test_main_exits_nonzero_when_commit_sha_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GH_REPO", "org/repo")
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.setenv("PR_NUMBER", "5")
    monkeypatch.chdir(tmp_path)
    with patch("scripts.post_comment.post_pr_comment") as mock_post:
        try:
            main()
            assert False, "expected SystemExit"
        except SystemExit as e:
            assert e.code != 0
        assert mock_post.called


def test_main_posts_comment_and_sets_status(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GH_REPO", "org/repo")
    monkeypatch.setenv("GIT_COMMIT", "abc123")
    monkeypatch.setenv("PR_NUMBER", "5")
    monkeypatch.chdir(tmp_path)
    with patch("scripts.post_comment.post_pr_comment") as mock_post, \
         patch("scripts.post_comment.set_commit_status") as mock_status:
        main()
    assert mock_post.called
    assert mock_status.called
    assert mock_status.call_args[0][2] == "success"


def test_determine_status_blocks_on_high_security_ai_finding():
    findings = {
        "secrets": {"found": False}, "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []}, "linters": {"passed": True, "tool": "none", "output": ""},
        "ai_review": {"skipped": False, "findings": [
            {"file": "a.py", "line": 5, "severity": "high", "category": "security", "message": "SQL injection"}
        ]},
    }
    state, desc = determine_status(findings)
    assert state == "failure"
    assert "a.py" in desc


def test_determine_status_advisory_ai_finding_does_not_block():
    findings = {
        "secrets": {"found": False}, "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []}, "linters": {"passed": True, "tool": "none", "output": ""},
        "ai_review": {"skipped": False, "findings": [
            {"file": "a.py", "line": 5, "severity": "low", "category": "style", "message": "naming nit"}
        ]},
    }
    state, _ = determine_status(findings)
    assert state == "success"


def test_determine_status_ignores_missing_ai_review_key():
    findings = {
        "secrets": {"found": False}, "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []}, "linters": {"passed": True, "tool": "none", "output": ""},
        "ai_review": None,
    }
    state, _ = determine_status(findings)
    assert state == "success"


def test_build_comment_shows_skipped_ai_review_reason():
    findings = {
        "secrets": {"found": False}, "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []}, "linters": {"passed": True, "tool": "none", "output": ""},
        "ai_review": {"skipped": True, "reason": "cloud LLM not allowed (LLM_ALLOW_CLOUD=false)"},
    }
    comment = build_comment(findings)
    assert "LLM_ALLOW_CLOUD" in comment


def test_build_comment_shows_ai_review_finding_details():
    findings = {
        "secrets": {"found": False}, "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []}, "linters": {"passed": True, "tool": "none", "output": ""},
        "ai_review": {"skipped": False, "findings": [
            {"file": "a.py", "line": 5, "severity": "high", "category": "security", "message": "SQL injection risk"}
        ]},
    }
    comment = build_comment(findings)
    assert "SQL injection risk" in comment


def test_build_comment_shows_partial_ai_review_not_clean():
    findings = {
        "secrets": {"found": False}, "semgrep": {"results": [], "errors": []},
        "trivy": {"Results": []}, "linters": {"passed": True, "tool": "none", "output": ""},
        "ai_review": {"skipped": False, "findings": [], "partial": True, "chunks_reviewed": 1, "chunks_total": 3},
    }
    comment = build_comment(findings)
    assert "partial" in comment.lower()
    assert "1/3" in comment or "1 of 3" in comment


def _ai(n, severity="low", category="style", message="m"):
    return [{"severity": severity, "category": category, "file": f"{severity}{i}.py", "line": i, "message": message}
            for i in range(n)]


def test_blocking_ai_findings_are_shown_first_and_never_dropped():
    findings = _ai(40) + _ai(25, "high", "security") + _ai(1, "high", "bug")
    comment = build_comment({"ai_review": {"findings": findings}})
    folded = comment.index("<details>")
    for i in range(25):
        assert 0 < comment.index(f"`high{i}.py:{i}`") < folded
    assert "blocking (25)" in comment and "advisory (41)" in comment
    assert "and 21 more advisory" in comment
    assert comment.index("high/bug") < comment.index("low/style")  # most serious advice first


def test_blocking_scanner_findings_survive_a_long_list():
    results = [{"path": f"w{i}.py", "check_id": "w", "extra": {"severity": "WARNING"}} for i in range(30)]
    results.append({"path": "bad.py", "check_id": "e", "extra": {"severity": "ERROR"}})
    vulns = [{"Severity": "HIGH", "VulnerabilityID": f"H{i}"} for i in range(30)]
    vulns.append({"Severity": "CRITICAL", "VulnerabilityID": "CVE-BAD"})
    comment = build_comment({"semgrep": {"results": results}, "trivy": {"Results": [{"Vulnerabilities": vulns}]}})
    assert "`bad.py:?`" in comment and "CVE-BAD" in comment


def test_comment_stays_under_githubs_limit_and_says_what_is_missing():
    long = "x " * 2000
    results = [{"path": "p" * 200, "check_id": "c" * 200, "extra": {"severity": "ERROR"}} for _ in range(500)]
    vulns = [{"Severity": "CRITICAL", "VulnerabilityID": "V" * 100, "PkgName": "n" * 200} for _ in range(500)]
    comment = build_comment({"ai_review": {"findings": _ai(500, "high", "security", long) + _ai(100, message=long)},
                             "semgrep": {"results": results}, "trivy": {"Results": [{"Vulnerabilities": vulns}]}})
    assert len(comment) < 65536
    assert comment.count("more blocking**, which didn't fit") == 3


def test_all_ai_findings_go_to_the_build_log(monkeypatch, tmp_path, capsys):
    (tmp_path / "findings").mkdir()
    _write(str(tmp_path / "findings"), "ai_review.json", {"findings": _ai(50)})
    monkeypatch.chdir(tmp_path)
    for k, v in {"GITHUB_TOKEN": "t", "GH_REPO": "o/r", "GIT_COMMIT": "abc", "PR_NUMBER": "1"}.items():
        monkeypatch.setenv(k, v)
    with patch("scripts.post_comment.post_pr_comment"), patch("scripts.post_comment.set_commit_status"):
        main()
    assert "`low49.py:49`" in capsys.readouterr().out


def test_status_says_when_the_ai_saw_little_or_nothing():
    assert determine_status({"ai_review": {"findings": []}}) == ("success", "All checks passed")
    assert determine_status({"ai_review": {"findings": [], "partial": True, "chunks_reviewed": 1, "chunks_total": 37}}) \
        == ("success", "Passed, but the AI reviewed only 1 of 37 parts")
    assert determine_status({"ai_review": {"skipped": True, "reason": "x"}}) == ("success", "Passed, but without an AI review")
