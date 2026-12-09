"""OpenAI text generation (Chat Completions), used to turn an uploaded AUP into
the 14 policy cards (aup_upload.py).

API (platform.openai.com/docs/api-reference/chat/create):
    POST {OPENAI_BASE_URL}/chat/completions          default base https://api.openai.com/v1
    Authorization: Bearer <OPENAI_API_KEY>
    {"model", "messages", "max_completion_tokens", "response_format"?, "temperature"?}
    → {"choices": [{"message": {"content"}, "finish_reason"}], "usage"}

AIDL uses the company's paid OpenAI API account. OpenAI doesn't use data sent
through its API to train its models (unless the account opts in), which is what
Google's Limited Use rules require for Gmail attachments sent here.

429 and 5xx are retried with back-off. The API key is never logged or returned.

Settings (env): OPENAI_API_KEY (required), OPENAI_MODEL, OPENAI_BASE_URL,
OPENAI_TIMEOUT, OPENAI_MAX_TOKENS, OPENAI_TEMPERATURE (empty = the model's
default; reasoning models accept no other value).
"""

from __future__ import annotations

import logging
import time

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class AIError(Exception):
    """A generation failed. `message` is safe to show to an admin."""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class AINotConfigured(AIError):
    pass


def configured() -> bool:
    return bool(settings.OPENAI_API_KEY and settings.OPENAI_MODEL)


def _headers() -> dict:
    return {"Authorization": f"Bearer {settings.OPENAI_API_KEY}", "Content-Type": "application/json"}


def _error_text(resp: requests.Response) -> str:
    """OpenAI's error message, never the request."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "")[:200]
        return str(err or "")[:200]
    return ""


def chat(messages: list[dict], *, json_object: bool = False, max_tokens: int | None = None) -> str:
    """One chat completion; returns the assistant's text. `json_object`: OpenAI's JSON mode
    (the answer is one JSON object; the messages must ask for JSON)."""
    if not configured():
        raise AINotConfigured("AI generation isn't set up yet (OPENAI_API_KEY / OPENAI_MODEL are missing).")
    body = {"model": settings.OPENAI_MODEL, "messages": messages,
            "max_completion_tokens": max_tokens or settings.OPENAI_MAX_TOKENS}
    if settings.OPENAI_TEMPERATURE is not None:
        body["temperature"] = settings.OPENAI_TEMPERATURE
    if json_object:
        body["response_format"] = {"type": "json_object"}
    url = f"{settings.OPENAI_BASE_URL.rstrip('/')}/chat/completions"
    deadline = time.monotonic() + settings.OPENAI_TIMEOUT
    last = ""
    for attempt in range(4):
        delay = 2 ** attempt * 2  # 2, 4, 8 s unless the server says otherwise
        try:
            resp = requests.post(url, headers=_headers(), json=body,
                                 timeout=max(10, deadline - time.monotonic()))
        except requests.Timeout:
            raise AIError("The AI model took too long to answer. Please try again.", retryable=True) from None
        except requests.RequestException as exc:
            last = type(exc).__name__
            logger.warning("OpenAI request failed: %s", last)
        else:
            if resp.status_code == 200:
                return _content(resp)
            last = f"HTTP {resp.status_code} {_error_text(resp)}".strip()
            logger.warning("OpenAI %s (model %s)", last, settings.OPENAI_MODEL)
            if resp.status_code in (401, 403):
                raise AIError("The OpenAI API key was refused. Check OPENAI_API_KEY.")
            if resp.status_code in (400, 404, 422):
                raise AIError(f"The AI model rejected the request ({last}). Check OPENAI_MODEL.")
            if resp.status_code != 429 and resp.status_code < 500:
                raise AIError(f"The AI model returned an error ({last}).")
            wait = resp.headers.get("Retry-After", "")
            if wait.replace(".", "", 1).isdigit():
                delay = float(wait)
        if attempt == 3 or time.monotonic() + delay > deadline:
            break
        time.sleep(delay)
    raise AIError(f"The AI model is busy or unavailable ({last or 'no answer'}). Please try again later.",
                  retryable=True)


def _content(resp: requests.Response) -> str:
    try:
        choice = resp.json()["choices"][0]
        message = choice["message"]
        text = message.get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise AIError("The AI model sent an answer AIDL couldn't read.", retryable=True) from None
    if message.get("refusal") and not text:
        raise AIError("The AI model declined to write cards from this file. Please check the file and try again.")
    if choice.get("finish_reason") == "length":
        logger.info("OpenAI answer cut off at max_completion_tokens=%s", settings.OPENAI_MAX_TOKENS)
    return text.strip()
