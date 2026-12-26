import base64
import json
import re
import urllib.parse

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from scripts.jenkins_sync import (MANAGED_MARKER, PIPELINE_CONFIG_ID, SYNC_GROOVY, JenkinsClient, JenkinsSyncError,
                                  build_payload, credentials_id, job_name, sync, to_pkcs8)


@pytest.fixture(scope="module")
def pkcs1_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption()).decode()


def test_job_names_cannot_collide():
    # GitHub logins have no '_', so owner_repo splits back unambiguously.
    assert job_name("Acme-Co/web_app") == "acme-co_web_app"
    assert job_name("acme/co-web") != job_name("acme-co/web")
    assert credentials_id("Acme-Co") == "github-app-acme-co"


def test_jenkinsfile_recognises_admin_page_jobs_by_the_same_name():
    # The pipeline picks the App credential by job name, so both sides must
    # build that name the same way (lower-case, '/' becomes '_').
    with open("Jenkinsfile", encoding="utf-8") as f:
        text = f.read()
    assert "env.JOB_NAME.split('/')[0] == env.GH_REPO.toLowerCase().replace('/', '_')" in text
    assert job_name("Acme/Web.App") == "Acme/Web.App".lower().replace("/", "_")


# Full PEM header lines are avoided below: the secret scanner flags them.
def test_github_pkcs1_key_becomes_pkcs8_for_jenkins(pkcs1_pem):
    assert "BEGIN RSA PRIVATE" in pkcs1_pem.splitlines()[0]
    assert "BEGIN PRIVATE" in to_pkcs8(pkcs1_pem).splitlines()[0]


def test_payload_has_one_credential_per_owner_and_one_job_per_repo(pkcs1_pem):
    p = build_payload(42, pkcs1_pem, ["Acme/Web", "acme/api", "bob/tool", "acme/web"], "reindex")
    assert p["app"]["id"] == "42" and p["app"]["owners"] == ["acme", "bob"]
    assert "BEGIN PRIVATE" in p["app"]["pem"].splitlines()[0]
    assert p["jobs"] == [
        {"name": "acme_api", "repo": "acme/api", "credentials": "github-app-acme"},
        {"name": "acme_web", "repo": "acme/web", "credentials": "github-app-acme"},
        {"name": "bob_tool", "repo": "bob/tool", "credentials": "github-app-bob"},
    ]
    assert p["config_id"] == PIPELINE_CONFIG_ID and p["marker"] == MANAGED_MARKER
    assert p["reindex_secret"] == "reindex"


@pytest.mark.parametrize("repo", ["acme/it's", "acme/a b", "../x", "acme", "acme/x/y", "-acme/x", "acme/x'",
                                  "acme/..", "acme/."])
def test_payload_rejects_repo_ids_that_could_escape_the_job_dsl(pkcs1_pem, repo):
    with pytest.raises(JenkinsSyncError):
        build_payload(42, pkcs1_pem, [repo], "")


def test_groovy_only_reads_values_from_the_payload():
    # Values must come from PAYLOAD, never be formatted into the script.
    assert "PAYLOAD" in SYNC_GROOVY and "{payload" not in SYNC_GROOVY
    # Outside the sandbox every pipeline change would need manual approval.
    assert "useSandbox(true)" in SYNC_GROOVY
    assert "item.delete()" in SYNC_GROOVY and "startsWith(data.marker)" in SYNC_GROOVY


class FakeOpener:
    def __init__(self, script_output):
        self.requests = []
        self.script_output = script_output

    def open(self, req, timeout=None):
        self.requests.append(req)
        if req.full_url.endswith("/crumbIssuer/api/json"):
            body = {"crumbRequestField": "Jenkins-Crumb", "crumb": "c123"}
            return _Resp(json.dumps(body).encode())
        return _Resp(self.script_output.encode())


class _Resp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_sync_sends_crumb_and_base64_payload_and_parses_result():
    opener = FakeOpener('log line\n{"credentials":["github-app-acme"],"created":["acme_web"],'
                        '"updated":[],"deleted":[],"errors":[]}\n')
    client = JenkinsClient("http://jenkins:8080/", "admin", "pw", opener=opener)
    payload = {"jobs": [{"repo": "acme/web", "note": "it's \"quoted\" ${injection}"}]}
    result = sync(client, payload)
    assert result["created"] == ["acme_web"]

    crumb_req, script_req = opener.requests
    assert crumb_req.full_url == "http://jenkins:8080/crumbIssuer/api/json"
    assert script_req.full_url == "http://jenkins:8080/scriptText"
    assert script_req.get_header("Jenkins-crumb") == "c123"
    assert script_req.get_header("Authorization") == "Basic " + base64.b64encode(b"admin:pw").decode()
    script = urllib.parse.parse_qs(script_req.data.decode())["script"][0]
    # The odd characters only exist base64-encoded in the script.
    assert "${injection}" not in script and "it's" not in script
    encoded = re.search(r"def PAYLOAD = new String\('([A-Za-z0-9+/=]+)'", script).group(1)
    assert json.loads(base64.b64decode(encoded)) == payload


def test_sync_raises_when_jenkins_returns_a_stack_trace():
    client = JenkinsClient("http://jenkins:8080", "admin", "pw",
                           opener=FakeOpener("groovy.lang.MissingPropertyException: No such property"))
    with pytest.raises(JenkinsSyncError, match="MissingPropertyException"):
        sync(client, {})


def test_bad_binding_names_are_refused():
    client = JenkinsClient("http://jenkins:8080", "admin", "pw", opener=FakeOpener("{}"))
    with pytest.raises(ValueError):
        client.run_groovy("println 1", **{"x = 1; evil": "v"})


def test_ai_settings_reach_jenkins_only_when_saved_on_the_admin_page(pkcs1_pem):
    assert build_payload(42, pkcs1_pem, [], "")["llm"] is None
    llm = {"base_url": "http://ollama:11434/v1", "model": "m", "api_key": "", "allow_cloud": False}
    # The pipeline fails without the credential, so a keyless model gets a stand-in.
    assert build_payload(42, pkcs1_pem, [], "", llm=llm)["llm"] == {
        "api_key": "not-needed",
        "env": {"LLM_BASE_URL": "http://ollama:11434/v1", "LLM_MODEL": "m", "LLM_ALLOW_CLOUD": "false"}}
    assert "if (data.llm)" in SYNC_GROOVY
