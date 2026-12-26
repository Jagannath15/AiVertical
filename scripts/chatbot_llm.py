"""AI model settings from the admin page: validation, a real test call and
the health check.

Any OpenAI-compatible API works. Raw replies and errors are never passed on
to the page: the address is typed by an admin, and could be any server the
chatbot can reach.
"""
import ipaddress
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from scripts.ai_review import LLM_USER_AGENT, is_cloud_endpoint

TEST_TIMEOUT_SECONDS = 30
HEALTH_TIMEOUT_SECONDS = 10
# Below this, reviewing a large PR has to wait for the limit again and again.
LOW_TOKENS_PER_MINUTE = 30_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would repeat the Authorization header to wherever a redirect
    points."""
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def origin(base_url: str) -> tuple:
    parts = urllib.parse.urlsplit(base_url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or (443 if parts.scheme == "https" else 80)


def host(base_url: str) -> str:
    return urllib.parse.urlsplit(base_url).hostname or ""


def resolve(base_url: str, model: str, api_key: str, allow_cloud: bool, current: dict) -> dict:
    """The complete settings to use, from what an admin typed. Raises
    ValueError with a message for the page.

    A blank key means "keep the saved one", but only for the same server:
    otherwise changing the address would send the saved key to it."""
    base_url = base_url.strip().rstrip("/")
    model = model.strip()
    api_key = (api_key or "").strip()
    try:
        parts = urllib.parse.urlsplit(base_url)
        valid = (parts.scheme in ("http", "https") and parts.hostname and not parts.username
                 and not parts.password and not parts.query and not parts.fragment and base_url.isascii()
                 and base_url.isprintable() and " " not in base_url and len(base_url) <= 300)
        parts.port  # raises for a bad port
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Enter the API address, such as https://api.groq.com/openai/v1")
    try:
        if ipaddress.ip_address(parts.hostname).is_link_local:
            # Cloud servers answer on 169.254.169.254 with their own credentials.
            raise PermissionError
    except PermissionError:
        raise ValueError("That address isn't allowed.")
    except ValueError:
        pass  # a name, not an IP address
    if not model or len(model) > 200 or not model.isprintable() or " " in model:
        raise ValueError("Enter the model's name, exactly as the provider writes it.")
    if len(api_key) > 1000 or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
        raise ValueError("That doesn't look like an API key.")

    cloud = is_cloud_endpoint(base_url)
    if cloud and parts.scheme != "https":
        raise ValueError("A provider on the internet needs an https:// address.")
    if cloud and not allow_cloud:
        raise ValueError(f"Confirm that code may be sent to {parts.hostname}.")
    if not api_key and current.get("base_url") and origin(current["base_url"]) == origin(base_url):
        api_key = current.get("api_key", "")
    if cloud and not api_key:
        raise ValueError(f"Enter the API key for {parts.hostname}.")
    return {"base_url": base_url, "model": model, "api_key": api_key, "allow_cloud": bool(cloud and allow_cloud)}


def _request(config: dict, path: str, body: dict = None):
    headers = {"Accept": "application/json", "User-Agent": LLM_USER_AGENT}
    if config.get("api_key"):
        headers["Authorization"] = f"Bearer {config['api_key']}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    return urllib.request.Request(config["base_url"].rstrip("/") + path, headers=headers,
                                  data=json.dumps(body).encode() if body is not None else None)


def _explain(error: Exception, config: dict) -> str:
    where = host(config["base_url"])
    if isinstance(error, urllib.error.HTTPError):
        if error.code in (401, 403):
            return f"{where} refused the API key."
        if error.code == 404:
            return f"{where} doesn't know the model “{config['model']}”, or the address is wrong."
        if error.code == 429:
            return f"{where} accepted the key, but its rate limit is used up right now. Try again later."
        return f"{where} answered with an error (HTTP {error.code})."
    if isinstance(error, (urllib.error.URLError, OSError)):
        return f"Couldn't reach {where}."
    return f"{where} didn't answer like an OpenAI-compatible API."


def try_chat(config: dict, opener=None, clock=time.monotonic) -> dict:
    """One tiny real question, so it proves address, key and model together."""
    started = clock()
    try:
        req = _request(config, "/chat/completions", {
            "model": config["model"], "messages": [{"role": "user", "content": "Reply with the word OK."}]})
        with (opener or _opener).open(req, timeout=TEST_TIMEOUT_SECONDS) as resp:
            message = json.loads(resp.read())["choices"][0]["message"]
            limit = resp.headers.get("x-ratelimit-limit-tokens")
        if not isinstance(message, dict):
            raise ValueError("no message")
    except Exception as e:
        return {"ok": False, "message": _explain(e, config)}
    text = f"{config['model']} answered in {clock() - started:.1f} seconds."
    if limit and limit.isdigit() and int(limit) < LOW_TOKENS_PER_MINUTE:
        text += (f" Your plan allows {int(limit):,} tokens a minute, so reviews of large pull requests "
                 "will be slow and may cover only part of them.")
    return {"ok": True, "message": text}


def check(config: dict, opener=None) -> tuple:
    """(state, detail) for the health panel. Lists the provider's models,
    which uses no tokens."""
    if not config.get("base_url") or not config.get("model"):
        return "warn", "No AI model set. Reviews skip the AI part, and the chatbot only lists files."
    where = host(config["base_url"])
    if is_cloud_endpoint(config["base_url"]) and not config.get("allow_cloud"):
        return "warn", f"Sending code to {where} isn't allowed yet. Confirm it under AI model."
    try:
        with (opener or _opener).open(_request(config, "/models"), timeout=HEALTH_TIMEOUT_SECONDS) as resp:
            models = {m.get("id") for m in json.loads(resp.read())["data"]}
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            return "ok", f"{where} is reachable. It has no model list, so use Test to check the model."
        return "error", _explain(e, config)
    except Exception as e:
        return "error", _explain(e, config)
    if config["model"] not in models:
        return "warn", f"{where} works, but doesn't list the model “{config['model']}”."
    return "ok", f"{config['model']} on {where}"
