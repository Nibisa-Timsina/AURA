"""Minimal Gemini gateway. This is the only module that reads the API key."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

from . import settings


@dataclass
class GatewayResult:
    message: dict[str, Any]
    usage: dict[str, int]
    model: str


class GatewayError(RuntimeError):
    pass


def _safe_error_detail(response: httpx.Response, api_key: str) -> str:
    try:
        body = response.json()
    except ValueError:
        body = response.text

    detail = ""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            parts = [error.get("status"), error.get("message")]
            detail = ": ".join(str(part) for part in parts if part)
        elif error:
            detail = str(error)
        else:
            detail = str(body)
    elif isinstance(body, list):
        for item in body:
            if isinstance(item, dict):
                error = item.get("error")
                if isinstance(error, dict):
                    parts = [error.get("status"), error.get("message")]
                    detail = ": ".join(str(part) for part in parts if part)
                    if detail:
                        break
                elif error:
                    detail = str(error)
                    break
        if not detail:
            detail = str(body)
    else:
        detail = str(body)

    if api_key:
        detail = detail.replace(api_key, "[REDACTED]")
    detail = " ".join(str(detail).split())
    if len(detail) > 500:
        detail = detail[:497] + "..."
    return detail


class GeminiGateway:
    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(timeout=settings.REQUEST_TIMEOUT_SECONDS)
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], max_tokens: int) -> GatewayResult:
        # Credential access is intentionally confined to this gateway method.
        api_key = os.environ.get(settings.API_KEY_ENV)
        if not api_key:
            raise GatewayError(f"Missing required environment variable: {settings.API_KEY_ENV}")
        url = f"{settings.API_BASE_URL}/chat/completions"
        payload = {
            "model": settings.MODEL_NAME,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": max_tokens,
            "stream": False,
        }
        try:
            response = self._client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
            )
            response.raise_for_status()
            body = response.json()
        except httpx.TimeoutException as exc:
            raise GatewayError("Gemini request timed out.") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            detail = _safe_error_detail(exc.response, api_key)
            message = f"Gemini returned HTTP {status}."
            if detail:
                message = f"{message} {detail}"
            raise GatewayError(message) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise GatewayError("Gemini request failed or returned invalid JSON.") from exc

        try:
            choice = body["choices"][0]
            message = choice["message"]
            raw_usage = body.get("usage") or {}
            usage = {
                "prompt_tokens": int(raw_usage.get("prompt_tokens", 0)),
                "completion_tokens": int(raw_usage.get("completion_tokens", 0)),
                "total_tokens": int(raw_usage.get("total_tokens", 0)),
            }
            if not usage["total_tokens"]:
                usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            return GatewayResult(message=message, usage=usage, model=body.get("model", settings.MODEL_NAME))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise GatewayError("Gemini response did not match the expected chat-completion format.") from exc
