# Manual Steps

Steps you must perform by hand (GitHub account access, secrets, branch protection).
These cannot be scripted because they require human authorization.

> **Doing a first run?** Follow [`FIRST_RUN.md`](FIRST_RUN.md): it is the same
> steps in one ordered checklist, with `scripts/setup_env.py` writing `.env` and
> `scripts/preflight.py` checking it. This page has the detail behind each step.

---

## Table of Contents

0. [Prerequisites](#0-prerequisites)
1. [Create a GitHub Personal Access Token](#1-create-a-github-personal-access-token)
2. [Store the Token in Jenkins](#2-store-the-token-in-jenkins)
3. [Point Jenkins at Your Repository and Start It](#3-point-jenkins-at-your-repository-and-start-it)
3c. [Store the LLM API Key in Jenkins](#3c-store-the-llm-api-key-in-jenkins) *(Phase 3 step)*
4. [Enable Branch Protection on main](#4-enable-branch-protection-on-main) *(Phase 2 step)*
5. [Set Up the Code Chatbot](#5-set-up-the-code-chatbot) *(Phase 4 step)*
6. [When the Host Moves: Re-register the OAuth Callback](#6-when-the-host-moves-re-register-the-oauth-callback) *(Phase 4 step)*

---

## 0. Prerequisites

Install these before running any `docker compose` command.

### Docker Desktop (Windows, WSL2 backend)

1. Download Docker Desktop for Windows from **https://www.docker.com/products/docker-desktop/**.
2. Run the installer. When prompted, select **"Use WSL 2 instead of Hyper-V"** (recommended).
3. After install, start Docker Desktop from the Start menu. Wait for the whale icon in the system tray to show **"Docker Desktop is running"**.
4. Open a PowerShell or terminal window and verify:
   ```
   docker --version
   docker compose version
   ```
   Both should print version numbers without errors.

### Git

Confirm git is installed: `git --version`. If not, download from **https://git-scm.com/download/win**.

---

## 1. Create a GitHub Personal Access Token

> Required scope: **`repo`** (full repo access — needed for status checks, PR comments, and reading code for SCM polling).

1. Go to **GitHub → Settings → Developer settings → Personal access tokens → Tokens (classic)**.
2. Click **Generate new token (classic)**.
3. Set a note, e.g. `jenkins-ai-vertical`.
4. Set expiration to your preference (90 days or no expiry for a long-lived CI token).
5. Check the **`repo`** scope (top-level checkbox — this includes all sub-scopes).
6. Click **Generate token**.
7. **Copy the token now** — GitHub will not show it again.

---

## 2. Store the Token in Jenkins

> Jenkins needs the **same PAT** stored as **two separate credentials**,
> because two different consumers need two different credential types:
> - the Git SCM checkout (cloning the repo) needs **Username with password**
> - the Jenkinsfile's `withCredentials([string(...)])` call — used for PR
>   comments and status checks — strictly requires **Secret text**
>
> Using one credential ID for both fails with either `Invalid refspec` (if
> stored as Secret text, the checkout can't authenticate) or `Credentials
> 'github-token' is of type 'Username with password' where
> 'StringCredentials' was expected` (if stored as Username+password, the
> Jenkinsfile's string binding rejects it). This was hit for real — see
> `docs/DECISIONS.md`.

**Credential 1 — `github-checkout` (Username with password), for git clone:**

1. Open Jenkins at `http://localhost:8080`.
2. Go to **Manage Jenkins → Credentials → System → Global credentials → Add Credentials**.
3. Kind: **Username with password**.
4. Username: your GitHub username (anything non-empty works over HTTPS with a PAT).
5. Password: paste your GitHub PAT.
6. ID: `github-checkout` ← **this exact ID is used in `jenkins/casc/jenkins.yaml`**.
7. Description: `GitHub PAT for repo checkout`.
8. Click **Create**.

**Credential 2 — `github-token` (Secret text), for PR comments/status:**

1. Add Credentials again.
2. Kind: **Secret text**.
3. Secret: paste the **same** GitHub PAT.
4. ID: `github-token` ← **this exact ID is used in the Jenkinsfile**.
5. Description: `GitHub PAT for PR comments and status checks`.
6. Click **Create**.

Both credentials hold the same token value — they're just typed differently for the two different Jenkins plugins that consume it. Never paste the raw token into `jenkins.yaml` or any committed file.

---

## 3. Point Jenkins at Your Repository and Start It

### 3a. Set your repo name

The job's repo is the `remote(...)` line in `jenkins/casc/jenkins.yaml`
(currently `https://github.com/Jagannath15/AiVertical.git`). To scan another
repo, change that line and set `GH_REPO` in `.env` to the same `org/repo`;
`scripts/preflight.py` fails if the two differ.

### 3b. Create the `.env` file

```bash
python3 scripts/setup_env.py     # fills .env from .env.example, generates secrets
python3 scripts/preflight.py     # checks it before you build
```

`setup_env.py` never overwrites a value you've already set, so it is safe to
re-run. `.env` is gitignored and written with mode 600 — never commit it.

### 3c. Build and start Jenkins

From the project root (the folder containing `docker-compose.yml`):

```bash
# First run: build the image (5–10 min; downloads Jenkins LTS + tools)
docker compose up -d --build

# Check startup logs (wait until you see "Jenkins is fully up and running")
docker compose logs -f jenkins
```

Press **Ctrl-C** to stop following logs. Jenkins keeps running in the background.

### 3d. Verify Jenkins is running

1. Open **http://localhost:8080** in your browser.
2. Log in with username `admin` and the password you set in `JENKINS_ADMIN_PASSWORD`.
3. You should see the **Jenkins dashboard** — no setup wizard.
4. Under **Dashboard**, the multibranch job `ai-vertical-pr-review` should be listed;
   inside it, one sub-job per branch.
5. Click the job → **Configure** → under **Branch Sources**, verify the repository
   URL shows your actual `org/repo`.

**Upgrading from the single-pipeline job** (before 2026-12-12): Jenkins can't change
an existing job's type, so delete the old `ai-vertical-pr-review` job (job page →
**Delete Pipeline**) before applying the new `jenkins.yaml`. Its build history goes
with it; credentials are not affected.

### 3e. Apply JCasC changes

If you later edit `jenkins/casc/jenkins.yaml`, apply changes with:

```bash
docker compose restart jenkins
```

---

## 3c. Store the LLM API Key in Jenkins

> **Phase 3 step.** The `AI Review` stage needs an LLM API key to call a cloud
> provider (set `LLM_ALLOW_CLOUD=true` in `.env` to allow this — see
> `.env.example`). **This step is optional to do right away**: if the
> `llm-api-key` credential doesn't exist yet, the `AI Review` stage detects
> that and writes "skipped" into the PR comment instead of failing the build —
> safe to skip for now, not a blocker to merging.

1. Open Jenkins at `http://localhost:8080`.
2. Go to **Manage Jenkins → Credentials → System → Global credentials → Add Credentials**.
3. Kind: **Secret text**.
4. Secret: paste your LLM provider's API key.
5. ID: `llm-api-key` ← **this exact ID is used in the Jenkinsfile**.
6. Description: `LLM API key for AI code review`.
7. Click **Create**.

---

## 4. Enable Branch Protection on main

> **Phase 2 step.** The status check `jenkins/pr-check` is posted by `post_comment.py` (Phase 2). The Phase 1 stub Jenkinsfile does NOT post a status check, so GitHub will never show it as an option until Phase 2 is deployed.
>
> **Bootstrap order:** Complete this section AFTER Phase 2 is live and at least one pipeline run has posted a `jenkins/pr-check` status.

### Steps

1. Deploy Phase 2 and push a test PR. Wait for the pipeline to run and post the `jenkins/pr-check` status to GitHub.
2. Go to **GitHub → Your Repo → Settings → Branches → Add branch protection rule**.
3. Branch name pattern: `main`.
4. Check **Require a pull request before merging**.
5. Check **Require status checks to pass before merging**.
6. In the search box, type `jenkins` — select **`jenkins/pr-check`** (it appears after at least one Phase 2 pipeline run).
7. Check **Require branches to be up to date before merging**.
8. Check **Do not allow bypassing the above settings** (optional but recommended).
9. Click **Create**.

---

## 5. Set Up the Code Chatbot

> **Phase 4 step.** All of these values go in `.env` on the host running
> docker compose (they are env vars on the `chatbot` container), except the
> reindex secret, which Jenkins also needs as a credential (5d).

### 5a. Create the chatbot's read-only clone PAT

Only for repos listed in `REPOS`. Repos switched on at `/admin` are read through
the GitHub App and need no PAT.

This token reads every indexed repo **and** answers "can user X see repo Y?",
so it is a higher-value credential than anything in Phases 1-3. Scope it tightly.

1. GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Resource owner: the org that owns the repos. Repository access: **Only select repositories** → exactly the repos you'll list in `REPOS`. Never "All repositories".
3. Repository permissions: **Contents: Read-only**. (**Metadata: Read-only** is added automatically and is what the per-user permission check needs.) Nothing else.
4. Put it in `.env` as `CHATBOT_CLONE_TOKEN=...`, and list the repos as `REPOS=org/repo1,org/repo2`.
5. Check that it can see collaborator permissions. This should print a permission like `"read"` or `"admin"`:
   ```bash
   curl -s -H "Authorization: Bearer $CHATBOT_CLONE_TOKEN" \
     https://api.github.com/repos/ORG/REPO/collaborators/YOUR_GITHUB_LOGIN/permission | grep '"permission"'
   ```
   If this returns 403 or 404 for a repo you do have access to, every user will see
   "no access" for that repo (the check fails closed).

   **Public repos:** GitHub answers `"read"` for *any* GitHub user on a public repo,
   so anyone who can sign in with GitHub can ask about public repos in `REPOS`, and
   spend your LLM budget doing so. If that matters, keep public repos out of `REPOS`,
   or don't expose `CHATBOT_PUBLIC_URL` beyond your network.

### 5b. Register a GitHub OAuth App (identity only)

1. GitHub → **Settings → Developer settings → OAuth Apps → New OAuth App** (create it under the org if you can, so it doesn't depend on one person's account).
2. Homepage URL: your `CHATBOT_PUBLIC_URL`, e.g. `http://localhost:3000`.
3. Authorization callback URL: **`CHATBOT_PUBLIC_URL` + `/oauth/callback`**, e.g. `http://localhost:3000/oauth/callback`. It must match exactly.
4. Create it, then **Generate a new client secret**.
5. `.env`: `GITHUB_OAUTH_CLIENT_ID=...`, `GITHUB_OAUTH_CLIENT_SECRET=...`, `CHATBOT_PUBLIC_URL=...`.

The app requests only the `read:user` scope. It learns who the user is and nothing else. Repo access is checked server-side with the 5a token.

### 5c. Generate the session and reindex secrets

`scripts/setup_env.py` generates both. To do it by hand instead:

```bash
python3 -c "import secrets; print('CHATBOT_SESSION_SECRET=' + secrets.token_urlsafe(48))"
python3 -c "import secrets; print('CHATBOT_REINDEX_SECRET=' + secrets.token_urlsafe(48))"
```
Append both lines to `.env`. The chatbot refuses to start without a session
secret of at least 32 characters. Without a reindex secret it starts, but the
reindex endpoint refuses every request.

If you want LLM answers, also set `LLM_API_KEY` in `.env` (and `LLM_ALLOW_CLOUD=true`
for a cloud provider). Without it, the chatbot still returns the matching files.

### 5d. Store the reindex secret in Jenkins

1. Jenkins → **Manage Jenkins → Credentials → System → Global credentials → Add Credentials**.
2. Kind: **Secret text**. Secret: the same `CHATBOT_REINDEX_SECRET` value from 5c.
3. ID: `chatbot-reindex-secret` (**this exact ID is used in the Jenkinsfile**).
4. Click **Create**.

Optional to do right away. Without it, the `Trigger Chatbot Reindex` stage logs a message and moves on. It never fails a build.

### 5e. Start the chatbot and build the first index

```bash
docker compose up -d --build qdrant chatbot
docker compose logs -f chatbot        # wait for "Uvicorn running on ... :3000"
```

At startup the chatbot indexes every repo in `REPOS` (retrying while Qdrant
starts). Watch for `startup index org/repo finished: {...}` in the logs. After
that, each merge to main reindexes that repo (via Jenkins, 5d). Set
`CHATBOT_INDEX_ON_START=false` in `.env` to skip the startup pass.

To reindex a repo by hand, run this inside the container (the internal port 8001
is deliberately not published):

```bash
docker compose exec chatbot sh -c \
  'printf "X-Reindex-Secret: %s\n" "$CHATBOT_REINDEX_SECRET" | curl -fsS -X POST -H @- http://localhost:8001/internal/reindex/ORG/REPO'
```
It returns `{"accepted": ...}` straight away. Indexing then runs in the background, and `docker compose logs chatbot` shows `reindex org/repo finished: {...}`.
The embedding model is baked into the image at build time, so indexing needs no
internet access beyond cloning from GitHub.

Open `CHATBOT_PUBLIC_URL` and sign in with GitHub.

---

## 6. When the Host Moves: Re-register the OAuth Callback

GitHub OAuth Apps only redirect to their registered callback URL. If the
chatbot moves to a new host or port (CLAUDE.md: the server host is undecided),
login breaks until you:

1. Update `CHATBOT_PUBLIC_URL` in `.env` to the new public URL.
2. GitHub → the OAuth App from 5b → change **Homepage URL** and **Authorization callback URL** to the new `CHATBOT_PUBLIC_URL` (+ `/oauth/callback`).
3. If the new URL is `https://`, session cookies automatically become `Secure`. Make sure users actually reach it over HTTPS.
4. `docker compose up -d chatbot` to restart with the new value.

Do this together with any Jenkins webhook URL change for the same move.

---

## Troubleshooting

| Problem | Likely cause | Fix |
|---------|-------------|-----|
| Jenkins UI blank at `:8080` | Container not running | `docker compose ps`, then `docker compose logs jenkins` |
| "Invalid credentials" in Jenkins | PAT wrong or missing scope | Regenerate token with `repo` scope |
| Status check not appearing | Pipeline never ran | Trigger a manual build first |
| `\r` errors in shell scripts | CRLF line endings | Check `.gitattributes` is committed; re-clone or run `git checkout -- scripts/` |
| Chatbot login fails with GitHub "redirect_uri mismatch" | OAuth App callback URL ≠ `CHATBOT_PUBLIC_URL/oauth/callback` | Section 6 |
| Chatbot: signed in but "no access to any repository" | Clone PAT can't read collaborator permissions, or user isn't a collaborator | Run the check in 5a step 5 |
| Chatbot container exits at start | Missing required env var | `docker compose logs chatbot` names it, see 5a-5c |
