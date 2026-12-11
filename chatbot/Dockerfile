FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Gitleaks — same pin as jenkins/Dockerfile (ARG GITLEAKS_VERSION there);
# chatbot_indexer.py reuses scripts.ai_review.chunk_contains_secret, which
# shells out to the `gitleaks` binary, so it must exist in this image too.
# Architecture-aware: on an arm64 host (Apple Silicon) an x64 binary would
# fail to execute, the fail-closed scan would then flag EVERY file, and the
# chatbot would silently index nothing.
ARG GITLEAKS_VERSION=8.18.4
ARG TARGETARCH
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
      amd64) GL_ARCH=x64 ;; \
      arm64) GL_ARCH=arm64 ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -sSfL \
      "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${GL_ARCH}.tar.gz" \
      -o /tmp/gitleaks.tar.gz; \
    tar -xzf /tmp/gitleaks.tar.gz -C /usr/local/bin gitleaks; \
    chmod +x /usr/local/bin/gitleaks; \
    rm /tmp/gitleaks.tar.gz; \
    gitleaks version

# CPU-only PyTorch first: sentence-transformers would otherwise pull the
# CUDA build from PyPI (several GB of GPU libraries this service never uses).
ARG TORCH_VERSION=2.15.0
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu "torch==${TORCH_VERSION}"

COPY chatbot/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the embedding model into the image, then forbid Hugging Face network
# access at runtime: the design requires embeddings to be fully local, and
# this also means the first question never waits on a model download.
ENV HF_HOME=/app/hf
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"
ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

# This service imports from the same scripts.* modules the PR pipeline uses
# (e.g. scripts.ai_review.chunk_contains_secret, scripts.chatbot_indexer) -
# keep both trees in sync.
COPY scripts/ scripts/
COPY chatbot/static/ chatbot/static/

# Public app on 3000 (published by docker-compose), internal reindex app on
# 8001 (never published) - both served by this one process.
EXPOSE 3000
CMD ["python", "-m", "scripts.chatbot_server"]
