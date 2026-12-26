# AiVertical Guide

What the platform does, how the parts fit together, how to set it up, and how to
check every feature end to end. For the short checklist, see
[`FIRST_RUN.md`](FIRST_RUN.md); for the detail behind each manual step, see
[`MANUAL_STEPS.md`](MANUAL_STEPS.md).

---

## 1. What has been developed

AiVertical is a self-hosted platform that runs on one machine with Docker Compose.
It has three parts.

### A. PR scanning (Jenkins)

Every pull request goes through these stages, in order:

| Stage | Tool | Blocks the merge when… |
|---|---|---|
| Scan Secrets | Gitleaks | a secret is found, or the scan itself fails. The build **stops here** and nothing goes to the LLM. |
| Scan Code | Semgrep | there is a finding with severity ERROR |
| Scan Deps | Trivy | there is a CRITICAL vulnerability |
| Run Linters | flake8 / npm / go vet / maven, picked by language | the linter fails |
| Run Tests | pytest | tests fail |
| AI Review | your LLM | the LLM reports a high-severity **security** finding (everything else is advisory) |
| Post Results | GitHub API | posts **one comment** on the PR and sets the `jenkins/pr-check` status (pass/fail) |

### B. AI review

- The LLM reviews the PR's diff.
- For each changed function, it is also told which functions call it, so it can
  judge the impact. This works for Python, JS/TS, Go, Java/C#, Ruby and PHP.
- Only file paths and function names are sent as caller context, never extra code.
- Nothing goes to a cloud LLM unless you set `LLM_ALLOW_CLOUD=true`. A local LLM
  such as Ollama is always allowed.

### C. Code chatbot

- Team members **sign in with GitHub**. Each person can only ask about repos they
  have access to, and that access is checked against GitHub on the server.
- **Answers stream in** word by word and list the files they came from. There are
  two answer styles: *Simple explanation* or *Show code*.
- **Questions like "who calls X?" / "what does X call?" / "who imports X?"** also
  use a call graph built with CodeGraphContext.
- **Indexing:** the chatbot indexes all repos at startup and again after every
  merge to main (Jenkins triggers it).
- **Security:**
  - Files flagged by Gitleaks are never indexed.
  - Answers are shown as plain text, so code planted in a repo can't run in the browser.
  - The reindex endpoint is never exposed outside Docker and needs a shared secret.

### D. Setup tooling

- `scripts/setup_env.py` writes your `.env`.
- `scripts/preflight.py` checks it before you build.
- Docs: `README.md`, `docs/FIRST_RUN.md`, `docs/MANUAL_STEPS.md`, `docs/DECISIONS.md`
  and this guide.

---

## 2. How the parts fit together

```
               GitHub (your repo)
        ▲ comment/status    │ polled every minute
        │                   ▼
   ┌────────────── Jenkins :8080 ──────────────┐
   │ scan → lint → test → AI review → comment  │──► LLM (cloud or Ollama)
   │ on merge to main: "reindex please" ───────┼──┐
   └───────────────────────────────────────────┘  │ internal port 8001 + secret
                                                  ▼
   Browser ──► Chatbot :3000 ── GitHub login ── Qdrant (vectors) + call graph
                    └─────────────────────────────► LLM
```

| Container | Port | Purpose |
|---|---|---|
| `jenkins` | 8080 (UI), 50000 | Runs the PR pipeline |
| `sandbox` | none | Runs each PR's tests and linters, with no network and no secrets |
| `qdrant` | 6333, bound to 127.0.0.1 only | Search index of your code |
| `chatbot` | 3000 (UI); 8001 internal only | Login, questions, indexing |

---

## 3. Setup, step by step

### Step 0: Prerequisites

- Docker with Compose v2: `docker compose version` must work. On Windows, use
  Docker Desktop with WSL2 and run everything from a WSL2 shell.
- Python 3.11+ on the host. It's only used by the two setup scripts, which need
  nothing installed.
- At least 10 GB of free disk and 4 GB of RAM for Docker.
- Free ports: 8080, 50000, 6333 and 3000.
- Clone the repo:
  ```bash
  git clone https://github.com/Jagannath15/AiVertical.git
  cd AiVertical
  ```

### Step 1: Jenkins' GitHub token

GitHub → Settings → Developer settings → Personal access tokens →
**Tokens (classic)** → Generate new token (classic).

- Note: `jenkins-ai-vertical`
- Scope: tick **`repo`**
- Copy the token. You'll need it in steps 4 and 7.

### Step 2: The chatbot's read-only token

Same page, then **Fine-grained tokens** → Generate new token.

- Resource owner: you (or your org)
- Repository access: **Only select repositories**, then pick exactly the repos the
  chatbot should know about
- Permissions: **Contents: Read-only** (Metadata: Read-only is added automatically)
- Copy it.

### Step 3: GitHub OAuth App (chatbot login)

> **Easier: skip steps 2 and 3 and use the admin page.** Leave `REPOS`,
> `CHATBOT_CLONE_TOKEN` and the two `GITHUB_OAUTH_*` values blank. After Step 6, open `http://localhost:3000/admin`,
> get the setup code with
> `docker compose logs chatbot | grep "Admin setup code"`, and click
> **Create on GitHub**. That creates a GitHub App with least-privilege
> permissions, and sign-in uses it. Nobody copies a client secret.
> Then click **Add or remove repositories on GitHub**, install the App on
> the repos you want, and switch on **PR review**, **Chatbot** or both for each.
> **Save changes** creates the Jenkins credentials and one job per reviewed repo,
> and indexes the chatbot's repos. Repos need no Jenkinsfile, and Step 7 below
> isn't needed for them.
> Who can open the admin page afterwards: whoever created the App, and anyone
> with admin rights on a repository it is installed on.

GitHub → Settings → Developer settings → **OAuth Apps** → New OAuth App.

- Homepage URL: `http://localhost:3000`
- Authorization callback URL: `http://localhost:3000/oauth/callback` (must match exactly)
- Click Register, then **Generate a new client secret**. Copy the **Client ID**
  and the **secret**.

### Step 4: Create `.env`

```bash
python3 scripts/setup_env.py
```

It asks for:

| Question | Answer |
|---|---|
| GH_REPO | `Jagannath15/AiVertical` (suggested automatically) |
| REPOS | the repos from step 2, or blank to use the admin page |
| GITHUB_TOKEN | the step 1 token (optional; only used by preflight) |
| CHATBOT_CLONE_TOKEN | the step 2 token (blank if REPOS is blank) |
| GITHUB_OAUTH_CLIENT_ID / SECRET | from step 3 |
| CHATBOT_PUBLIC_URL | `http://localhost:3000` |
| LLM settings | see the table below |

It also **generates** the Jenkins admin password and the two chatbot secrets.

**Choosing the LLM** (or skip this and set it later on the admin page, under
**AI model**; what you save there replaces these values):

| Option | LLM_BASE_URL | LLM_MODEL | LLM_API_KEY | LLM_ALLOW_CLOUD |
|---|---|---|---|---|
| None for now | (default) | (default) | blank | `false` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o` | your key | `true` |
| Ollama on this PC | `http://host.docker.internal:11434/v1` | e.g. `llama3.1` | `ollama` | `false` |

For Ollama, run `ollama pull llama3.1` first. On Linux, also start Ollama with
`OLLAMA_HOST=0.0.0.0`.

### Step 5: Check everything

```bash
python3 scripts/preflight.py
```

- Fix every **FAIL** line and run it again.
- **WARN** lines don't block you.
- Running it a second time is safe; re-running `setup_env.py` only fills in blanks.

### Step 6: Build and start

```bash
docker compose up -d --build        # first time: 10–20 minutes
docker compose ps                   # all 3 running; chatbot turns "healthy"
docker compose logs -f jenkins      # wait for "Jenkins is fully up and running", then Ctrl-C
```

### Step 7: Jenkins credentials

1. Open http://localhost:8080.
2. Log in as `admin` with the password from `.env`. To see it:
   ```bash
   grep '^JENKINS_ADMIN_PASSWORD=' .env | cut -d= -f2-
   ```
3. Go to **Manage Jenkins → Credentials → System → Global credentials →
   Add Credentials** and add four:

| ID (type it exactly) | Kind | Value |
|---|---|---|
| `github-checkout` | Username with password | your GitHub username + the step 1 token |
| `github-token` | Secret text | the **same** step 1 token |
| `chatbot-reindex-secret` | Secret text | output of `grep '^CHATBOT_REINDEX_SECRET=' .env \| cut -d= -f2-` |
| `llm-api-key` | Secret text | your LLM key (`ollama` for Ollama) |

The same token goes in twice on purpose: the git checkout and the PR comment need
different credential types.

---

## 4. End-to-end test of every feature

Do these in order. Each one says what you should see.

### Test 1: Jenkins is alive

- The dashboard shows **`ai-vertical-pr-review`**, a multibranch job with one
  sub-job per branch.
- Within 1–2 minutes it builds `master`. That build ends as "Not built", which is
  normal for a push to main, and runs the **Trigger Chatbot Reindex** stage.

### Test 2: Chatbot indexing

```bash
docker compose logs -f chatbot
```

- ✅ `startup index jagannath15/aivertical finished: {'files_indexed': ..., 'chunks_embedded': ...}`

### Test 3: Login and access control

- Open http://localhost:3000 → **Sign in with GitHub** → approve.
- ✅ You're back on the chat page, and the repo dropdown shows only the repos you
  can access.

### Test 4: Normal question

- Repo: AiVertical. Style: *Simple explanation*. Ask: **"What does this repository do?"**
- ✅ The answer streams in, with a list of source files under it.
- Switch to *Show code* and ask **"How does the indexer skip secrets?"**
- ✅ The answer contains code blocks with file paths.

### Test 5: Call-graph question

- Ask: **"Who calls reindex_repo?"**
- ✅ The answer names the actual callers, taken from the call graph.

### Test 6: Clean PR (scanning and AI review)

```bash
git checkout -b test/first-pr
echo "# test" >> docs/FIRST_RUN.md
git commit -am "Test PR" && git push -u origin test/first-pr
```

Open a PR on GitHub, then within about 2 minutes:

- ✅ Jenkins builds the branch, and the PR shows the status
  **jenkins/pr-check: pending**, then **success**.
- ✅ **One comment** appears with a table (Secrets / Semgrep / Trivy / Linters /
  Tests / AI Review) and details sections.

### Test 7: A secret blocks the PR

On another branch, add a file containing a fake secret, e.g. `config.py` with:

```python
API_KEY = "x9Kq2LmP7vRt4WzN8bYc3HdF6jQs1AeU"
```

Push it and open a PR:

- ✅ The build fails at **Scan Secrets**.
- ✅ The status reads "Secret(s) detected — merge blocked".
- ✅ The AI Review stage never runs.

Close that PR and delete the branch afterwards.

### Test 8: Reindex on merge

- Merge the Test 6 PR into master.
- ✅ The next master build runs **Trigger Chatbot Reindex**, and the chatbot logs
  show `reindex jagannath15/aivertical finished: {...}`.

### Test 9: Branch protection

GitHub → repo → Settings → Branches → add a rule for `master`:

- tick **Require a pull request**
- tick **Require status checks**, then select `jenkins/pr-check`

From then on a failing PR can't be merged.

---

## 5. Day-to-day commands

| Task | Command |
|---|---|
| Status | `docker compose ps` |
| Logs | `docker compose logs -f chatbot` (or `jenkins`) |
| Stop everything | `docker compose down` (data is kept) |
| Start again | `docker compose up -d` |
| After `git pull` with code changes | `docker compose up -d --build` |
| After editing `.env` | `docker compose up -d` |
| After editing `jenkins/casc/jenkins.yaml` | `docker compose restart jenkins` |

---

## 6. Limits to know

- **The PR pipeline can only scan a repo that contains this project's
  `Jenkinsfile` and `scripts/` folder.** Jenkins runs the scripts from the
  checked-out repo, so today it scans AiVertical itself. Scanning other repos
  needs either a copy of these files in them or a change so Jenkins uses this
  repo's scripts for any repo. The chatbot is not limited this way: it can index
  any repo in `REPOS` or switched on at `/admin`.
- **PR tests run without a network** in the `sandbox` container, with only the packages in the Jenkins image. Tests that need
  the internet, a database or git history fail there.
- **Linting depends on the repo's root files.** The linter picks the language from
  `pyproject.toml`, `requirements.txt`, `package.json`, `go.mod` or `pom.xml`.
  This repo has none of them, so its Linters row says "none" and passes.
- **Builds are not instant.** Jenkins checks GitHub every minute instead of using
  a webhook, so builds start up to a minute late. A webhook needs a public URL.
- **There is no per-user limit on chatbot questions.** With public repos in
  `REPOS` or switched on at `/admin`, anyone with a GitHub account who can reach the URL can use your LLM
  budget.
- **Moving to another server** means updating `CHATBOT_PUBLIC_URL` and the OAuth
  App's callback URL (`MANUAL_STEPS.md` section 6).

If something goes wrong, see the troubleshooting tables in
[`FIRST_RUN.md`](FIRST_RUN.md#if-something-goes-wrong) and
[`MANUAL_STEPS.md`](MANUAL_STEPS.md#troubleshooting).
