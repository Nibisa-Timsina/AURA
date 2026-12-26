"""Minimal DeepSeek gateway. This is the only module that reads the API key."""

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


class DeepSeekGateway:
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
            "thinking": {"type": "disabled"},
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
            raise GatewayError("DeepSeek request timed out.") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise GatewayError(f"DeepSeek returned HTTP {status}.") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise GatewayError("DeepSeek request failed or returned invalid JSON.") from exc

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
            raise GatewayError("DeepSeek response did not match the expected chat-completion format.") from exc
