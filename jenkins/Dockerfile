FROM jenkins/jenkins:lts-jdk17

# Skip the interactive setup wizard; JCasC configures Jenkins on first boot
ENV JAVA_OPTS="-Djenkins.install.runSetupWizard=false"
ENV CASC_JENKINS_CONFIG="/var/jenkins_casc"

# Install plugins as the jenkins user (image default)
COPY jenkins/plugins.txt /usr/share/jenkins/ref/plugins.txt
RUN jenkins-plugin-cli --plugin-file /usr/share/jenkins/ref/plugins.txt

# ── System tools (root required) ──────────────────────────────────────────────
USER root

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 \
        python3-pip \
        python3-venv \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Gitleaks — bump GITLEAKS_VERSION to latest stable at https://github.com/gitleaks/gitleaks/releases
ARG GITLEAKS_VERSION=8.18.4
# Architecture-aware downloads (arm64 = Apple Silicon): an x64 binary on an
# arm64 host fails to execute, and the fail-closed secret gate would then
# block every PR.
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

# Trivy — bump TRIVY_VERSION to latest stable at https://github.com/aquasecurity/trivy/releases
ARG TRIVY_VERSION=0.76.2
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
      amd64) TV_ARCH=64bit ;; \
      arm64) TV_ARCH=ARM64 ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -sSfL \
      "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-${TV_ARCH}.tar.gz" \
      -o /tmp/trivy.tar.gz; \
    tar -xzf /tmp/trivy.tar.gz -C /usr/local/bin trivy; \
    chmod +x /usr/local/bin/trivy; \
    rm /tmp/trivy.tar.gz; \
    trivy --version

# Semgrep — pin version for reproducible builds.
# Check https://pypi.org/project/semgrep/ for latest stable before upgrading.
ARG SEMGREP_VERSION=1.186.0
# Semgrep gets its own venv: it pins opentelemetry-api~=1.37 while fastapi
# (needed by the chatbot tests below) requires >=1.44, so the two can't share
# one environment. Only the `semgrep` CLI is used (scripts/scan_code.sh), so
# a symlink onto PATH is all the pipeline needs.
RUN python3 -m venv /opt/semgrep \
    && /opt/semgrep/bin/pip install --no-cache-dir "semgrep==${SEMGREP_VERSION}" \
    && ln -s /opt/semgrep/bin/semgrep /usr/local/bin/semgrep

# Test dependencies for the Run Tests stage. Same pins as
# chatbot/requirements.txt and requirements-dev.txt - keep them in sync.
# (uvicorn and sentence-transformers are not imported by any test.)
RUN pip3 install --no-cache-dir --break-system-packages \
        "pytest>=7.4.0" \
        "httpx==0.29.0" \
        "qdrant-client==1.20.0" \
        "fastapi==0.165.2" \
        "itsdangerous==2.2.0" \
        "cryptography==51.0.1" \
        "PyJWT==2.15.1"

# ── Back to unprivileged jenkins user ─────────────────────────────────────────
USER jenkins

# Runs at every start. ".override": replace the copy in an existing Jenkins home
# too; without it, only a brand-new install would get changes.
COPY --chown=jenkins:jenkins jenkins/init.groovy.d/late-prs.groovy \
     /usr/share/jenkins/ref/init.groovy.d/late-prs.groovy.override

# The platform's review pipeline and scanners. Jobs the admin page creates run
# this copy against each repo they check out, so repos need no Jenkinsfile of
# their own, and a PR can't edit the scanners that judge it. Last in the file:
# changing scripts/ rebuilds only these two layers.
COPY --chown=jenkins:jenkins Jenkinsfile /opt/aivertical/Jenkinsfile
COPY --chown=jenkins:jenkins scripts/ /opt/aivertical/scripts/
