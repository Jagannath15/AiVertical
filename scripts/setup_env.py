"""Create or complete `.env` for a first run.

    python3 scripts/setup_env.py            # interactive
    python3 scripts/setup_env.py --yes      # no prompts: generate secrets, keep the rest

- Starts from .env.example (keeps its comments and order).
- NEVER overwrites a value already set in an existing .env: re-running only
  fills in what is still blank, so it is safe to run again after editing.
- Generates JENKINS_ADMIN_PASSWORD, CHATBOT_SESSION_SECRET and
  CHATBOT_REINDEX_SECRET with the `secrets` module.
- Asks for tokens with getpass (not echoed, not in shell history).
- Writes .env with mode 0600.

Stdlib only, so it runs before anything is installed.
"""
import argparse
import getpass
import os
import re
import secrets
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(ROOT, ".env.example")
TARGET = os.path.join(ROOT, ".env")

_LINE_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

GENERATED = {
    "JENKINS_ADMIN_PASSWORD": lambda: secrets.token_urlsafe(24),
    "CHATBOT_SESSION_SECRET": lambda: secrets.token_urlsafe(48),
    "CHATBOT_REINDEX_SECRET": lambda: secrets.token_urlsafe(48),
}

# key -> (question, secret?, required?)
PROMPTS = {
    "GH_REPO": ("GitHub repo Jenkins scans PRs for (org/repo)", False, True),
    "REPOS": ("Repos the chatbot indexes, comma-separated org/repo", False, True),
    "GITHUB_TOKEN": ("Jenkins' GitHub PAT (classic, `repo` scope) - only used by "
                     "scripts/preflight.py to check it; Jenkins itself stores it as a credential", True, False),
    "CHATBOT_CLONE_TOKEN": ("Chatbot's read-only fine-grained PAT (Contents: read on the REPOS above)", True, True),
    "GITHUB_OAUTH_CLIENT_ID": ("GitHub OAuth App client ID (blank: use the admin page's GitHub App)", False, False),
    "GITHUB_OAUTH_CLIENT_SECRET": ("GitHub OAuth App client secret (blank: use the admin page's GitHub App)", True, False),
    "CHATBOT_PUBLIC_URL": ("URL people open the chatbot at", False, True),
    "LLM_BASE_URL": ("OpenAI-compatible LLM base URL", False, False),
    "LLM_MODEL": ("LLM model name", False, False),
    "LLM_API_KEY": ("LLM API key (blank for none / a local model)", True, False),
    "LLM_ALLOW_CLOUD": ("Allow calls to a cloud LLM? (true/false)", False, False),
}


def is_placeholder(value: str) -> bool:
    return not value.strip() or "YOUR_" in value


def parse_env(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        m = _LINE_RE.match(line.strip())
        if m:
            values[m.group(1)] = m.group(2).strip()
    return values


def repo_from_git_remote(root: str = ROOT):
    try:
        url = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m and _REPO_RE.match(m.group(1)) else None


def validate(key: str, value: str):
    """An error message, or None when the value is acceptable."""
    if key == "GH_REPO" and not _REPO_RE.match(value):
        return "must look like org/repo"
    if key == "REPOS":
        bad = [r for r in value.split(",") if r.strip() and not _REPO_RE.match(r.strip())]
        if bad or not value.strip():
            return "must be comma-separated org/repo entries"
    if key in ("CHATBOT_PUBLIC_URL", "LLM_BASE_URL") and not re.match(r"^https?://[^/\s]+", value):
        return "must start with http:// or https://"
    if key == "LLM_ALLOW_CLOUD" and value.lower() not in ("true", "false"):
        return "must be true or false"
    return None


def resolve_values(example: dict, existing: dict, ask=None, git_repo=None) -> dict:
    """Final value for every key. `ask(key, question, default, secret)`
    returns the user's answer ('' keeps the default); None = no prompts."""
    result = {}
    for key, example_value in example.items():
        current = existing.get(key, "")
        if not is_placeholder(current):
            result[key] = current  # never overwrite what the user set
            continue
        if key in GENERATED:
            result[key] = GENERATED[key]()
            continue
        default = "" if is_placeholder(example_value) else example_value
        if key == "GH_REPO" and git_repo:
            default = git_repo
        if key == "REPOS":
            default = result.get("GH_REPO", "") or default
        if ask is not None and key in PROMPTS:
            question, secret, _ = PROMPTS[key]
            while True:
                answer = ask(key, question, default, secret).strip() or default
                error = validate(key, answer) if answer else None
                if not error:
                    break
                print(f"  {key} {error}, try again.")
            result[key] = answer
        else:
            result[key] = default
    for key, value in existing.items():
        result.setdefault(key, value)  # keep extra keys the user added
    return result


def render(example_text: str, values: dict) -> str:
    out, seen = [], set()
    for line in example_text.splitlines():
        m = _LINE_RE.match(line.strip())
        if m:
            key = m.group(1)
            seen.add(key)
            out.append(f"{key}={values.get(key, '')}")
        else:
            out.append(line)
    extra = [k for k in values if k not in seen]
    if extra:
        out += ["", "# ── Kept from your previous .env ──"] + [f"{k}={values[k]}" for k in extra]
    return "\n".join(out) + "\n"


def write_private(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


def _interactive_ask(key, question, default, secret):
    shown = "" if not default else (" [already generated]" if secret else f" [{default}]")
    prompt = f"{question}{shown}: "
    return getpass.getpass(prompt) if secret else input(prompt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="no prompts: generate secrets, keep everything else")
    args = parser.parse_args(argv)

    with open(EXAMPLE) as f:
        example_text = f.read()
    existing = {}
    if os.path.exists(TARGET):
        with open(TARGET) as f:
            existing = parse_env(f.read())

    if not args.yes:
        print("Filling in .env - press Enter to keep the value in [brackets] or leave a field blank.\n"
              "Values already in .env are kept and not asked for.\n")
    values = resolve_values(parse_env(example_text), existing,
                            ask=None if args.yes else _interactive_ask,
                            git_repo=repo_from_git_remote())
    write_private(TARGET, render(example_text, values))

    missing = [k for k, (_, _, required) in PROMPTS.items() if required and is_placeholder(values.get(k, ""))]
    print(f"\nWrote {TARGET} (mode 600).")
    if missing:
        print("Still blank (fill these in, then re-run or edit .env): " + ", ".join(missing))
    print("\nStore this in Jenkins as Secret text, ID chatbot-reindex-secret (see docs/FIRST_RUN.md):")
    print("  the CHATBOT_REINDEX_SECRET value from .env")
    print("Next: python3 scripts/preflight.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
