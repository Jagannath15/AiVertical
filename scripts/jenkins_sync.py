"""Pushes the admin page's choices into Jenkins, so nobody configures
Jenkins by hand.

One sync makes Jenkins match the admin page:
- a GitHub App credential per account the App is installed on
  (`github-app-<owner>`); Jenkins turns it into 1-hour installation tokens,
- the `chatbot-reindex-secret` credential,
- the AI model, if it was set on the admin page: the `llm-api-key` credential
  and the LLM_* variables, for every job,
- one multibranch job per repo with PR review on, running the shared
  pipeline (managed file `aivertical-pr-review`, see jenkins.yaml),
- and it deletes jobs it created earlier for repos now turned off.

It talks to Jenkins' script console over the internal Docker network, as
Jenkins' admin user. The payload travels as base64 JSON, so no value is ever
spliced into Groovy source; repo names are validated before they reach the
Job DSL.
"""
import base64
import http.cookiejar
import json
import re
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import serialization

TIMEOUT_SECONDS = 60
PIPELINE_CONFIG_ID = "aivertical-pr-review"
MANAGED_MARKER = "Managed by the AiVertical admin page"
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/(?!\.+$)[A-Za-z0-9._-]{1,100}$")


class JenkinsSyncError(Exception):
    pass


def job_name(repo_id: str) -> str:
    """owner_repo: GitHub logins can't contain '_', so this never collides."""
    owner, repo = repo_id.lower().split("/", 1)
    return f"{owner}_{repo}"


def credentials_id(owner: str) -> str:
    return f"github-app-{owner.lower()}"


def to_pkcs8(pem: str) -> str:
    """GitHub issues PKCS#1 keys; Jenkins' GitHub App credential wants PKCS#8."""
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def build_payload(app_id: int, pem: str, review_repos: list, reindex_secret: str,
                  llm: dict = None) -> dict:
    repos = sorted({r.lower() for r in review_repos})
    bad = [r for r in repos if not _REPO_RE.match(r)]
    if bad:
        raise JenkinsSyncError(f"invalid repository id: {', '.join(bad)}")
    owners = sorted({r.split("/")[0] for r in repos})
    return {
        "config_id": PIPELINE_CONFIG_ID,
        "marker": MANAGED_MARKER,
        "app": {"id": str(app_id), "pem": to_pkcs8(pem), "owners": owners},
        "reindex_secret": reindex_secret,
        # None (nothing saved on the admin page) leaves Jenkins' own settings alone.
        "llm": llm and {
            # The pipeline requires the credential, also for a local model without a key.
            "api_key": llm["api_key"] or "not-needed",
            "env": {"LLM_BASE_URL": llm["base_url"], "LLM_MODEL": llm["model"],
                    "LLM_ALLOW_CLOUD": "true" if llm["allow_cloud"] else "false"},
        },
        "jobs": [{"name": job_name(r), "repo": r, "credentials": credentials_id(r.split("/")[0])} for r in repos],
    }


# Runs inside Jenkins. Reads PAYLOAD (JSON); prints one JSON line.
SYNC_GROOVY = r'''
import groovy.json.JsonOutput
import groovy.json.JsonSlurper
import com.cloudbees.plugins.credentials.CredentialsScope
import com.cloudbees.plugins.credentials.SystemCredentialsProvider
import com.cloudbees.plugins.credentials.domains.Domain
import hudson.slaves.EnvironmentVariablesNodeProperty
import hudson.util.Secret
import javaposse.jobdsl.dsl.DslScriptLoader
import javaposse.jobdsl.plugin.JenkinsJobManagement
import jenkins.model.Jenkins
import org.jenkinsci.plugins.configfiles.GlobalConfigFiles
import org.jenkinsci.plugins.github_branch_source.GitHubAppCredentials
import org.jenkinsci.plugins.plaincredentials.impl.StringCredentialsImpl

def data = new JsonSlurper().parseText(PAYLOAD)
def result = [credentials: [], created: [], updated: [], deleted: [], errors: []]

if (GlobalConfigFiles.get().getById(data.config_id) == null) {
    result.errors << "managed pipeline '${data.config_id}' is missing: restart Jenkins so jenkins.yaml loads it"
}

def provider = SystemCredentialsProvider.getInstance()
def store = provider.getStore()
def upsert = { cred ->
    def old = provider.getCredentials().find { it.id == cred.id }
    if (old) { store.updateCredentials(Domain.global(), old, cred) } else { store.addCredentials(Domain.global(), cred) }
    result.credentials << cred.id
}
data.app.owners.each { owner ->
    def c = new GitHubAppCredentials(CredentialsScope.GLOBAL, "github-app-" + owner,
        data.marker + ": GitHub App for " + owner, data.app.id, Secret.fromString(data.app.pem))
    c.setOwner(owner)
    upsert(c)
}
if (data.reindex_secret) {
    upsert(new StringCredentialsImpl(CredentialsScope.GLOBAL, "chatbot-reindex-secret",
        data.marker + ": chatbot reindex trigger", Secret.fromString(data.reindex_secret)))
}

def jenkins = Jenkins.get()
if (data.llm) {
    upsert(new StringCredentialsImpl(CredentialsScope.GLOBAL, "llm-api-key",
        data.marker + ": AI model key", Secret.fromString(data.llm.api_key)))
    // Global variables win over the container's LLM_* from docker-compose.yml.
    def properties = jenkins.getGlobalNodeProperties()
    def variables = properties.get(EnvironmentVariablesNodeProperty)
    if (variables == null) {
        variables = new EnvironmentVariablesNodeProperty([])
        properties.add(variables)
    }
    data.llm.env.each { name, value -> variables.getEnvVars().put(name, value) }
    jenkins.save()
}
def wanted = data.jobs.collect { it.name } as Set
data.jobs.each { j ->
    def existed = jenkins.getItem(j.name) != null
    def dsl = """
multibranchPipelineJob('${j.name}') {
    displayName('${j.repo}')
    description('${data.marker}: PR review for https://github.com/${j.repo}')
    branchSources {
        git {
            id('${j.name}')
            remote('https://github.com/${j.repo}.git')
            credentialsId('${j.credentials}')
        }
    }
    factory {
        pipelineBranchDefaultsProjectFactory {
            scriptId('${data.config_id}')
            useSandbox(true)
        }
    }
    triggers { periodicFolderTrigger { interval('1m') } }
    orphanedItemStrategy { discardOldItems { numToKeep(0) } }
}
"""
    try {
        new DslScriptLoader(new JenkinsJobManagement(System.out, [:], new File('.'))).runScript(dsl)
        (existed ? result.updated : result.created) << j.name
        if (!existed) { jenkins.getItem(j.name).scheduleBuild() }
    } catch (Exception e) {
        result.errors << "${j.repo}: ${e.message}"
    }
}

jenkins.getItems().findAll { item ->
    !(item.name in wanted) && (item.description ?: '').startsWith(data.marker)
}.each { item ->
    item.delete()
    result.deleted << item.name
}
println(JsonOutput.toJson(result))
'''


class JenkinsClient:
    def __init__(self, url: str, user: str, password: str, opener=None):
        self.url = url.rstrip("/")
        auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {auth}"}
        # Jenkins ties the CSRF crumb to the session cookie.
        self._opener = opener or urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _call(self, path: str, data: bytes = None, headers: dict = None, timeout: int = TIMEOUT_SECONDS) -> bytes:
        req = urllib.request.Request(self.url + path, data=data, headers={**self._headers, **(headers or {})},
                                     method="POST" if data is not None else "GET")
        with self._opener.open(req, timeout=timeout) as resp:
            return resp.read()

    def count_jobs(self) -> int:
        return len(json.loads(self._call("/api/json?tree=jobs[name]", timeout=10)).get("jobs", []))

    def run_groovy(self, script: str, **bindings) -> str:
        crumb = json.loads(self._call("/crumbIssuer/api/json"))
        # Bindings become Groovy string variables. Values travel base64-encoded,
        # so no value is ever spliced into Groovy source.
        prelude = ""
        for name, value in bindings.items():
            if not re.match(r"^[A-Z_]+$", name):
                raise ValueError(f"bad binding name {name!r}")
            encoded = base64.b64encode(value.encode()).decode()
            prelude += f"def {name} = new String('{encoded}'.decodeBase64(), 'UTF-8')\n"
        body = urllib.parse.urlencode({"script": prelude + script}).encode()
        return self._call("/scriptText", data=body,
                          headers={crumb["crumbRequestField"]: crumb["crumb"],
                                   "Content-Type": "application/x-www-form-urlencoded"}).decode()


def sync(client: JenkinsClient, payload: dict) -> dict:
    out = client.run_groovy(SYNC_GROOVY, PAYLOAD=json.dumps(payload))
    last = [line for line in out.strip().splitlines() if line.startswith("{")]
    if not last:
        # Groovy errors come back as a stack trace in the response body.
        raise JenkinsSyncError("Jenkins didn't run the sync: " + out.strip()[:300])
    return json.loads(last[-1])
