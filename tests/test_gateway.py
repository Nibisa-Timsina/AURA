import json

import httpx
import pytest

from aura import settings
from aura.gateway import DeepSeekGateway, GatewayError


def test_gateway_sends_expected_payload_and_returns_usage(monkeypatch):
    monkeypatch.setenv(settings.API_KEY_ENV, "test-key")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers["Authorization"]
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "deepseek-flash",
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        })

    client = httpx.Client(transport=httpx.MockTransport(handler))
    gateway = DeepSeekGateway(client)
    result = gateway.complete([{"role": "user", "content": "hi"}], [], 100)
    assert seen["url"].endswith("/chat/completions")
    assert seen["authorization"] == "Bearer test-key"
    assert seen["payload"]["model"] == "deepseek-flash"
    assert result.usage["total_tokens"] == 15
    client.close()


def test_gateway_requires_environment_key(monkeypatch):
    monkeypatch.delenv(settings.API_KEY_ENV, raising=False)
    gateway = DeepSeekGateway(httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))))
    with pytest.raises(GatewayError, match="Missing required"):
        gateway.complete([], [], 100)
    gateway._client.close()
