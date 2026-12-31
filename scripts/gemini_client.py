"""Minimal stdlib client for the Gemini generateContent REST API.

The API key is sent only in the `x-goog-api-key` request header and is never
logged, written to disk, or included in exception messages.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
LESSON_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING"},
        "topic": {"type": "STRING"},
        "category": {"type": "STRING"},
        "difficulty": {"type": "STRING"},
        "summary": {"type": "STRING"},
        "content": {"type": "STRING"},
    },
    "required": ["title", "topic", "category", "difficulty", "summary", "content"],
    "propertyOrdering": ["title", "topic", "category", "difficulty", "summary", "content"],
}


class GeminiError(Exception):
    """Raised when Gemini cannot produce a usable response (never contains secrets)."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False):
        super().__init__(_redact(message))
        self.status = status
        self.retryable = retryable


def _redact(text: str) -> str:
    return _KEY_PATTERN.sub("[REDACTED]", text)


def _safe_detail(body: bytes, limit: int = 300) -> str:
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
        detail = (payload.get("error") or {}).get("message") or payload.get("message") or ""
    except (ValueError, AttributeError):
        detail = body.decode("utf-8", errors="replace")
    return _redact(str(detail).replace("\n", " ").strip())[:limit]


def _retry_after_seconds(headers: Any) -> float | None:
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


def extract_text(payload: dict[str, Any]) -> str:
    """Extract the model's text from a generateContent response."""
    feedback = payload.get("promptFeedback") or {}
    if feedback.get("blockReason"):
        raise GeminiError(f"Prompt blocked by Gemini ({feedback['blockReason']}).")

    candidates = payload.get("candidates") or []
    if not candidates:
        raise GeminiError("Gemini returned no candidates.")

    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if finish_reason in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"):
        raise GeminiError(f"Gemini blocked the response ({finish_reason}).")
    if finish_reason == "MAX_TOKENS":
        raise GeminiError(
            "Gemini output was truncated at max_output_tokens.",
            retryable=True,
        )

    parts = (candidate.get("content") or {}).get("parts") or []
    # Gemini 3.x thinking models may include "thought": true parts; skip them.
    text = "".join(
        part.get("text", "")
        for part in parts
        if isinstance(part, dict) and not part.get("thought")
    ).strip()
    if not text:
        raise GeminiError("Gemini returned an empty response.")
    return text


def generate_content(
    prompt: str,
    *,
    api_key: str,
    model: str,
    max_output_tokens: int = 8192,
    temperature: float = 0.7,
    max_attempts: int = 3,
    base_delay: float = 5.0,
    timeout: float = 60.0,
    base_url: str | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    """Generate text with bounded retries for API, malformed JSON, and truncation errors."""
    if not api_key:
        raise GeminiError("GEMINI_API_KEY is not set.")

    root = (base_url or os.environ.get("GEMINI_API_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    url = f"{root}/models/{urllib.parse.quote(model, safe='')}:generateContent"
    body = json.dumps(
        {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens,
                "responseMimeType": "application/json",
                **({"responseSchema": response_schema} if response_schema else {}),
            },
        }
    ).encode("utf-8")

    last_error: GeminiError | None = None
    # Keep the retry budget bounded even if configuration is changed.
    attempts = min(3, max(1, max_attempts))
    for attempt in range(1, attempts + 1):
        retry_after: float | None = None
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            text = extract_text(payload)
            if response_schema:
                try:
                    json.loads(text)
                except json.JSONDecodeError as exc:
                    last_error = GeminiError(
                        f"Gemini returned malformed JSON: {exc}",
                        retryable=True,
                    )
                else:
                    return text
            else:
                return text
        except urllib.error.HTTPError as exc:
            detail = _safe_detail(exc.read())
            status = exc.code
            retry_after = _retry_after_seconds(exc.headers)
            exc.close()
            retryable = status == 429 or status >= 500
            if status in (401, 403):
                message = (
                    f"Gemini authentication failed (HTTP {status}). "
                    "Verify the GEMINI_API_KEY secret and that the Gemini API is enabled."
                )
            elif status == 404:
                message = (
                    f"Gemini model '{model}' was not found (HTTP 404). "
                    "Change GEMINI_MODEL or the workflow 'model' input to a model available on your key."
                )
            elif status == 429:
                message = f"Gemini rate limit (HTTP 429): {detail or 'quota exceeded'}"
            elif retryable:
                message = f"Gemini temporary server error (HTTP {status}): {detail}"
            else:
                message = f"Gemini request failed (HTTP {status}): {detail}"
            last_error = GeminiError(message, status=status, retryable=retryable)
        except GeminiError as exc:
            last_error = exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = GeminiError(f"Gemini connection/parse error: {exc}", retryable=True)

        assert last_error is not None
        if not last_error.retryable or attempt == attempts:
            raise last_error

        delay = retry_after if retry_after is not None else base_delay * (2 ** (attempt - 1))
        delay = min(max(delay, 0.0), 60.0)
        print(f"{last_error} | retrying in {delay:.0f}s (attempt {attempt + 1}/{attempts})")
        if delay > 0:
            time.sleep(delay)

    raise last_error or GeminiError("Gemini request failed.")
