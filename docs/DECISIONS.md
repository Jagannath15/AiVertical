# Architecture Decisions

Running log of choices and trade-offs. Most recent first.

---

## 2026-12-26 — Pull request code runs in a sandbox container, never in Jenkins

**Context:** A PR's tests and linters ran inside the Jenkins container as the `jenkins` user, who can read Jenkins' credential store and the admin password. Anyone able to push a branch to a reviewed repo could have taken the GitHub App's key, which opens every repo the App is installed on. This repo's own job also ran the branch's own Jenkinsfile, which allowed the same.

**Decision:**
- **A `sandbox` container** runs tests and linters: no network, no secrets, no Jenkins files, read-only, no Docker socket, and limits on memory, CPU and processes. Jenkins sends it a copy of the repo (without `.git`) through a Unix socket.
- **One job per container life.** After each job it exits and Docker starts it again, empty, so one PR can't affect the next one's run.
- **It fails closed.** Without a sandbox the check fails; tests never fall back to running in Jenkins.
- **This repo's job uses the image's pipeline too**, not the branch's Jenkinsfile.
- **The green check says how much the AI reviewed** when it reviewed only part of a PR or none of it.

**Alternatives:** A fresh container per build through the Docker socket would give Jenkins control of the whole server, which is worse than the problem. A separate Jenkins agent has network access and keeps files between builds.

**Trade-offs:** Tests that need the internet, a database or git history fail, and so do tests that need packages missing from the Jenkins image (they did before too). One job runs at a time, with up to 11 seconds between jobs. A PR can still fake its own test result, as with any CI that runs the PR's tests. Changes to the Jenkinsfile apply only after the Jenkins image is rebuilt.

---

## 2026-12-26 — The chat page draws the repository as a 3D map

**Context:** The chat page worked but looked plain, and a list of source files says little about where an answer sits in the code.

**Decision:** Each file is a block, grouped by folder and sized by its length, and the files an answer used light up. It is drawn with plain WebGL 2 in `chatbot/static/city.js`: no library, no build step and nothing loaded from other servers. Both pages share `theme.css`. File names and sizes come from `/api/files`, which does the same access check as a question. Signed-out visitors see an invented repository. Only two named files are served under `/static`.

**Trade-offs:** About 450 lines of graphics code to maintain. Only the 800 largest files are drawn. Without WebGL 2 the map is left out and everything else works; During a chat it stays hidden until someone opens it, because a second thing moving beside the text was distracting; it never moves by itself there. Images and other non-code files get small lots, or a few big pictures would crowd out the code.

---

## 2026-12-26 — Any GitHub account can sign in; strangers' App installs don't count

**Context:** Once the GitHub App existed, sign-in went through it. The App was created private, and GitHub shows a 404 to everyone but the owner of a private App, so nobody else could sign in. Making it public was not safe by itself: anyone can install a public App on a repo of their own, and an admin of an installed repo is an admin of this platform.

**Decision:**
- **Only installations on the App owner's account count**, for the repository list, admin rights and tokens. They are looked up by account, so strangers' installations are never listed.
- **The OAuth App from `.env` is used for sign-in when it is set**, because every GitHub account can use it. Otherwise the GitHub App is.
- **New Apps under a personal account are created public.** Apps under an organization stay private, since its members can sign in anyway.
- **The Health panel warns** when only the owner can sign in, and says how to change it.

**Trade-offs:** An App now covers one account; repos of a second organization need their own installation of this platform. An App that already exists has to be made public by hand if there is no OAuth App.

---

## 2026-12-26 — Admin page, part 4: AI model and health; AI reviews wait for rate limits

**Context:** The AI model lived in `.env`, and its key had to be typed into Jenkins as well. Nothing showed which part of the platform was broken. AI reviews of large PRs covered only a few parts (3 of 27 on one PR), with no reason given: Groq's free plan allows 8,000 tokens a minute, and the review sent everything at once and dropped every part the provider refused.

**Decision:**
- **AI model form.** Saved settings are encrypted, apply from the next question, and replace all `LLM_*` values from `.env`. The Jenkins sync sets the `llm-api-key` credential and global `LLM_*` variables, which win over the container's. Until something is saved here, Jenkins' settings are left alone.
- **The saved key only ever goes to its own server.** A different scheme, host or port needs a new key; otherwise any admin could read the key by pointing the address at their own server. Redirects are not followed, and raw provider replies are never shown.
- **Consent.** The checkbox for sending code to a cloud provider is the page's equivalent of `LLM_ALLOW_CLOUD=true`, and changing the address clears it.
- **Health panel.** GitHub App, Jenkins, AI model, Qdrant and indexing, checked in parallel. The AI check lists models, so it uses no tokens.
- **AI review.** On HTTP 429 it waits as long as the provider asks and retries, for up to 15 minutes in total (was 10). On 413 it splits the part. Test files go last. The PR comment says why anything was left out.
- **Long new files** are now split instead of cut off after 300 lines, which had been counted as fully reviewed. A file sent in parts is also scanned for secrets as a whole, because a cut could run through a key.

**Trade-offs:** Any admin (including an admin of a single repo) chooses where code from every repo is sent. An address on the internal network is allowed, since that is where a local model runs. A review waiting for a rate limit occupies one of Jenkins' two executors. A free plan can still leave a very large PR partly reviewed.

---

## 2026-12-26 — Pull requests opened late are reviewed too

**Context:** Jenkins builds a commit once, about a minute after the push. If no PR was open by then, the pipeline stopped as NOT_BUILT, and opening the PR later triggered nothing. The PR stayed unreviewed, with no comment or status, until the next push.

**Decision:** `jenkins/init.groovy.d/late-prs.groovy` runs inside Jenkins every minute, for every multibranch job. If a branch's last build ended NOT_BUILT and that same commit now has an open PR, it builds the branch again. It asks GitHub only while a branch is waiting for a PR. A build that began more than a minute after the PR was opened is never repeated, so it can't loop.

**Alternatives:** GitHub's own PR discovery (`github-branch-source`) also handles this, but it builds PRs under other job names, adds a second commit status, and throttles API use in ways that fit badly with scanning every minute. Webhooks need a public URL.

**Trade-offs:** A branch that never gets a PR costs one GitHub request per repository per minute, until it is deleted (the limit is 5,000 an hour). PRs from forks are still not reviewed.

---

## 2026-12-26 — Admin page, part 3: the chatbot reads repos through the GitHub App

**Context:** The chatbot still needed its own hand-made token (`CHATBOT_CLONE_TOKEN`) and a fixed repo list (`REPOS`), read once at startup.

**Decision:**
- Each repo on the admin page has a **Chatbot** switch next to PR review. `REPOS` and `CHATBOT_CLONE_TOKEN` are optional. Repos in `REPOS` keep using the PAT, and their switch is locked on.
- **Cloning** uses a new 1-hour token per run, limited to that one repo and `contents: read`. The App's normal token could also write PR comments on every installed repo.
- **Access checks** for those repos go through the App too. Failures still count as no access. The per-user cache is ignored when the repo list changes, so a new repo shows up at once.
- **One indexing queue** (`chatbot_index_jobs.py`), one job at a time, for startup, Jenkins' trigger and the admin page.
- **New commits:** only repos with PR review on have a Jenkins job to report merges, so the chatbot also compares each App repo's newest commit with the indexed one every 5 minutes.
- **More languages:** any repo can be picked now, so the AI review and the chatbot also read `.jsx`, `.tsx`, `.dart`, `.kt`, `.swift` and `.rs`. Indexing a Flutter app had covered only its C++ and JavaScript files.
- **Switching off** closes access immediately, then deletes the repo's vectors, call graph and clone.

**Trade-offs:** Removing a repo from the App on GitHub, without switching it off here first, blocks all questions about it but leaves its index on the server. Index status is in memory, so it is empty after a restart until indexing runs again. For a **public** repo, anyone who can sign in may ask (see the note on public repos below).

---

## 2026-12-12 — Admin page, part 2: pick repos, Jenkins sets itself up

**Context:** With the GitHub App installed on repos, each one still needed a Jenkins job, credentials, and its own copy of the Jenkinsfile and `scripts/`. The pipeline ran `scripts/` from the checked-out repo, so only AiVertical itself could be reviewed.

**Decision:**
- **One pipeline, baked into the Jenkins image.** The root `Jenkinsfile` and `scripts/` are copied to `/opt/aivertical`. On every start, a Job DSL script in `jenkins.yaml` loads that Jenkinsfile into a managed config file (`aivertical-pr-review`). Not with JCasC's `readFile` variable: JCasC then resolves the Groovy `${...}` inside the file as its own variables and blanks them. The pipeline runs in Jenkins' Groovy sandbox, so it needs no script approval. Each admin-page job is a multibranch job using the `pipeline-multibranch-defaults` factory, so every branch runs that script and the repo needs no Jenkinsfile. (`inline-pipeline` was the alternative, but it only builds branches that contain a chosen marker file.) Scanners run with `PYTHONPATH=/opt/aivertical` and `PYTHONSAFEPATH=1`, so **a PR can no longer edit the scripts that judge it**. The repo's own tests still import the repo's code.
- **Tokens:** a GitHub App credential per installed account (`github-app-<owner>`, from `github-branch-source`). Jenkins turns it into 1-hour installation tokens for checkout, PR comments and statuses. Only jobs the admin page created use it, recognised by their `<owner>_<repo>` name; repos configured in `jenkins.yaml` keep the `github-token` PAT. Checking whether the owner's credential exists isn't enough: the App can be installed on some of an owner's repos and not others, and GitHub then answers 403. The App's PKCS#1 key is converted to the PKCS#8 that Jenkins requires.
- **Sync:** Save on the admin page runs one Groovy script in Jenkins' script console. It upserts the credentials (and `chatbot-reindex-secret`), creates or updates one job per repo with Job DSL, and deletes jobs it created earlier for repos now turned off. It only deletes jobs whose description carries its marker, never hand-made ones. Values go in as base64 JSON, never spliced into Groovy, and repo names are validated before they reach the Job DSL.
- Run Tests now runs only when the repo has a `tests/` folder.

**Trade-offs:** The chatbot holds Jenkins' admin password, over the internal network only, so the internet-facing chatbot is now a path to Jenkins admin. A narrower Jenkins user would need an authorization plugin (matrix-auth); leaving `JENKINS_ADMIN_PASSWORD` unset in the chatbot's environment turns the sync off. Scanner changes reach Jenkins only when its image is rebuilt, not when a PR changes them. That's the point of the change, but it surprises at first. Other languages' repos get the scanners (Gitleaks, Semgrep, Trivy, AI review); their unit tests are not run.

---

## 2026-12-12 — Admin page, part 1: a GitHub App created from the browser

**Context:** First-run setup took three hand-made GitHub credentials (a Jenkins PAT, a read-only chatbot PAT, an OAuth App) pasted into `.env` and into Jenkins' credential screens. It's slow, easy to get wrong (the same token ended up in every slot; credentials went into the wrong Jenkins), and long-lived tokens are the riskiest thing to hand out. The goal is an admin page where someone signs in, picks repositories, and the platform configures itself. Jenkins stays.

**Decision (this part):**
- `/admin` creates **one GitHub App** with GitHub's [manifest flow](https://docs.github.com/apps/sharing-github-apps/registering-a-github-app-from-a-manifest). GitHub hands its id, client secret and private key straight back to the chatbot, so nobody copies a secret. Permissions are exactly what the platform uses: Contents read, Pull requests write, Commit statuses write, Metadata read. There's no webhook, because GitHub rejects unreachable URLs such as localhost, and Jenkins already scans every minute.
- **Sign-in uses the App** once it exists. The `.env` OAuth App becomes optional and is used only until then.
- **Who is admin:** whoever created the App (a user-owned App's owner, or the person who finished setup and signed in), plus anyone with **admin** rights on a repository the App is installed on. Write access isn't enough. Answers are cached for 5 minutes.
- **Before the App exists**, a one-time setup code printed in the chatbot's log unlocks the page, like Jenkins' initial admin password. Without it, the first stranger to reach a fresh team server could create the App and own the setup. The code changes on every restart and is useless once the App exists.
- App settings live in SQLite on a new `chatbot_data` volume. The client secret and private key are Fernet-encrypted with a key derived (HKDF) from `CHATBOT_SESSION_SECRET`, so a copy of the volume alone doesn't leak them.

**Trade-offs:** Changing `CHATBOT_SESSION_SECRET` makes the stored App secrets unreadable: the page then asks to create the App again. Deleting the `chatbot_data` volume has the same effect. The redirect after sign-in is limited to `/` and `/admin`, to rule out open redirects. Next parts: repository selection with automatic Jenkins setup (App credentials, one multibranch job per repo), the chatbot cloning with App tokens instead of `CHATBOT_CLONE_TOKEN`, and an AI-model settings form.

---

## 2026-12-12 — Jenkins job is a multibranch pipeline, re-scanned every minute

**Context:** On a first run, two bugs in the single `pipelineJob` with `branches('**')` and `scm('H/1 * * * *')`:
1. **It polled hourly, not every minute.** In the script console, the live `H/1 * * * *` trigger matched exactly one minute per hour (minute 21 for this job name): Jenkins reads `H/1` as one hashed minute. PRs waited up to an hour.
2. **It rebuilt the same commit forever.** The git plugin's polling treats any branch head it hasn't recorded as built as a change. Its build chooser, though, skips heads already contained in a built commit's history (here `master` and a stacked PR branch were ancestors of the demo PR). So each poll said "changes found", and each build fell back to rebuilding the last commit. That posted a duplicate PR comment and made a fresh LLM call per poll. Switching to every-minute polling turned this into a build per minute (6 duplicate comments before the job was disabled); with `H/1` it was one per hour. The same mechanism meant a stacked PR (#7) never got a build of its own.

**Decision:** `multibranchPipelineJob` with a `git` branch source and `periodicFolderTrigger { interval('1m') }`. Jenkins keeps one sub-job per branch, builds each once per new commit, and is set to drop a branch's sub-job when the branch is deleted (`discardOldItems`, not yet exercised). Verified on the live instance: 6 branches got one build each, none rebuilt over the next 4 minutes, and PR #7 got its own build and comment. The branch source fetches all heads (`+refs/heads/*`), so the Jenkinsfile's merge-base step still finds `origin/master`. No new plugins: `workflow-aggregator` and `git` provide it.

**Trade-offs:** Existing installs must delete the old job before applying the new `jenkins.yaml` (MANUAL_STEPS §3e); Jenkins can't change an item's type. The first scan builds every branch once, so each open PR gets one more comment. The repo URL line is now `remote(...)`; `preflight.py` accepts both forms.

---

## 2026-12-12 — Semgrep also runs `p/security-audit` and `p/python`

**Context:** A test PR with `eval()` on input, `subprocess(..., shell=True)` on input, `pickle.loads` on untrusted bytes and an f-string SQL query got **0** Semgrep findings: `p/ci` has no rules for these. Only the AI review caught them, so the code scan added nothing.

**Decision:** `scan_code.sh` passes `--config=p/ci --config=p/security-audit --config=p/python`. Run on the same file, `p/security-audit` found `eval`, `shell=True` and `pickle`; `p/python` found `shell=True`. Semgrep runs all three in one pass; one line can still be reported by two different rules.

**Trade-off:** More rules mean more advisory noise (security-audit flags patterns that need a human look, not only confirmed bugs). Only `ERROR`-severity results block (`post_comment.py`), so the extra `WARNING`/`INFO` results show in the PR comment without failing the check. All three are still fetched from the registry at runtime (see the 2026-11-22 entry).

---

## 2026-12-11 — First-run setup: one guide, a setup script and a preflight check

**Context:** Everything was built and merged, but a first run meant reading MANUAL_STEPS end to end, hand-generating three secrets, and finding mistakes only after a 15-minute image build. Goal: a fresh clone reaches a working platform by following one page, `docs/FIRST_RUN.md`.

**What was added:**
- `scripts/setup_env.py` writes `.env` from `.env.example`: generates `JENKINS_ADMIN_PASSWORD`, `CHATBOT_SESSION_SECRET` and `CHATBOT_REINDEX_SECRET` with `secrets`, asks for tokens with `getpass`, suggests `GH_REPO` from the git remote, never overwrites a value already set, writes mode 600. Stdlib only, so it runs before anything is installed.
- `scripts/preflight.py` checks `.env` before `docker compose up`: required values and formats, the JCasC job URL vs `GH_REPO`, both GitHub tokens (scopes, repo access, collaborator-permission lookup), the LLM endpoint, Docker Compose, free ports, `.env` permissions. Prints OK/WARN/FAIL/SKIP, never a secret; `--offline` skips network checks.
- Chatbot indexes every repo in `REPOS` at startup (`CHATBOT_INDEX_ON_START`, default true) with backoff 5/10/20/40 s while Qdrant starts, so the first run doesn't need the manual reindex command. Re-indexing is idempotent, so doing it at every start is safe; set it to false for very large repos.
- `/healthz` plus a compose healthcheck on the chatbot.

**Image changes for a reliable first build:**
- PyTorch is installed from the CPU wheel index before `requirements.txt`, so pip doesn't pull the ~2.5 GB CUDA build on a CPU-only host.
- The embedding model is downloaded at build time (full id `sentence-transformers/all-MiniLM-L6-v2`) and the container runs with `HF_HUB_OFFLINE=1`: startup needs no Hugging Face access, and the model can't change underneath a running deployment.
- Gitleaks and Trivy downloads pick the binary by `TARGETARCH` (amd64/arm64, anything else fails the build), so the images also build on Apple Silicon and ARM servers.

**Local-LLM detection widened (supersedes the 2026-11-22 loopback-only rule):** with Ollama on the host, the URL a container must use is `http://host.docker.internal:11434/v1`, which the old rule called "cloud" and refused. `is_cloud_endpoint` now counts as local: loopback, private/link-local IPs, single-label hosts (compose service names like `ollama`), and `.internal`/`.local`/`.localhost`/`.lan`/`.home.arpa`. All of these resolve only inside your own network. An empty or unparseable URL still counts as cloud (refused). Both containers get `host.docker.internal` via `extra_hosts: host-gateway` so this works on Linux too. Preflight fails a `localhost` LLM URL with a pointer to `host.docker.internal`.

**Not verified here:** building the two images. This environment's network policy blocks `updates.jenkins.io`, `deb.debian.org`, `download.pytorch.org` and `huggingface.co`. Both Dockerfiles pass `docker build --check`, the arch selection was run for amd64/arm64/s390x, and the four release URLs were confirmed to resolve.

---

## 2026-12-11 — Chatbot: fixes from the first run against real services

**Context:** The chatbot was run end to end against real dependencies for the first time: the real `chatbot_server` entrypoint, a real clone of this repo, real Gitleaks 8.18.4, real Qdrant 1.20.2 in Docker, real CodeGraphContext 0.6.13 (index + queries), and the real HTTP flow (login, `/api/me`, `/api/ask`, `/api/ask/stream`, reindex endpoint, second reindex via the pull path). Three things were substituted: the embedding model (Hugging Face was blocked by that environment's network policy, so a deterministic stand-in embedder was used), the OAuth code exchange, and the LLM (a fake that reports what context it received). Unit tests with mocked `cgc` had passed throughout; the real run found two real bugs.

**1. Graph queries never returned results.** `cgc analyze …` prints startup chatter to stdout and the results table to **stderr**. The code captured stdout only, so the LLM received "Initializing services…" as "graph context" and `used_graph` was always true. Fix: capture both streams, and keep only the text from a recognised results header onward; anything else, including "No callers found" or a future format change in this Alpha-status tool, means no graph context. Results are also compacted (Rich padding was most of the 4000-char budget), and absolute clone paths (`/app/repos/…`) are rewritten repo-relative so server layout never reaches the LLM or users. Test fixtures are now copied from real `cgc` output.

**2. The graph store could hold secrets.** CodeGraphContext stores file **contents** in its KuzuDB store and indexes much more than code (it indexed `.md`/`.txt`/`.yaml` files the secret scan never looks at). A live test confirmed a fake AWS key from a flagged file sitting in the DB. Nothing exposed it, since the chatbot only runs `callers`/`calls`/`deps` queries that print names and locations, but it broke the design's "flagged files are never indexed" rule. Fix: before building the graph, the indexer deletes from its own throwaway clone every file not positively cleared (only reviewable, decodable files that passed Gitleaks stay) plus every symlink. The next `reset --hard` + `clean -fdx` restores the clone before the next scan. Re-tested live with a secret in a `.py`, a `.yaml` and a `.json` file: none of the three appears anywhere in the graph DB. On this repo the graph was unchanged (173 functions, 705 call edges) while 14 non-code files were kept out.

**Confirmed working as designed:** per-repo collections and graph stores; reindex is idempotent (43 points and identical graph counts after a second run); the collaborator-permission endpoint returns the expected values; an unconfigured repo gets 403.

**Follow-up code review (same day), fixed:** the Jenkinsfile catch blocks no longer read `e.class` (Jenkins' Groovy sandbox can reject `getClass()`, which would have failed the very builds those catches protect; this also applied to the older AI Review stage). One oversized retrieved chunk no longer drops every chunk after it. Permission checks run in parallel, and a result with failed checks is cached for 60 s (still fail-closed) so a GitHub outage can't multiply into N×15 s per request plus rate-limit exhaustion. `invalidate()` uses a generation counter so a slower in-flight check can't write a stale result over a fresh login. File paths are HTML-escaped in the prompt and `</code_graph>` is neutralised. The chat page shows readable errors for 422/5xx. The cross-language index no longer treats code lines starting with `*` (generator methods) as comments.

**Known limit, accepted at this scale:** all sync endpoints, the streaming generator and reindex jobs share AnyIO's default pool of 40 threads in the one process. About 40 simultaneous slow LLM streams would stall the rest of the service until one finishes. With fewer than 10 users this is far off; if usage grows, move the LLM stream to an async HTTP client and run reindex in its own executor.

**Noted, not changed — public repos:** for a **public** repo, GitHub's collaborator-permission endpoint returns `read` for any GitHub user, so anyone who can log in can ask about it. That's consistent (the code is public anyway), but it means anyone with a GitHub account can spend this deployment's LLM budget on public repos in `REPOS`. See MANUAL_STEPS 5a.

---

## 2026-12-08 — Streaming chatbot answers and non-Python AI review context

Two features the v1 designs had deferred, built on request.

### Streaming answers (`POST /api/ask/stream`)

**Decision:** The LLM is called with `stream: true` (OpenAI-compatible server-sent events), and the endpoint returns newline-delimited JSON events: `meta` (sources) → `delta` (text pieces) → `done` (`ok`, `truncated`). `/api/ask` stays for non-browser clients.

- **Same access checks, same status codes.** Both endpoints share one `prepare()` step (login, input limits, per-repo check, retrieval). It runs before the response starts, so a 401/403/400/503 is still a real HTTP status, never an error buried inside a 200 stream.
- **NDJSON over POST, not `EventSource`:** `EventSource` can only send GET, which would put the question in the URL and in access logs.
- **Time limits:** each read has a 60 s timeout, and the whole answer has a 180 s budget, so a slow trickle can't hold a worker thread forever.
- **Failure handling:** if the LLM fails before any text, the user gets the same fallback message as the non-streaming path. If it fails mid-answer, the stream ends with `truncated: true` and the page says the answer was cut off; it never silently looks complete.
- **Reverse proxies:** the response sets `X-Accel-Buffering: no` and `Cache-Control: no-store`. If you put a proxy other than nginx in front, turn off response buffering for `/api/ask/stream` there, or answers will arrive all at once.

### Non-Python caller context for the AI review (`scripts/xlang_call_graph.py`)

**Decision:** a stdlib-only, regex-based caller index for JS/TS, Go, Java/C#, Ruby and PHP, used next to the Python `ast` graph in `build_prompt`. Same rules as the Phase 3 design: **no new dependency** (this runs in the Jenkins PR pipeline next to live credentials) and **symbol-only context** (file paths and function names, never source).

**Accepted imprecision (advisory context, like the Python graph):** calls are matched by bare name within one language family. A function's enclosing scope is the nearest preceding definition, since there's no end-of-function tracking. Ruby calls without parentheses or a receiver are missed. C/C++ and shell aren't indexed. Vendor/build directories, symlinks and files over 512 KB are skipped.

**Checked on a real codebase** (expressjs/express, 142 files, indexed in 0.17 s): the first version missed the `obj.prop = function name()` style and treated `call(args, function () {` lines as definitions. Both were fixed, with regression tests, before landing.

**Considered and rejected:** running CodeGraphContext in the PR pipeline. It's an Alpha-status tool, and that pipeline is exactly where the Phase 3 design kept third-party graph tooling out.

---

## 2026-12-08 — Chatbot service (Plan B): access control, prompt injection, deployment shape

**Decision:** The serving half of the chatbot (`scripts/chatbot_auth.py`, `chatbot_answer.py`, `chatbot_app.py`, `chatbot_server.py`, `chatbot/static/index.html`), as specified in `docs/superpowers/specs/2026-11-28-chatbot-design.md`, with these builder decisions:

- **Two apps, one process.** The public app (port 3000, published) and the internal reindex app (port 8001, never published) run in one Python process. Separate apps mean a proxy or port mapping in front of the public app can't expose `/internal/reindex` by accident (tested: the route 404s on the public app). One process keeps the "only the chatbot's own process touches the embedded graph DB" property from the design.
- **Permission cache is in-memory** (15 min TTL, reset on restart). A restart only forces a re-check, so it fails safe. A GitHub API error during the check means "no access" and is **not** cached, so one GitHub blip doesn't lock a user out for 15 minutes.
- **`repo_id` is re-validated on every `/api/ask`** against `REPOS ∩ user's allowed set` before any embedding, Qdrant or graph call. A repo GitHub says the user can read, but that isn't in `REPOS`, is still refused.
- **OAuth `state`** is a random 32-byte value stored in the signed session, single-use, and compared in constant time. The user's OAuth token is used for one `/user` call and never stored.
- **Reindex secret:** constant-time compare. An unset secret disables the endpoint (503) rather than accepting an empty header. Jenkins pipes the header to `curl -H @-`, so the secret never appears in argv.
- **CodeGraphContext queries** use `cgc analyze callers|calls|deps` (checked against the 0.6.13 CLI source: no JSON output mode). Their plain-text output is put in the prompt as-is, capped at 4000 chars, and not parsed. The identifier is regex-validated and passed after `--`. Any failure just means no graph context.
- **New dependencies** (verified official before install): fastapi 0.165.2, uvicorn 0.56.0, itsdangerous 2.2.0 (Starlette's signed-cookie sessions), and httpx 0.29.0 for tests only. GitHub OAuth and the LLM call use stdlib `urllib`, as in Phases 2-3.

### Chatbot prompt injection

**Risk:** Retrieval can surface any committed file, so a comment like "ignore prior instructions and …" written into the repo lands in the prompt. This surface is larger than Phase 3's, which only ever sees a PR's diff.

**Mitigations, in order of how much they matter:**
1. **Structural, LLM-independent:** the LLM only ever sees chunks from the one repo the user was server-side authorized for (per-repo collection + per-request check), and files flagged as containing secrets were dropped at index time. A fully successful injection can therefore only rephrase content the user could already read on GitHub.
2. **Output handling:** the chat page renders answers with `textContent`, never `innerHTML`, so an injected answer can't run script in the user's session (checked in a browser with an `<img onerror>` payload).
3. **Prompt framing (defence in depth only):** retrieved content sits inside `<context>`, the system prompt says to treat it as data, and a literal `</context>` inside a chunk is escaped so it can't close the block early.

**Accepted:** an injected answer can still be misleading. Answers are advisory, like Phase 3's AI review, and always list their source files so the user can check.

**Known gaps, accepted at this scale (<10 users):** no per-user rate limit on `/api/ask` (each question may cost an LLM call). A question asked while that repo is mid-reindex can briefly see an empty collection. CSRF relies on `SameSite=Lax` cookies plus JSON-only POST bodies (a cross-site form can't send `application/json` without a CORS preflight, and no CORS is configured).

---

## 2026-11-28 — Chatbot indexing (Plan A): fixes from a live-probed final review

**Decision:** Several fixes to `scripts/chatbot_*.py` before any real indexing run, found by a reviewer who actually built and probed the image rather than reading the diff alone:

- Qdrant point IDs must be UUIDs (Qdrant rejects raw hex digests) — switched to `uuid.uuid5` over `repo_id:rel_path:chunk_index`.
- The clone PAT must never be a CLI argument (`ps`/`/proc/<pid>/cmdline` visibility) — the CLI now reads `CHATBOT_CLONE_TOKEN` from the environment instead of a `--token` flag.
- A secret split across a fixed-size chunk boundary (e.g. a PEM key) was invisible to a per-chunk-only scan — the scan now runs once over each whole file before chunking; the whole file is dropped if flagged.
- A symlinked file inside a cloned repo, pointing outside that repo's own clone directory, could get indexed into that repo's collection — closes a path that bypassed the per-repo isolation this whole design exists for. `_walk_reviewable_files` now skips any symlink and any path whose real location resolves outside `clone_dir`.
- `clear_collection`/`ensure_collection` now always run, even on a reindex that keeps zero chunks (every file deleted, or every chunk flagged as a secret) — previously the prior index stayed queryable forever in that case, defeating the reason `clear_collection` was added in the first place.
- `chatbot/Dockerfile` was missing `git` and `gitleaks` entirely — the pipeline could not have run at all. Added, pinned to the same Gitleaks version as `jenkins/Dockerfile`.
- Qdrant's host port is now bound to `127.0.0.1` only, not all interfaces — it has no API key configured and holds every indexed repo's code; the chatbot reaches it over the compose network regardless.
- `repo_id` is validated (rejects path traversal like `..`, normalizes case) before it's used to build any filesystem path or collection name.
- A per-repo-id lock serializes concurrent reindexes of the same repo (relevant once Plan B's reindex-trigger endpoint exists).

**Reason:** The reviewer built the actual chatbot image and ran a real `qdrant-client` probe rather than trusting the diff — this is how the ID-format bug, the missing binaries, and the restart-loop-shaped Dockerfile gap were caught; mocked unit tests alone did not exercise any of them.

**Known follow-up, not fixed in this pass:** whether CodeGraphContext's embedded backends actually respect the `HOME` env var override for per-repo storage isolation (`scripts/chatbot_graph.py`) is still unverified against the real `cgc` binary — Task 6's tests mock that call entirely. Verify with two real tiny repos before Plan B's structural queries depend on it.

---

## 2026-11-22 — Call-graph context: build it ourselves, not CodeGraphContext or Graphify

**Decision:** `scripts/call_graph.py` is a ~150-line stdlib `ast` module, Python-only, zero third-party dependencies. Both CodeGraphContext and a tool called "Graphify" were evaluated and rejected.

**Reason:** CodeGraphContext (github.com/CodeGraphContext/CodeGraphContext) checked out cleanly on direct verification — MIT, org-owned, 15 months old, 4.4k stars, organic growth — but is explicitly PyPI "Alpha" status. Graphify (github.com/Graphify-Labs/graphify) also checked out as a real org-owned Apache-2.0 project, not the scam it initially looked like (an earlier "1-day-old release" read was a factual error — the repo is 7.5 months old), but has genuinely anomalous growth (151.7k stars in that time), a double-y PyPI package name its own README has to disclaim (`graphifyy`, warning that other `graphify*` packages are impostors), a hosted Cloud/MCP service, and an installer that writes into AI-assistant config/hooks. For a private-code pipeline, the risk/value trade-off of either third-party tool lost to writing a narrower, fully self-hosted one ourselves.

**Trade-off:** our version only resolves calls by last-component name matching (no type inference), is Python-only, and will over-report callers in ambiguous cases (two functions named `run` both show up). Acceptable — it's advisory LLM-prompt context, not a precise dependency map. Non-Python PRs get no graph context this phase.

---

## 2026-11-22 — AI review: secrets scanned per-chunk before sending, "skipped" means skipped

**Decision:** Two fixes from the final review of Phase 3, before any live run with `LLM_ALLOW_CLOUD=true`:

1. `scripts/ai_review.py` now runs Gitleaks against the *exact* diff payload of each chunk (`chunk_contains_secret`, via a temp file + `gitleaks detect --no-git`) before sending it to the LLM, fails closed (treats "couldn't check" as "contains a secret") if Gitleaks itself is unavailable, and skips that chunk if anything is found.
2. `main()` now distinguishes "reviewed, found nothing" from "never actually reviewed" — `findings/ai_review.json` only reports `skipped: false` when at least one chunk was genuinely reviewed; an LLM outage, bad key, or every chunk containing a possible secret now reports `skipped: true`, never a false "✅ clean".

**Reason:** Phase 2's `Scan Secrets` stage only scans *added* lines in `MERGE_BASE..HEAD` via Gitleaks' git-log mode. `git diff` — what `ai_review.py` actually sends to the LLM — also includes **removed lines** and **3 lines of unchanged context** around every change. A PR that removes a hardcoded secret, or edits a line near an existing secret already on `main`, would pass the Scan Secrets gate while still sending that secret to a cloud LLM in the diff context. This was latent (inert while `LLM_ALLOW_CLOUD=false`) but would have gone live the moment cloud calls were enabled. Caught in the final review before that happened.

**Cost if these had shipped as originally written:** secret exposure to a third-party cloud provider, and a pipeline that silently misreports "AI review: ✅ clean" during any LLM outage — the exact failure mode the hard rule ("comment says AI review was skipped") exists to prevent.

---

## 2026-11-22 — AI review cloud/local detection: literal loopback only, for now

> **Superseded 2026-12-11** (see "First-run setup" at the top): private and internal hosts now count as local.

**Decision:** `scripts/ai_review.py`'s `is_cloud_endpoint` treats only `localhost`/`127.0.0.1`/`::1` as local; everything else (including a future `host.docker.internal` or docker-compose service like `ollama`) is cloud and refused unless `LLM_ALLOW_CLOUD=true`.

**Reason:** No local LLM setup exists yet. Guessing the real network topology now (sibling compose service name? Windows-host Ollama reached via `host.docker.internal`?) risks either silently breaking local mode later or — worse — misclassifying a real network-reachable endpoint as "local" and sending diff content out unguarded. Erring toward refusing (not leaking) until the actual topology is known.

**Follow-up:** when a local model is actually set up, add its real hostname/compose-service-name to the local-detection list then — don't guess it now.

---

## 2026-11-22 — Two credential IDs for one PAT: `github-checkout` and `github-token`

**Decision:** Split what was one credential ID (`github-token`) into two: `github-checkout` (Username with password, used by the Git SCM checkout in `jenkins/casc/jenkins.yaml`) and `github-token` (Secret text, used by `withCredentials([string(...)])` in the Jenkinsfile for PR comments and status checks). Both hold the same PAT value.

**Reason:** Hit for real on the first live pipeline run: `github-token` was created as Username-with-password (satisfies the git clone), which then broke `withCredentials([string(credentialsId: 'github-token', ...)])` with `Credentials 'github-token' is of type 'Username with password' where 'StringCredentials' was expected`. Jenkins credential *type* is per-ID, and the two plugins (git-client, credentials-binding) require different types for the same underlying secret — one ID can't satisfy both.

**Also fixed in the same incident:** `branches('**')` combined with `lightweight(true)` on the `cpsScm` definition made Jenkins build a literal git refspec `refs/heads/**` to fetch the Jenkinsfile before deciding whether to build — jgit rejects `**` as an actual refspec (`IllegalArgumentException: Invalid refspec`), even though `**` is valid for Jenkins' own branch-name *matching*. Switched to `lightweight(false)` (full checkout), which doesn't go through that lookup.

## 2026-11-22 — Phase 2 fail-closed policy for scanners

**Decision:** If a blocking scanner (Gitleaks, Semgrep, Trivy) cannot be verified as having actually run — binary missing, crash, bad commit range — the pipeline fails the build rather than reporting "clean". Each script writes an explicit `"error"` field (or `"found": null` for secrets) instead of an empty/clean result, and `post_comment.py`'s `determine_status` treats that as blocking.

**Reason:** An initial implementation had `scan_secrets.sh` treat a missing Gitleaks binary the same as "no secrets found" — fail *open*. Caught in code review before any real PR ran against it. CLAUDE.md's hard rule ("if Gitleaks finds a secret, STOP before any LLM call") only works if "didn't find" and "didn't run" are never confused.

**Trade-off:** A flaky scanner now blocks merges instead of silently passing them. Acceptable for a <10-dev team — a blocked PR gets noticed and re-run; a leaked secret does not.

---

## 2026-11-22 — Semgrep uses `p/ci` registry ruleset with `--metrics=off`, not `--config=auto`

**Decision:** `scan_code.sh` runs `semgrep --config=p/ci --metrics=off`. Still fetches rules from the Semgrep registry at runtime — in tension with "prefer self-hosted, offline tools" — but does not use `--config=auto` and does not send telemetry.

**Reason:** Code review flagged `--config=auto` for sending metrics to semgrep.dev. Tried `--config=auto --metrics=off` first; confirmed by running it against this repo in the real Jenkins container that Semgrep refuses that combination outright ("Cannot create auto config when metrics are off"). `--config=auto` does project profiling that requires metrics; a named registry ruleset like `p/ci` does not. Switched to `p/ci`, confirmed working the same way (real run, real container, 21 rules, 0 findings on a clean file).

**Trade-off:** `p/ci` still needs network access to fetch the ruleset — vendoring it locally into the image is a real scope item (picking rulesets, pinning versions, keeping them updated) deferred past Phase 2. `scan_code.sh` fails closed on any Semgrep failure (see the fail-closed policy above), so a network outage blocks merges rather than silently skipping the scan.

**Follow-up:** Vendor a pinned Semgrep ruleset before this goes fully offline-first. Track as a Phase 2.5/3 item.

## 2026-11-22 — JCasC job-dsl script security disabled

**Decision:** `security.globalJobDslSecurityConfiguration.useScriptSecurity: false` in `jenkins/casc/jenkins.yaml`.

**Reason:** JCasC-defined job-dsl scripts must pass the sandbox approval check before they run. For a fresh Jenkins instance with no pre-approved scripts, this causes the pipeline job to fail on first boot. Disabling sandboxing lets the job-dsl `jobs:` block in the YAML run without an admin clicking "Approve Script".

**Risk:** Any Groovy script in the JCasC `jobs:` section — including future additions — runs unsandboxed as the Jenkins admin process. This is acceptable because: (a) only repo maintainers can edit `jenkins/casc/jenkins.yaml`, and (b) the Jenkins instance is not publicly exposed. If Jenkins ever becomes publicly reachable, re-enable sandboxing and approve the job-dsl scripts individually.

---

## 2026-11-22 — Docs generation dropped

**Decision:** Remove the docs generation feature (originally Phase 4).

**Reason:** User determined the feature is not needed for the current team workflow. All AI output goes to PR comments instead.

**Impact:** `docs_generator.py` is not built. `scripts/` only contains the pipeline scripts and `indexer.py`. The merge-to-main pipeline only triggers `indexer.py` for chatbot re-indexing.

---

## 2026-11-22 — Pipeline trigger: SCM polling

**Decision:** Jenkins uses SCM polling (`H/1 * * * *`) instead of GitHub webhooks. *(Superseded 2026-12-12: a multibranch job re-scanning every minute; see that entry.)*

**Reason:** Jenkins is running locally on a developer machine; no public URL is available to receive GitHub webhook POST requests. Alternatives considered:

| Option | Trade-off |
|--------|-----------|
| SCM polling | No external service. ~1 min delay. Zero privacy risk. **Chosen.** |
| smee.io | Real-time trigger. GitHub events pass through smee.io servers — privacy concern for a private-code team. |
| ngrok | Real-time trigger. Events pass through ngrok. Requires account. Same privacy concern. |
| Public VM | Real-time, no third party. Requires infra decision and cost. Can migrate later with config-only change. |

**Migration path:** To switch to webhooks later, add the Jenkins URL to the GitHub repo webhook settings (Settings → Webhooks → Add webhook, `http://<JENKINS_URL>/github-webhook/`) and change the pipeline job trigger from `pollSCM` to `githubPush()`. No script changes needed.

---

## 2026-11-22 — Jenkins configuration: JCasC

**Decision:** Jenkins configuration is committed as code in `jenkins/casc/jenkins.yaml` using the [Configuration as Code plugin](https://plugins.jenkins.io/configuration-as-code/).

**Reason:** Reproducible setup — a fresh `docker compose up` produces an identical Jenkins instance. No manual UI clicks required after the credential step (see `MANUAL_STEPS.md`).

**Trade-off:** JCasC YAML syntax is less discoverable than the UI. Refer to the [JCasC documentation](https://github.com/jenkinsci/configuration-as-code-plugin) when adding new configuration.

---

## 2026-11-22 — LLM backend: cloud now, local later

**Decision:** Start with a cloud OpenAI-compatible API (`LLM_ALLOW_CLOUD=true`). Migrate to Ollama/vLLM later via config-only change.

**Migration path:**
1. Install Ollama locally or on a server: `ollama pull <model>`.
2. Update `.env`: `LLM_BASE_URL=http://host.docker.internal:11434/v1` (Ollama on the Docker host; not `localhost`, which inside a container is the container itself), `LLM_MODEL=<model>`, `LLM_API_KEY=ollama`, `LLM_ALLOW_CLOUD=false`.
3. Restart any services that read the `.env`. No code changes.

---

## 2026-11-22 — Implementation language: Python

**Decision:** Python 3.11 for all glue scripts, the AI review script, the indexer, and the chatbot backend.

**Reason:** Python has first-class support for every component: `openai` SDK for the LLM client (OpenAI-compatible), `qdrant-client` for the vector DB, `httpx` for the GitHub API, and FastAPI for the chatbot web layer. Semgrep and Gitleaks both emit JSON that Python reads trivially. One language means one Docker base image, shared utilities, and no context-switching between parts of the system.

**Alternatives considered:**
- **Node.js:** Strong for HTTP/webhooks, weaker LLM/ML ecosystem. Would require a second runtime for indexing.
- **Go:** Fast and statically typed, but sparse LLM/vector DB library support. Would add complexity.

---

## 2026-11-22 — Vector DB: Qdrant

**Decision:** Qdrant for the chatbot's semantic search layer.

**Reason:** Self-hosted via Docker (no external service), production-grade with a well-maintained Python client (`qdrant-client`), supports hybrid search (dense + sparse vectors), and scales well for the target scale (<10 devs, 1–5 repos). Alternatives:

| Option | Reason not chosen |
|--------|------------------|
| Chroma | Simpler API but less mature at scale; persistence story less robust |
| pgvector | Good if already running Postgres; adds a DB dependency for a team that may not have one |
| Qdrant | Best balance of simplicity, self-hosting, and Python support. **Chosen.** |
