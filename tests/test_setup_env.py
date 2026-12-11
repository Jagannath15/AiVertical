import os
import stat

from scripts import setup_env
from scripts.setup_env import parse_env, render, resolve_values, validate, write_private

EXAMPLE_TEXT = """# comment
GH_REPO=YOUR_ORG/YOUR_REPO
REPOS=YOUR_ORG/YOUR_REPO1,YOUR_ORG/YOUR_REPO2
JENKINS_ADMIN_PASSWORD=
CHATBOT_SESSION_SECRET=
LLM_BASE_URL=https://api.openai.com/v1
CHATBOT_CLONE_TOKEN=
"""
EXAMPLE = parse_env(EXAMPLE_TEXT)


def test_generates_secrets_and_uses_git_remote_without_prompts():
    v = resolve_values(EXAMPLE, {}, ask=None, git_repo="acme/app")
    assert v["GH_REPO"] == "acme/app"
    assert v["REPOS"] == "acme/app"
    assert len(v["JENKINS_ADMIN_PASSWORD"]) >= 24
    assert len(v["CHATBOT_SESSION_SECRET"]) >= 32
    assert v["LLM_BASE_URL"] == "https://api.openai.com/v1"
    assert v["CHATBOT_CLONE_TOKEN"] == ""


def test_never_overwrites_existing_values():
    existing = {"JENKINS_ADMIN_PASSWORD": "mine", "GH_REPO": "me/repo", "CUSTOM": "x"}
    asked = []
    v = resolve_values(EXAMPLE, existing, ask=lambda k, *a: asked.append(k) or "")
    assert v["JENKINS_ADMIN_PASSWORD"] == "mine"
    assert v["GH_REPO"] == "me/repo"
    assert v["CUSTOM"] == "x"
    assert "GH_REPO" not in asked


def test_placeholder_values_are_treated_as_blank():
    v = resolve_values(EXAMPLE, {"GH_REPO": "YOUR_ORG/YOUR_REPO"}, ask=None, git_repo="acme/app")
    assert v["GH_REPO"] == "acme/app"


def test_interactive_answers_and_revalidation():
    answers = {"GH_REPO": iter(["not a repo", "acme/app"]), "CHATBOT_CLONE_TOKEN": iter(["tok"])}
    v = resolve_values(EXAMPLE, {}, ask=lambda k, q, d, s: next(answers[k]) if k in answers else "")
    assert v["GH_REPO"] == "acme/app"
    assert v["REPOS"] == "acme/app"  # defaults to GH_REPO
    assert v["CHATBOT_CLONE_TOKEN"] == "tok"


def test_validate():
    assert validate("GH_REPO", "a/b") is None
    assert validate("GH_REPO", "a") is not None
    assert validate("REPOS", "a/b, c/d") is None
    assert validate("REPOS", "a/b,bad") is not None
    assert validate("CHATBOT_PUBLIC_URL", "localhost:3000") is not None
    assert validate("LLM_ALLOW_CLOUD", "yes") is not None


def test_render_keeps_comments_order_and_extras():
    out = render(EXAMPLE_TEXT, {"GH_REPO": "a/b", "EXTRA": "1"})
    lines = out.splitlines()
    assert lines[0] == "# comment"
    assert lines[1] == "GH_REPO=a/b"
    assert "EXTRA=1" in lines


def test_write_private_mode(tmp_path):
    p = tmp_path / ".env"
    p.write_text("old")
    os.chmod(p, 0o644)
    write_private(str(p), "A=1\n")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert p.read_text() == "A=1\n"


def test_main_yes_is_idempotent(tmp_path, monkeypatch):
    example = tmp_path / ".env.example"
    example.write_text(EXAMPLE_TEXT)
    target = tmp_path / ".env"
    monkeypatch.setattr(setup_env, "EXAMPLE", str(example))
    monkeypatch.setattr(setup_env, "TARGET", str(target))
    monkeypatch.setattr(setup_env, "repo_from_git_remote", lambda: "acme/app")
    setup_env.main(["--yes"])
    first = target.read_text()
    setup_env.main(["--yes"])
    assert target.read_text() == first  # generated secrets kept, not regenerated


def test_repo_from_git_remote_parses_https_and_ssh(monkeypatch):
    from unittest.mock import MagicMock
    for url in ("https://github.com/Acme/App.git", "git@github.com:Acme/App.git", "https://github.com/Acme/App"):
        monkeypatch.setattr(setup_env.subprocess, "run", lambda *a, **k: MagicMock(stdout=url + "\n"))
        assert setup_env.repo_from_git_remote() == "Acme/App"
