# First Run

One ordered path from a fresh clone to a working platform: Jenkins scanning PRs
with an AI review, and the code chatbot answering questions about your repos.
Plan on about an hour, most of it waiting for the first image build.

[`GUIDE.md`](GUIDE.md) explains the features and how to test each one end to end.
`docs/MANUAL_STEPS.md` has the background and screenshots-level detail for each
step; this page is the checklist. Do the steps in order.

| Step | What | Where |
|------|------|-------|
| 0 | Prerequisites | your machine |
| 1 | Jenkins' GitHub token | GitHub |
| 2 | Chatbot's read-only GitHub token | GitHub |
| 3 | GitHub OAuth App for chatbot login | GitHub |
| 4 | Write `.env` | `python3 scripts/setup_env.py` |
| 5 | Check everything before starting | `python3 scripts/preflight.py` |
| 6 | Build and start | `docker compose up -d --build` |
| 7 | Add the Jenkins credentials | Jenkins UI |
| 8 | Check Jenkins and the chatbot | browser |
| 9 | Open a test PR | GitHub |
| 10 | Turn on branch protection | GitHub |

---

## 0. Prerequisites

- **Docker** with Compose v2 (`docker compose version` works). On Windows, Docker
  Desktop with the WSL2 backend; run every command below from a WSL2 shell.
- **Python 3.11+** on the host (only for the two setup scripts; they use the
  standard library, nothing to install).
- **Git**, and this repo cloned.
- **About 10 GB free disk** and **4 GB RAM** for Docker. The chatbot image
  includes PyTorch (CPU build) and the embedding model.
- Ports **8080**, **50000**, **6333** and **3000** free on the host (3000 is
  `CHATBOT_PORT`, change it in `.env` if needed).
- **Your repo.** The Jenkins job is set to `https://github.com/Jagannath15/AiVertical.git`
  in `jenkins/casc/jenkins.yaml`. To scan a different repo, change that `remote(...)`
  line now; step 5 checks that it matches `GH_REPO`.

## 1. Jenkins' GitHub token (classic PAT, `repo` scope)

GitHub → Settings → Developer settings → Personal access tokens → **Tokens (classic)**
→ Generate new token (classic). Note `jenkins-ai-vertical`, scope **`repo`**.
Copy it; you'll paste it in step 4 (optional, for the check) and step 7 (required).

Details: MANUAL_STEPS §1.

## 2. Chatbot's read-only GitHub token (fine-grained PAT)

**Not needed if you'll choose the chatbot's repos on the admin page** (see
[`GUIDE.md`](GUIDE.md), Step 3): leave `REPOS` and `CHATBOT_CLONE_TOKEN` blank.

GitHub → Settings → Developer settings → Personal access tokens →
**Fine-grained tokens** → Generate new token.

- Resource owner: the account or org that owns the repos.
- Repository access: **Only select repositories** → exactly the repos the chatbot
  should index (they become `REPOS`).
- Repository permissions: **Contents: Read-only**. Metadata: Read-only is added
  automatically. Nothing else.

This must be a different token from step 1: it only ever needs to read.

Details and the public-repo caveat: MANUAL_STEPS §5a.

## 3. GitHub OAuth App (chatbot login)

GitHub → Settings → Developer settings → **OAuth Apps** → New OAuth App.

- Homepage URL: `http://localhost:3000` (or wherever people will open the chatbot).
- Authorization callback URL: the same URL + **`/oauth/callback`**, e.g.
  `http://localhost:3000/oauth/callback`. It must match exactly.

Create it, then **Generate a new client secret**. Keep the client ID and secret
for step 4.

Details: MANUAL_STEPS §5b. Moving hosts later: MANUAL_STEPS §6.

## 4. Write `.env`

```bash
python3 scripts/setup_env.py
```

It copies `.env.example` to `.env`, asks for the values from steps 1–3 (secrets
are typed without echo), suggests `GH_REPO` from your git remote, and **generates**
`JENKINS_ADMIN_PASSWORD`, `CHATBOT_SESSION_SECRET` and `CHATBOT_REINDEX_SECRET`.
`.env` is written with permissions `600` and is gitignored.

Safe to re-run: it never overwrites a value you've already set, it only fills
blanks. Press Enter to keep the value shown in `[brackets]`.

**LLM choices** (both the AI review and chatbot answers). You can skip these and
set the model on the admin page later, under **AI model**. Once saved there, the
`LLM_*` values in `.env` are no longer used:

| You want | `LLM_BASE_URL` | `LLM_ALLOW_CLOUD` | `LLM_API_KEY` |
|---|---|---|---|
| No LLM yet | leave the default | `false` | blank |
| OpenAI (or another cloud API) | `https://api.openai.com/v1` | `true` | your key |
| Ollama on the same machine | `http://host.docker.internal:11434/v1` | `false` | `ollama` (any non-empty value) |

With no LLM, PR scanning still runs (the AI review section says "skipped") and
the chatbot still returns the matching files, just without a written answer.
Set `LLM_MODEL` to the model you serve (e.g. `llama3.1` after `ollama pull llama3.1`).
For a local model, don't use `localhost`: inside a container that means the
container itself. `host.docker.internal` reaches the host.

## 5. Check everything before starting

```bash
python3 scripts/preflight.py
```

It reads `.env` and prints one line per check: `OK`, `WARN`, `FAIL` or `SKIP`.
It checks that required values are set and well-formed, that the Jenkins job's
repo matches `GH_REPO`, that both GitHub tokens work and can see the repos they
need, that the LLM endpoint answers, that Docker Compose is installed and the
ports are free. It never prints a secret.

Fix every `FAIL`, then run it again. `WARN` lines are worth reading but don't
block. No network? `python3 scripts/preflight.py --offline` checks only the
settings and the machine.

## 6. Build and start

```bash
docker compose up -d --build
```

The first build takes 10–20 minutes (Jenkins plugins, scanners, PyTorch CPU and
the embedding model, which is baked into the chatbot image so it starts offline).
Later starts take seconds.

```bash
docker compose ps                 # jenkins, qdrant, chatbot all "running"; chatbot becomes "healthy"
docker compose logs -f jenkins    # wait for "Jenkins is fully up and running", then Ctrl-C
```

## 7. Add the Jenkins credentials

Open **http://localhost:8080**, log in as `admin` with `JENKINS_ADMIN_PASSWORD`
from `.env`. Go to **Manage Jenkins → Credentials → System → Global credentials →
Add Credentials** and add:

| ID (exact) | Kind | Value | Needed for |
|---|---|---|---|
| `github-checkout` | Username with password | your GitHub username / the step 1 token | cloning the repo (**required**) |
| `github-token` | Secret text | the **same** step 1 token | PR comment and status check (**required**) |
| `chatbot-reindex-secret` | Secret text | `CHATBOT_REINDEX_SECRET` from `.env` | reindex after each merge to main |
| `llm-api-key` | Secret text | your `LLM_API_KEY` (`ollama` for a local Ollama) | the AI review stage, cloud or local. Not needed if you set the model on the admin page |

The same token goes in twice on purpose: the git checkout and the Jenkinsfile
need different credential types (MANUAL_STEPS §2). The last two are optional:
without them those stages log a message and move on, they never fail a build.

To read a value from `.env` without opening it in an editor:
```bash
grep '^CHATBOT_REINDEX_SECRET=' .env | cut -d= -f2-
```

## 8. Check Jenkins and the chatbot

**Jenkins:** the dashboard lists **`ai-vertical-pr-review`**, a multibranch job:
click it to see one sub-job per branch. It re-scans the repo every minute, so no
webhook or public URL is needed, and builds each branch once per new commit.
Within a minute or two of adding the credentials it builds the branches; open a
branch → a build → Console Output. A build on `main` ends with the
`Trigger Chatbot Reindex` stage.

**Chatbot:** it indexes every repo in `REPOS` on startup (retrying while Qdrant
comes up). Watch for it:

```bash
docker compose logs -f chatbot
# ... startup index org/repo finished: {'files_indexed': ..., 'chunks_embedded': ...}
```

Then open **http://localhost:3000** (your `CHATBOT_PUBLIC_URL`), sign in with
GitHub, pick a repo and ask, for example, *"What does this repo do?"* or
*"Who calls post_comment?"*. Each answer lists the files it used.

If you don't want indexing at every start (for very large repos), set
`CHATBOT_INDEX_ON_START=false` in `.env`; merges to main still reindex.

## 9. Open a test PR

On a new branch, change something small, push, and open a PR against `main`.
Within a couple of minutes Jenkins posts **one comment** on the PR (secrets,
Semgrep, dependency scan, linters, tests, AI review) and a **`jenkins/pr-check`**
status. A secret in the diff stops the build before the AI review runs.

## 10. Turn on branch protection

After step 9 has posted a `jenkins/pr-check` status at least once:
GitHub → repo → Settings → Branches → add a rule for `main`, require a pull
request and require the **`jenkins/pr-check`** status check. Details: MANUAL_STEPS §4.

---

## If something goes wrong

| Symptom | Fix |
|---|---|
| `docker compose up` says `JENKINS_ADMIN_PASSWORD` is required | Run step 4; `.env` must be in the repo root |
| Jenkins build fails at checkout, "Invalid refspec" or auth error | `github-checkout` missing, wrong kind, or the token lacks `repo` scope (step 7) |
| Build fails with "'github-token' is of type Username with password" | `github-token` must be **Secret text** (step 7) |
| No PR comment, no status | Check the build's Console Output; the PR's branch must be in this repo, not a fork |
| Chatbot container restarting | `docker compose logs chatbot` names the missing or invalid setting; re-run steps 4–5 |
| GitHub login: "redirect_uri mismatch" | OAuth App callback URL ≠ `CHATBOT_PUBLIC_URL` + `/oauth/callback` (step 3) |
| Signed in, but "no access" to a repo | The step 2 token doesn't cover that repo, or your account isn't a collaborator on it; `preflight.py` shows which |
| Chatbot answers with files but no text | No LLM configured, or `LLM_ALLOW_CLOUD=false` with a cloud URL (step 4) |
| AI review / chatbot can't reach Ollama | Use `http://host.docker.internal:11434/v1`, not `localhost`. On Linux, start Ollama with `OLLAMA_HOST=0.0.0.0` (by default it only listens on 127.0.0.1, which containers can't reach) |
| Startup index never finishes | `docker compose logs chatbot`; usually the step 2 token can't clone the repo |

More: MANUAL_STEPS → Troubleshooting.
