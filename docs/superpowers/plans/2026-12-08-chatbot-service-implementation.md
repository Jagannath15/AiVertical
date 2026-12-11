# Chatbot Service Implementation Plan (Plan B)

**Goal:** Build the serving half of Phase 4's chatbot on top of Plan A's indexer: identity-only GitHub OAuth login, a server-side per-repo permission check, retrieval (Qdrant vector search + optional CodeGraphContext structural query), an LLM answer with source file paths, a shared-secret internal reindex endpoint, a minimal chat page, and the Jenkins merge-to-main trigger.

**Spec:** `docs/superpowers/specs/2026-11-28-chatbot-design.md` · **Plan A:** `docs/superpowers/plans/2026-11-28-chatbot-indexing-implementation.md`

**Tech stack (verified official before install, per CLAUDE.md):**

| Package | Pin | Source |
|---|---|---|
| fastapi | 0.165.2 | github.com/fastapi/fastapi (Sebastián Ramírez) |
| uvicorn | 0.56.0 | github.com/Kludex/uvicorn (originally Encode) |
| itsdangerous | 2.2.0 | github.com/pallets/itsdangerous (needed by Starlette's signed-cookie `SessionMiddleware`) |
| httpx (dev only) | 0.29.0 | github.com/encode/httpx (needed by FastAPI's `TestClient`) |

Install command: `pip install fastapi==0.165.2 uvicorn==0.56.0 itsdangerous==2.2.0` (+ `httpx==0.29.0` for tests). GitHub OAuth and the OpenAI-compatible LLM call use stdlib `urllib`, matching `scripts/github_api.py` and `scripts/ai_review.py` - no OAuth or OpenAI SDK.

## Global constraints

- OAuth scope is `read:user` only. The user's GitHub token is used once to learn their login, then discarded - never stored in the session.
- Repo permission is checked server-side with `CHATBOT_CLONE_TOKEN` against `GET /repos/{o}/{r}/collaborators/{user}/permission`. Any error means "no access" (fail closed) and is not cached.
- Every `/api/ask` re-validates the requested `repo_id` against `REPOS ∩ user's cached allowed set` before touching Qdrant or the graph. The client's choice is never trusted.
- The reindex endpoint lives on a **separate internal app/port** (8001) that docker-compose never publishes. It also requires `X-Reindex-Secret` (constant-time compare). If `CHATBOT_REINDEX_SECRET` is unset, it refuses every request.
- The LLM call obeys the existing `LLM_ALLOW_CLOUD` gate exactly as Phase 3 does.
- Retrieved chunks and graph output are framed as untrusted data in the prompt. This is defence in depth only: access control and index-time secret dropping do not depend on the LLM behaving.
- Shared secrets never go in argv. The Jenkins trigger pipes the header to `curl -H @-`.

## Settled builder decisions (spec's "left to the builder")

- **Permission cache:** in-memory dict, 15-minute TTL, reset on restart. A restart just forces a re-check, so it fails safe.
- **Routing heuristic:** regexes for "who calls X" / "callers of X" / "where is X called" go to `cgc analyze callers`, "what does X call" goes to `cgc analyze calls`, and "what imports X" / "dependencies of X" go to `cgc analyze deps`. Anything else is vector search only. Vector search always runs.
- **CodeGraphContext query surface:** CLI only (checked in the 0.6.13 wheel). `analyze callers|calls|deps` print Rich tables with no JSON mode. *Corrected after the first real run (DECISIONS 2026-12-11):* the results go to stderr, so both streams are captured. Only the section after a recognised results header is kept, compacted and with repo-relative paths, capped at 4000 chars. Anything else means no graph context. The identifier is regex-validated and passed after `--`. The indexer also prunes non-cleared files from the clone before `cgc index`, because cgc stores file contents.
- **Chat UI:** one static HTML page with vanilla JS and no build step.

## Tasks

1. `scripts/chatbot_auth.py`: authorize URL, code exchange, `/user` lookup, `has_repo_access`, `PermissionCache`. Tests cover state handling, username validation, fail-closed errors, TTL expiry, and the PAT never being sent to the OAuth endpoints.
2. Retrieval: `chatbot_qdrant.search_chunks` (a missing collection returns `[]`), `chatbot_graph.query_repo_graph` (minimal env plus per-repo HOME, `--` before the identifier, timeout, truncation), and `chatbot_answer.classify_question`.
3. `scripts/chatbot_answer.py`: `build_messages` (explain vs code modes, delimited untrusted context), `call_chat_llm` (returns `None` on failure), `answer_question` (cloud gate, sources list).
4. `scripts/chatbot_app.py` + `scripts/chatbot_server.py` + `chatbot/static/index.html`: `create_public_app` (login, callback, logout, `/api/me`, `/api/ask`) and `create_internal_app` (`POST /internal/reindex/{owner}/{repo}`, 202 plus a background job). The server runs both apps on two ports in one process, so the embedded graph DB only ever has one writer. Tests use `TestClient` with injected fakes.
5. Wiring: compose (public port, internal port unpublished, new env vars), Dockerfile (static dir, CMD), requirements, `.env.example`, a Jenkinsfile `Trigger Reindex` stage (main/master only, fire-and-forget), DECISIONS entries, and MANUAL_STEPS (OAuth app registration, callback URL re-registration on host move, new secrets).

## Review focus

1. A user asks about a repo in `REPOS` that they have no GitHub access to. Expect 403, with no Qdrant or graph call made.
2. A user asks about a repo not in `REPOS`. Expect 403, even if GitHub would grant access.
3. The OAuth callback gets a missing or mismatched `state`. Expect a reject, with no token exchange.
4. A reindex call with a wrong or missing secret, or with the secret unset server-side. Expect 401/503, with no reindex.
5. A GitHub API error during the permission check. Expect "no access", and the result is not cached.
6. Graph query with an identifier like `--help` or `$(rm -rf)`. Expect it to be rejected before the subprocess runs.
