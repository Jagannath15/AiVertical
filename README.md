# AiVertical

A self-hosted, AI-assisted code quality and knowledge platform for a small team,
running on one machine with Docker Compose.

- **PR scanning (Jenkins).** Every pull request is checked for secrets (Gitleaks),
  code issues (Semgrep), vulnerable dependencies (Trivy), lint and tests. The
  results arrive as **one PR comment** and a `jenkins/pr-check` status you can
  require before merging.
- **AI review.** An LLM reviews the diff, with the callers of each changed
  function as context (Python, JS/TS, Go, Java/C#, Ruby, PHP). Advisory, except
  high-confidence security findings, which block. A secret in the diff stops the
  build before anything is sent to the LLM.
- **Code chatbot.** Team members sign in with GitHub and ask questions about the
  repos they have access to: "what does this do?", "who calls X?", "show me the
  code for Y". Answers stream in and list their source files. The index updates
  on every merge to main.

Works with a cloud LLM (any OpenAI-compatible API) or a local one (Ollama, vLLM).
Nothing is sent to a cloud provider unless you set `LLM_ALLOW_CLOUD=true`.

## Quick start

```bash
python3 scripts/setup_env.py      # writes .env, generates secrets, asks for tokens
python3 scripts/preflight.py      # checks tokens, LLM, ports before you build
docker compose up -d --build      # Jenkins :8080, chatbot :3000
```

You'll need two GitHub tokens and a GitHub OAuth App first, and four Jenkins
credentials after. **Follow [`docs/FIRST_RUN.md`](docs/FIRST_RUN.md)**: it is the
whole path, in order, with a troubleshooting table.

## Layout

| Path | What |
|---|---|
| `docker-compose.yml` | Jenkins, Qdrant (vector DB) and the chatbot |
| `jenkins/` | Jenkins image and configuration-as-code (`casc/jenkins.yaml`) |
| `Jenkinsfile` | The PR pipeline |
| `scripts/` | Scanners' glue, AI review, PR comment, chatbot service, setup and preflight scripts |
| `chatbot/` | Chatbot image and its web page |
| `tests/` | Unit tests (`pip install -r requirements-dev.txt && python3 -m pytest tests/`) |
| `docs/GUIDE.md` | Features, architecture, setup and end-to-end tests in detail |
| `docs/FIRST_RUN.md` | First-run checklist |
| `docs/MANUAL_STEPS.md` | Detail for each manual step, moving hosts, troubleshooting |
| `docs/DECISIONS.md` | Why things are the way they are, most recent first |

## Ports

| Port | Service | Published |
|---|---|---|
| 8080 | Jenkins UI | yes |
| 50000 | Jenkins agents | yes |
| 3000 | Chatbot (`CHATBOT_PORT`) | yes |
| 6333 | Qdrant (no API key) | on 127.0.0.1 only, for debugging |
| 8001 | Chatbot reindex endpoint (needs a shared secret) | no, internal only |
