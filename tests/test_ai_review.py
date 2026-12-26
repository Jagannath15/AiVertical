import json
from unittest.mock import patch, MagicMock

from scripts.ai_review import (
    is_cloud_endpoint,
    build_chunks,
    build_prompt,
    call_llm,
    LLMRefused,
    review_chunks,
    split_chunk,
    chunk_contains_secret,
    get_changed_files,
    main,
)


import pytest as _pytest


@_pytest.mark.parametrize("url", [
    "http://host.docker.internal:11434/v1", "http://ollama:11434/v1", "http://192.168.1.20:8000/v1",
    "http://10.0.0.5/v1", "http://[::1]:8000/v1", "http://gpu-box.local:8000/v1", "http://127.0.0.1:11434/v1",
])
def test_is_cloud_endpoint_false_for_local_and_private_hosts(url):
    assert is_cloud_endpoint(url) is False


@_pytest.mark.parametrize("url", [
    "https://api.openai.com/v1", "https://api.groq.com/openai/v1", "http://8.8.8.8/v1", "", "not a url",
])
def test_is_cloud_endpoint_true_for_public_or_unknown(url):
    assert is_cloud_endpoint(url) is True


def test_is_cloud_endpoint_true_for_openai():
    assert is_cloud_endpoint("https://api.openai.com/v1") is True


def test_is_cloud_endpoint_false_for_localhost():
    assert is_cloud_endpoint("http://localhost:11434/v1") is False
    assert is_cloud_endpoint("http://127.0.0.1:11434/v1") is False
    assert is_cloud_endpoint("http://[::1]:11434/v1") is False


def test_build_chunks_one_chunk_for_small_file():
    chunks = build_chunks({"a.py": "line\n" * 10}, max_lines=300)
    assert len(chunks) == 1
    assert chunks[0]["file"] == "a.py"
    assert chunks[0]["chunk_index"] == 0
    assert chunks[0]["chunk_count"] == 1


def test_build_chunks_splits_oversized_file_by_hunk():
    hunk_a = "@@ -1,5 +1,5 @@\n" + "x\n" * 200
    hunk_b = "@@ -50,5 +50,5 @@\n" + "y\n" * 200
    chunks = build_chunks({"big.py": hunk_a + hunk_b}, max_lines=250)
    assert len(chunks) == 2
    assert all(c["file"] == "big.py" for c in chunks)
    assert chunks[0]["chunk_count"] == 2


def test_build_chunks_splits_a_long_new_file_without_losing_lines():
    body = [f"+line {i}" for i in range(1, 501)]
    chunks = build_chunks({"new.py": "@@ -0,0 +1,500 @@\n" + "\n".join(body) + "\n"}, max_lines=100)
    assert all(len(c["diff"].splitlines()) <= 100 for c in chunks)
    sent = [line for c in chunks for line in c["diff"].splitlines() if not line.startswith("@@")]
    assert sent == body
    assert chunks[1]["diff"].startswith("@@ -0,0 +100,99 @@\n+line 100\n")


def test_split_hunk_headers_count_removed_and_context_lines():
    hunk = "@@ -10,3 +20,3 @@ def f():\n a\n-b\n+c\n d\n\\ No newline at end of file\n"
    chunks = build_chunks({"a.py": hunk}, max_lines=3)
    assert [c["diff"].splitlines()[0] for c in chunks] == ["@@ -10,2 +20,1 @@", "@@ -12,1 +21,2 @@", "@@ -13,0 +23,0 @@"]


# --- rate limits and size limits ---

class Clock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def review(chunks, ask, secret=lambda diff: False):
    clock = Clock()
    with patch("scripts.ai_review.chunk_contains_secret", side_effect=secret):
        return review_chunks(chunks, ask, clock=clock, sleep=clock.sleep), clock


def chunk(name, lines=1):
    return build_chunks({name: f"@@ -0,0 +1,{lines} @@\n" + "+x\n" * lines}, max_lines=10_000)[0]


def test_review_waits_out_the_rate_limit_and_retries_the_same_chunk():
    ask = MagicMock(side_effect=[[], LLMRefused(429, 40.0), LLMRefused(429), [{"file": "b.py"}]])
    out, clock = review([chunk("a.py"), chunk("b.py")], ask)
    assert (out["reviewed"], out["total"], out["reason"]) == (2, 2, "")
    assert out["findings"] == [{"file": "b.py"}]
    assert clock.slept == [40.0, 20]
    assert [c.args[0]["file"] for c in ask.call_args_list] == ["a.py", "b.py", "b.py", "b.py"]


def test_review_gives_up_when_the_wait_exceeds_the_time_left():
    # A used-up daily limit: hours to wait.
    ask = MagicMock(side_effect=[[], LLMRefused(429, 7200.0)])
    out, clock = review([chunk("a.py"), chunk("b.py"), chunk("c.py")], ask)
    assert (out["reviewed"], out["total"]) == (1, 3)
    assert out["reason"] == "AI provider's rate limit reached" and clock.slept == []


def test_review_splits_a_chunk_the_provider_calls_too_large():
    seen = []

    def ask(c):
        seen.append(len(c["diff"].splitlines()))
        if seen[-1] > 60:
            raise LLMRefused(413)
        return []

    out, _ = review([chunk("big.py", 100)], ask)
    assert out["reviewed"] == out["total"] >= 2 and out["reason"] == ""
    assert split_chunk(chunk("small.py", 5)) == []


def test_review_reports_a_chunk_that_stays_too_large():
    out, _ = review([chunk("a.py", 100)], MagicMock(side_effect=LLMRefused(413)))
    assert out["reviewed"] == 0 and out["reason"] == "some parts too large for the AI provider"


def test_review_stops_at_once_on_a_bad_key_but_not_on_a_server_error():
    ask = MagicMock(side_effect=LLMRefused(401))
    out, _ = review([chunk("a.py"), chunk("b.py")], ask)
    assert ask.call_count == 1 and out["reason"] == "AI provider error (HTTP 401)"
    out, _ = review([chunk("a.py"), chunk("b.py")], MagicMock(side_effect=[LLMRefused(500), []]))
    assert out["reviewed"] == 1


def test_call_llm_passes_on_status_and_retry_after():
    import io
    import urllib.error
    error = urllib.error.HTTPError("u", 429, "Too Many", {"retry-after": "12.5"}, io.BytesIO(b""))
    with patch("urllib.request.urlopen", side_effect=error), _pytest.raises(LLMRefused) as e:
        call_llm("p", "https://api.openai.com/v1", "m", "k")
    assert (e.value.status, e.value.retry_after) == (429, 12.5)


def test_split_file_is_scanned_whole_and_tests_are_reviewed_last(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost/v1")
    monkeypatch.chdir(tmp_path)
    long_diff = "@@ -0,0 +1,400 @@\n" + "+k\n" * 400
    diffs = {"tests/test_a.py": "@@ -1 +1 @@\n+t\n", "long.py": long_diff, "b.py": "@@ -1 +1 @@\n+b\n"}
    asked = []
    # Only the uncut diff looks like a secret, as with a key cut in half.
    with patch("scripts.ai_review.get_changed_files", return_value=list(diffs)), \
         patch("scripts.ai_review.get_file_diff", side_effect=lambda f, _: diffs[f]), \
         patch("scripts.ai_review.chunk_contains_secret", side_effect=lambda d: d == long_diff), \
         patch("scripts.ai_review.call_llm", side_effect=lambda p, *a: asked.append(p) or []):
        main()
    assert ["File: b.py" in asked[0], "File: tests/test_a.py" in asked[1], len(asked)] == [True, True, 2]
    data = json.loads((tmp_path / "findings" / "ai_review.json").read_text())
    assert data["partial"] is True and data["reason"] == "possible secrets not sent"


def _mock_llm_response(content_str):
    body = json.dumps({"choices": [{"message": {"content": content_str}}]}).encode()
    m = MagicMock()
    m.read.return_value = body
    m.__enter__ = lambda s: s
    m.__exit__ = MagicMock(return_value=False)
    return m


def test_call_llm_parses_valid_json_findings():
    valid = json.dumps([{"file": "a.py", "line": 1, "severity": "low", "category": "style", "message": "nit"}])
    with patch("urllib.request.urlopen", return_value=_mock_llm_response(valid)):
        findings = call_llm("prompt", "https://api.openai.com/v1", "gpt-4o", "key")
    assert findings == [{"file": "a.py", "line": 1, "severity": "low", "category": "style", "message": "nit"}]


def test_call_llm_returns_none_on_malformed_json():
    with patch("urllib.request.urlopen", return_value=_mock_llm_response("not json at all")):
        findings = call_llm("prompt", "https://api.openai.com/v1", "gpt-4o", "key")
    assert findings is None


def test_call_llm_returns_none_on_network_error():
    with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
        findings = call_llm("prompt", "https://api.openai.com/v1", "gpt-4o", "key")
    assert findings is None


def test_main_skips_when_cloud_not_allowed(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "false")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.chdir(tmp_path)
    main()
    data = json.loads((tmp_path / "findings" / "ai_review.json").read_text())
    assert data["skipped"] is True
    assert "LLM_ALLOW_CLOUD" in data["reason"]


def test_main_writes_findings_when_cloud_allowed(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "true")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("MERGE_BASE", "HEAD")
    monkeypatch.chdir(tmp_path)
    with patch("scripts.ai_review.get_changed_files", return_value=[]):
        main()
    data = json.loads((tmp_path / "findings" / "ai_review.json").read_text())
    assert data["skipped"] is False
    assert data["findings"] == []


# --- C1: LLM down/timeout for every chunk must report skipped, not clean ---


def test_main_reports_skipped_when_every_chunk_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "true")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("MERGE_BASE", "HEAD")
    monkeypatch.chdir(tmp_path)
    with patch("scripts.ai_review.get_changed_files", return_value=["a.py"]), \
         patch("scripts.ai_review.get_file_diff", return_value="@@ -1,1 +1,1 @@\n+x\n"), \
         patch("scripts.ai_review.chunk_contains_secret", return_value=False), \
         patch("scripts.ai_review.call_llm", return_value=None):
        main()
    data = json.loads((tmp_path / "findings" / "ai_review.json").read_text())
    assert data["skipped"] is True
    assert "1" in data["reason"]


def test_main_marks_partial_when_some_chunks_fail(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "true")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("MERGE_BASE", "HEAD")
    monkeypatch.chdir(tmp_path)
    responses = [None, [{"file": "a.py", "line": 1, "severity": "low", "category": "style", "message": "ok"}]]
    with patch("scripts.ai_review.get_changed_files", return_value=["a.py", "b.py"]), \
         patch("scripts.ai_review.get_file_diff", return_value="@@ -1,1 +1,1 @@\n+x\n"), \
         patch("scripts.ai_review.chunk_contains_secret", return_value=False), \
         patch("scripts.ai_review.call_llm", side_effect=responses):
        main()
    data = json.loads((tmp_path / "findings" / "ai_review.json").read_text())
    assert data["skipped"] is False
    assert data["partial"] is True
    assert data["chunks_reviewed"] == 1
    assert data["chunks_total"] == 2


# --- C2: secrets in diff context/removed lines must never reach the LLM ---


def test_chunk_contains_secret_true_on_leak():
    result = MagicMock(returncode=1)
    with patch("subprocess.run", return_value=result):
        assert chunk_contains_secret("some diff text") is True


def test_chunk_contains_secret_false_when_clean():
    result = MagicMock(returncode=0)
    with patch("subprocess.run", return_value=result):
        assert chunk_contains_secret("some diff text") is False


def test_chunk_contains_secret_fails_closed_on_subprocess_error():
    with patch("subprocess.run", side_effect=FileNotFoundError("gitleaks not found")):
        assert chunk_contains_secret("some diff text") is True


def test_main_skips_chunk_containing_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "true")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("MERGE_BASE", "HEAD")
    monkeypatch.chdir(tmp_path)
    with patch("scripts.ai_review.get_changed_files", return_value=["a.py"]), \
         patch("scripts.ai_review.get_file_diff", return_value="@@ -1,1 +1,1 @@\n+secret\n"), \
         patch("scripts.ai_review.chunk_contains_secret", return_value=True) as mock_secret, \
         patch("scripts.ai_review.call_llm") as mock_llm:
        main()
    assert mock_llm.called is False
    data = json.loads((tmp_path / "findings" / "ai_review.json").read_text())
    assert data["skipped"] is True
    assert "secret" in data["reason"].lower()


# --- I1: a wrong-shaped (but valid-JSON) LLM response must not crash ---


def test_call_llm_drops_invalid_items_but_keeps_valid():
    raw = json.dumps(["oops", {"file": "a.py", "line": 1, "severity": "LOW", "category": "Style", "message": "nit"}])
    with patch("urllib.request.urlopen", return_value=_mock_llm_response(raw)):
        findings = call_llm("prompt", "https://api.openai.com/v1", "gpt-4o", "key")
    assert findings == [{"file": "a.py", "line": 1, "severity": "low", "category": "style", "message": "nit"}]


def test_call_llm_returns_empty_list_when_all_items_invalid():
    raw = json.dumps(["oops", 123, {"no_file_key": True}])
    with patch("urllib.request.urlopen", return_value=_mock_llm_response(raw)):
        findings = call_llm("prompt", "https://api.openai.com/v1", "gpt-4o", "key")
    assert findings == []


# --- I6: strip markdown code fences before parsing ---


def test_call_llm_strips_markdown_code_fences():
    fenced = "```json\n" + json.dumps([{"file": "a.py", "line": 1, "severity": "low", "category": "style", "message": "nit"}]) + "\n```"
    with patch("urllib.request.urlopen", return_value=_mock_llm_response(fenced)):
        findings = call_llm("prompt", "https://api.openai.com/v1", "gpt-4o", "key")
    assert findings == [{"file": "a.py", "line": 1, "severity": "low", "category": "style", "message": "nit"}]


# --- I2: review all configured file types, not just .py ---


def test_get_changed_files_pathspec_includes_non_python_patterns():
    with patch("subprocess.run", return_value=MagicMock(stdout="")) as mock_run:
        get_changed_files("HEAD^")
    args = mock_run.call_args[0][0]
    assert "*.js" in args
    assert "*.go" in args
    assert "Dockerfile" in args


# --- I3: caller context limited to functions the diff actually touches ---


def test_build_prompt_excludes_caller_context_outside_hunk_range():
    graph = {
        "callers": {"a.touched": ["b.main"], "a.untouched": ["b.other"]},
        "locations": {"a.touched": "a.py:5", "a.untouched": "a.py:50"},
    }
    chunk = {"file": "a.py", "diff": "@@ -1,10 +1,10 @@\n+x\n", "chunk_index": 0, "chunk_count": 1}
    prompt = build_prompt(chunk, graph)
    assert "a.touched" in prompt
    assert "a.untouched" not in prompt


def test_build_prompt_caps_caller_list():
    many_callers = [f"b.caller{i}" for i in range(15)]
    graph = {
        "callers": {"a.f": many_callers},
        "locations": {"a.f": "a.py:5"},
    }
    chunk = {"file": "a.py", "diff": "@@ -1,10 +1,10 @@\n+x\n", "chunk_index": 0, "chunk_count": 1}
    prompt = build_prompt(chunk, graph)
    assert "more" in prompt


# --- non-Python caller context (scripts/xlang_call_graph.py) ---

from scripts.xlang_call_graph import build_index


def _js_repo(tmp_path):
    (tmp_path / "util.js").write_text(
        "function touched() {\n  return 1;\n}\n" + "\n" * 40 + "function untouched() {\n}\n")
    (tmp_path / "app.ts").write_text("function main() {\n  touched();\n  untouched();\n}\n")
    return build_index(str(tmp_path))


def test_build_prompt_adds_js_callers_for_changed_functions_only(tmp_path):
    index = _js_repo(tmp_path)
    chunk = {"file": "util.js", "diff": "@@ -1,3 +1,3 @@\n+x\n", "chunk_index": 0, "chunk_count": 1}
    prompt = build_prompt(chunk, None, index)
    assert "Callers: util.js:touched is called by: app.ts:main" in prompt
    assert "untouched" not in prompt


def test_build_prompt_xlang_context_is_symbol_only(tmp_path):
    index = _js_repo(tmp_path)
    chunk = {"file": "util.js", "diff": "@@ -1,3 +1,3 @@\n+x\n", "chunk_index": 0, "chunk_count": 1}
    callers_lines = [l for l in build_prompt(chunk, None, index).splitlines() if l.startswith("Callers:")]
    assert callers_lines == ["Callers: util.js:touched is called by: app.ts:main"]


def test_build_prompt_ignores_xlang_index_for_python_and_unsupported_files(tmp_path):
    index = _js_repo(tmp_path)
    for f in ("a.py", "run.sh", "Dockerfile"):
        chunk = {"file": f, "diff": "@@ -1,3 +1,3 @@\n+x\n", "chunk_index": 0, "chunk_count": 1}
        assert "Callers:" not in build_prompt(chunk, None, index)


def test_main_sends_js_caller_context_to_llm(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("MERGE_BASE", "HEAD")
    monkeypatch.chdir(tmp_path)
    _js_repo(tmp_path)
    prompts = []
    with patch("scripts.ai_review.get_changed_files", return_value=["util.js"]), \
         patch("scripts.ai_review.get_file_diff", return_value="@@ -1,3 +1,3 @@\n+x\n"), \
         patch("scripts.ai_review.chunk_contains_secret", return_value=False), \
         patch("scripts.ai_review.call_llm", side_effect=lambda p, *a, **k: prompts.append(p) or []):
        main()
    assert len(prompts) == 1
    assert "Callers: util.js:touched is called by: app.ts:main" in prompts[0]
