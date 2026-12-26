import json

import httpx
import pytest

from aura import settings
from aura.gateway import GatewayError, GeminiGateway


def test_gateway_sends_expected_payload_and_returns_usage(monkeypatch):
    monkeypatch.setenv(settings.API_KEY_ENV, "test-key")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers["Authorization"]
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "gemini-3.8-flash",
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        })

    client = httpx.Client(transport=httpx.MockTransport(handler))
    gateway = GeminiGateway(client)
    result = gateway.complete([{"role": "user", "content": "hi"}], [], 100)
    assert seen["url"].endswith("/chat/completions")
    assert seen["authorization"] == "Bearer test-key"
    assert seen["payload"]["model"] == settings.MODEL_NAME
    assert "thinking" not in seen["payload"]
    assert result.usage["total_tokens"] == 15
    client.close()


def test_gateway_requires_environment_key(monkeypatch):
    monkeypatch.delenv(settings.API_KEY_ENV, raising=False)
    gateway = GeminiGateway(httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))))
    with pytest.raises(GatewayError, match="Missing required"):
        gateway.complete([], [], 100)
    gateway._client.close()


def test_gateway_http_error_includes_safe_detail(monkeypatch):
    fake_key = "test-key-123"
    monkeypatch.setenv(settings.API_KEY_ENV, fake_key)

    def handler(request):
        return httpx.Response(400, json={
            "error": {
                "status": "INVALID_ARGUMENT",
                "message": f"Bad request for {fake_key}",
            }
        })

    gateway = GeminiGateway(httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "hi"}], [], 100)
    message = str(excinfo.value)
    assert "HTTP 400" in message
    assert "INVALID_ARGUMENT" in message
    assert "Bad request" in message
    assert fake_key not in message
    assert "[REDACTED]" in message
    assert len(message) <= 560
    gateway._client.close()
