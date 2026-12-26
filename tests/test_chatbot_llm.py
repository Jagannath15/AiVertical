import io
import json
import urllib.error
from unittest.mock import MagicMock

import pytest

from scripts.chatbot_llm import _NoRedirect, check, try_chat

CONFIG = {"base_url": "https://api.example.com/v1", "model": "m1", "api_key": "k-secret", "allow_cloud": True}


def opener(body=None, headers=None, status=None):
    op = MagicMock()
    if status:
        op.open.side_effect = urllib.error.HTTPError("u", status, "raw", {}, io.BytesIO(b"raw provider text"))
    else:
        resp = op.open.return_value.__enter__.return_value
        resp.read.return_value = json.dumps(body).encode()
        resp.headers = headers or {}
    return op


CHAT = {"choices": [{"message": {"content": "OK"}}]}


def test_try_chat_sends_a_real_question_and_mentions_a_low_limit():
    op = opener(CHAT, {"x-ratelimit-limit-tokens": "8000"})
    result = try_chat(CONFIG, opener=op)
    assert result["ok"] and "8,000 tokens a minute" in result["message"]
    req = op.open.call_args.args[0]
    assert req.full_url == "https://api.example.com/v1/chat/completions"
    assert json.loads(req.data)["model"] == "m1" and req.get_header("Authorization") == "Bearer k-secret"
    assert "tokens a minute" not in try_chat(CONFIG, opener=opener(CHAT))["message"]


@pytest.mark.parametrize("status,text", [(401, "refused the API key"), (404, "doesn't know the model"),
                                         (429, "rate limit"), (302, "HTTP 302"), (500, "HTTP 500")])
def test_try_chat_explains_errors_without_the_raw_reply(status, text):
    result = try_chat(CONFIG, opener=opener(status=status))
    assert not result["ok"] and text in result["message"]
    assert "raw" not in result["message"] and "k-secret" not in result["message"]


@pytest.mark.parametrize("body", [{}, [], {"choices": []}, {"choices": [{"message": None}]}])
def test_try_chat_refuses_replies_of_the_wrong_shape(body):
    assert "OpenAI-compatible" in try_chat(CONFIG, opener=opener(body))["message"]


def test_redirects_are_not_followed_with_the_key():
    assert _NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example") is None


def test_check_looks_for_the_model():
    assert check(CONFIG, opener=opener({"data": [{"id": "m1"}]}))[0] == "ok"
    assert check(CONFIG, opener=opener({"data": [{"id": "other"}]}))[0] == "warn"
    assert check(CONFIG, opener=opener(status=401))[0] == "error"
    assert check(CONFIG, opener=opener(status=404))[0] == "ok"
    assert check({**CONFIG, "allow_cloud": False}, opener=MagicMock(side_effect=AssertionError))[0] == "warn"
    assert check({}, opener=None)[0] == "warn"
