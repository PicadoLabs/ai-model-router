import asyncio
import json
import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from main import app
from app.api.openai_routes import _background_tasks, normalize_openai_finish_reason
from app.fallback.circuit_breaker import circuit_breaker
from app.providers.base import StreamEvent
from app.providers.registry import provider_registry
from app.storage.database import init_db, AsyncSessionLocal
from app.storage.models import RequestRecord, RoutingDecisionRecord, ResponseRecord
from app.config.settings import get_settings

settings = get_settings()


@pytest.fixture(autouse=True)
async def setup_database():
    await init_db()


@pytest.mark.asyncio
async def test_v1_models_list_schema():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/v1/models")
        assert res.status_code == 200
        body = res.json()
        assert body["object"] == "list"
        assert isinstance(body["data"], list)
        assert len(body["data"]) > 0
        sample = body["data"][0]
        assert sample["object"] == "model"
        assert isinstance(sample["id"], str) and sample["id"]
        assert isinstance(sample["created"], int)
        assert isinstance(sample["owned_by"], str) and sample["owned_by"]


@pytest.mark.asyncio
async def test_v1_chat_completions_non_streaming_and_persistence():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {"role": "user", "content": "Explain binary search briefly."},
                ],
                "temperature": 0.3,
                "top_p": 1.0,  # No-op OpenAI option should be accepted cleanly
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["id"].startswith("chatcmpl-")
        assert body["object"] == "chat.completion"
        assert isinstance(body["created"], int)
        assert isinstance(body["model"], str) and body["model"]
        assert len(body["choices"]) == 1
        choice = body["choices"][0]
        assert choice["index"] == 0
        assert choice["message"]["role"] == "assistant"
        assert isinstance(choice["message"]["content"], str)
        assert len(choice["message"]["content"]) > 0
        assert choice["finish_reason"] == "stop"

        usage = body["usage"]
        assert usage["prompt_tokens"] >= 0
        assert usage["completion_tokens"] >= 0
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]

        req_id = res.headers.get("X-Model-Router-Request-Id")
        assert req_id is not None

    async with AsyncSessionLocal() as session:
        req_rec = (
            await session.execute(select(RequestRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        dec_rec = (
            await session.execute(select(RoutingDecisionRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        resp_rec = (
            await session.execute(select(ResponseRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        assert req_rec is not None
        assert dec_rec is not None
        assert resp_rec is not None


@pytest.mark.asyncio
async def test_v1_chat_completions_model_aliases_and_override():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Explicit active model override
        res_explicit = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Hello!"}],
            },
        )
        assert res_explicit.status_code == 200
        assert res_explicit.json()["model"] == "mock-fast"

        # Policy alias ("cost-first", "latency-first", "quality-first")
        for alias in ("cost-first", "latency-first", "quality-first"):
            res_alias = await client.post(
                "/v1/chat/completions",
                json={
                    "model": alias,
                    "messages": [{"role": "user", "content": "Summarize quicksort."}],
                },
            )
            assert res_alias.status_code == 200
            assert res_alias.json()["object"] == "chat.completion"

        # Unknown external model ID falls back to automatic routing cleanly
        res_dropin = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o",
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "What is 2 + 2?"}],
                    }
                ],
            },
        )
        assert res_dropin.status_code == 200
        assert res_dropin.json()["choices"][0]["message"]["content"]


@pytest.mark.asyncio
async def test_v1_chat_completions_streaming_sse_format():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "mock-balanced",
                "messages": [{"role": "user", "content": "Write a haiku about routing."}],
                "stream": True,
            },
        ) as res:
            assert res.status_code == 200
            assert "text/event-stream" in res.headers["content-type"]
            req_id = res.headers.get("X-Model-Router-Request-Id")
            assert req_id is not None

            chunks = []
            saw_done = False
            async for line in res.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[len("data: "):].strip()
                if data_str == "[DONE]":
                    saw_done = True
                    break
                chunks.append(json.loads(data_str))

            assert saw_done is True
            assert len(chunks) >= 2
            assert chunks[0]["object"] == "chat.completion.chunk"
            assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
            assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

            assembled = "".join(
                c["choices"][0]["delta"].get("content", "") for c in chunks
            )
            assert len(assembled) > 0

    if _background_tasks:
        await asyncio.gather(*list(_background_tasks))

    async with AsyncSessionLocal() as session:
        req_rec = (
            await session.execute(select(RequestRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        assert req_rec is not None


@pytest.mark.asyncio
async def test_v1_routes_respect_auth_required():
    orig_auth = settings.AUTH_REQUIRED
    transport = ASGITransport(app=app)
    try:
        settings.AUTH_REQUIRED = True
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res_models = await client.get("/v1/models")
            assert res_models.status_code == 401

            res_chat = await client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": [{"role": "user", "content": "Hi"}]},
            )
            assert res_chat.status_code == 401
    finally:
        settings.AUTH_REQUIRED = orig_auth


@pytest.mark.asyncio
async def test_official_openai_sdk_compatibility():
    import openai
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http_client:
        # Provision a real API key so the OpenAI SDK's Authorization: Bearer header authenticates
        key_res = await http_client.post(
            "/api/keys",
            json={"name": "OpenAI SDK Integration Test Key", "workspace_id": "default"},
        )
        assert key_res.status_code == 200
        raw_key = key_res.json()["key"]

        client = openai.AsyncOpenAI(
            base_url="http://test/v1",
            api_key=raw_key,
            http_client=http_client,
        )

        # 1. List models
        models_page = await client.models.list()
        assert len(models_page.data) > 0

        # 2. Non-streaming chat completion
        completion = await client.chat.completions.create(
            model="mock-fast",
            messages=[{"role": "user", "content": "Hello from official OpenAI SDK"}],
        )
        assert completion.id.startswith("chatcmpl-")
        assert completion.model == "mock-fast"
        assert completion.choices[0].message.role == "assistant"
        assert completion.choices[0].message.content

        # 3. Streaming chat completion
        stream = await client.chat.completions.create(
            model="mock-balanced",
            messages=[{"role": "user", "content": "Stream from official OpenAI SDK"}],
            stream=True,
        )
        streamed_parts = []
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                streamed_parts.append(chunk.choices[0].delta.content)
        assert "".join(streamed_parts)


def test_normalize_openai_finish_reason():
    assert normalize_openai_finish_reason("end_turn") == "stop"
    assert normalize_openai_finish_reason("STOP") == "stop"
    assert normalize_openai_finish_reason("max_tokens") == "length"
    assert normalize_openai_finish_reason("MAX_TOKENS") == "length"
    assert normalize_openai_finish_reason("SAFETY") == "content_filter"
    assert normalize_openai_finish_reason("tool_use") == "tool_calls"
    assert normalize_openai_finish_reason(None) == "stop"


@pytest.mark.asyncio
async def test_v1_forwards_max_completion_tokens_non_streaming_and_streaming(monkeypatch):
    mock_provider = provider_registry.get_provider("mock")
    captured_generate = []
    captured_stream = []

    orig_generate = mock_provider.generate
    orig_stream_events = mock_provider.stream_events

    async def spy_generate(*args, **kwargs):
        captured_generate.append(kwargs.get("max_tokens"))
        return await orig_generate(*args, **kwargs)

    async def spy_stream_events(*args, **kwargs):
        captured_stream.append(kwargs.get("max_tokens"))
        yield StreamEvent(delta="truncated output")
        yield StreamEvent(finish_reason="MAX_TOKENS")

    monkeypatch.setattr(mock_provider, "generate", spy_generate)
    monkeypatch.setattr(mock_provider, "stream_events", spy_stream_events)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Limit my tokens"}],
                "max_completion_tokens": 42,
            },
        )
        assert res.status_code == 200
        assert captured_generate == [42]

        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Limit my stream"}],
                "max_completion_tokens": 17,
                "stream": True,
            },
        ) as sres:
            assert sres.status_code == 200
            chunks = []
            async for line in sres.aiter_lines():
                if line.startswith("data: ") and not line.endswith("[DONE]"):
                    chunks.append(json.loads(line[6:]))
            assert captured_stream == [17]
            assert chunks[-1]["choices"][0]["finish_reason"] == "length"

    if _background_tasks:
        await asyncio.gather(*list(_background_tasks))
    monkeypatch.setattr(mock_provider, "stream_events", orig_stream_events)


@pytest.mark.asyncio
async def test_v1_streaming_provider_error_not_emitted_as_assistant_content(monkeypatch):
    mock_provider = provider_registry.get_provider("mock")

    async def failing_stream_events(*args, **kwargs):
        yield StreamEvent(error="Upstream provider unavailable")

    monkeypatch.setattr(mock_provider, "stream_events", failing_stream_events)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Trigger error"}],
                "stream": True,
            },
        ) as sres:
            assert sres.status_code == 200
            req_id = sres.headers["X-Model-Router-Request-Id"]
            payloads = []
            async for line in sres.aiter_lines():
                if line.startswith("data: ") and not line.endswith("[DONE]"):
                    payloads.append(json.loads(line[6:]))

            assert any("error" in p for p in payloads)
            assert not any("choices" in p for p in payloads)

    if _background_tasks:
        await asyncio.gather(*list(_background_tasks))

    async with AsyncSessionLocal() as session:
        req_rec = (
            await session.execute(select(RequestRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        assert req_rec is not None
        assert req_rec.status == "FAILED"
        assert req_rec.estimated_cost == 0.0
        assert req_rec.total_tokens == 0


@pytest.mark.asyncio
async def test_v1_rejects_unsupported_generation_options():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_tools = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Call a tool"}],
                "tools": [{"type": "function", "function": {"name": "get_weather"}}],
                "tool_choice": "required",
            },
        )
        assert res_tools.status_code == 400

        res_fmt = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Return JSON"}],
                "response_format": {"type": "json_object"},
            },
        )
        assert res_fmt.status_code == 400

        # Output-changing options that cannot be honored must be rejected with 400
        for extra_payload in (
            {"n": 2},
            {"stop": ["END"]},
            {"top_p": 0.5},
            {"logprobs": True},
            {"frequency_penalty": 0.5},
            {"presence_penalty": 0.5},
            {"logit_bias": {"123": 1}},
            {"seed": 42},
            {"modalities": ["text", "audio"]},
            {"stream": False, "stream_options": {"include_usage": True}},
        ):
            res = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "mock-fast",
                    "messages": [{"role": "user", "content": "Test option"}],
                    **extra_payload,
                },
            )
            assert res.status_code == 400, f"Expected 400 for {extra_payload}, got {res.status_code}"

        # No-op values must still be accepted
        res_noop = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "No-op options"}],
                "n": 1,
                "top_p": 1.0,
                "logprobs": False,
                "frequency_penalty": 0,
                "presence_penalty": 0,
                "response_format": {"type": "text"},
            },
        )
        assert res_noop.status_code == 200


@pytest.mark.asyncio
async def test_v1_rejects_unsupported_message_parts_and_roles():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Image content part must be rejected rather than silently dropped
        res_img = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What is in this image?"},
                            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                        ],
                    }
                ],
            },
        )
        assert res_img.status_code == 400
        img_body = res_img.json()
        assert "detail" not in img_body
        assert "error" in img_body
        assert img_body["error"]["type"] == "invalid_request_error"
        assert img_body["error"]["code"] == "unsupported_parameter"
        assert img_body["error"]["param"] == "messages[0].content[1]"

        # Unsupported role ('tool') must be rejected
        res_role = await client.post(
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [
                    {"role": "tool", "content": "result"},
                ],
            },
        )
        assert res_role.status_code == 400
        role_body = res_role.json()
        assert "detail" not in role_body
        assert role_body["error"]["code"] == "unsupported_parameter"


@pytest.mark.asyncio
async def test_v1_stream_options_include_usage_emits_usage_chunk():
    transport = ASGITransport(app=app)
    long_system = "System instructions. " * 200  # ~4200 chars -> >1000 tokens
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [
                    {"role": "system", "content": long_system},
                    {"role": "user", "content": "Hi"},
                ],
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        ) as sres:
            assert sres.status_code == 200
            req_id = sres.headers["X-Model-Router-Request-Id"]
            chunks = []
            async for line in sres.aiter_lines():
                if line.startswith("data: ") and not line.endswith("[DONE]"):
                    chunks.append(json.loads(line[6:]))
            assert chunks[-1]["choices"] == []
            usage = chunks[-1]["usage"]
            assert usage["prompt_tokens"] >= 1000
            assert usage["completion_tokens"] >= 1
            assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]

    if _background_tasks:
        await asyncio.gather(*list(_background_tasks))

    async with AsyncSessionLocal() as session:
        req_rec = (
            await session.execute(select(RequestRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        assert req_rec is not None
        assert req_rec.input_tokens == usage["prompt_tokens"]


@pytest.mark.asyncio
async def test_stream_events_stops_reading_after_terminal_finish_reason():
    from unittest.mock import patch
    import httpx
    from app.providers.deepseek_provider import DeepSeekProvider

    class _ResetAfterTerminalStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            yield b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
            raise httpx.ReadError("connection reset after terminal frame")

    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, stream=_ResetAfterTerminalStream())
    )
    with patch("httpx.AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
        p = DeepSeekProvider(api_key="test-key")
        events = [e async for e in p.stream_events(prompt="hi", model_id="m")]

    assert [e.delta for e in events if e.delta] == ["hello"]
    assert events[-1].finish_reason == "length"
    assert events[-1].error is None


@pytest.mark.asyncio
async def test_stream_events_premature_eof_emits_error():
    from unittest.mock import patch
    import httpx
    from app.providers.deepseek_provider import DeepSeekProvider
    from app.providers.groq_provider import GroqProvider
    from app.providers.together_provider import TogetherProvider
    from app.providers.external_providers import OpenAIProvider
    from app.providers.ollama_provider import OllamaProvider

    # Premature EOF without finish_reason or [DONE] must emit an error event
    truncated_sse = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
    for cls in (OpenAIProvider, GroqProvider, DeepSeekProvider, TogetherProvider):
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=truncated_sse))
        with patch("httpx.AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
            p = cls(api_key="test-key")
            events = [e async for e in p.stream_events(prompt="hi", model_id="m")]
        assert events[0].delta == "partial"
        assert events[-1].error is not None
        assert events[-1].finish_reason is None

    # Ollama premature EOF (no done:true) must emit error event
    truncated_ollama = '{"response":"partial","done":false}\n'
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=truncated_ollama))
    with patch("httpx.AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
        ollama = OllamaProvider()
        events = [e async for e in ollama.stream_events(prompt="hi", model_id="llama3")]
    assert events[0].delta == "partial"
    assert events[-1].error is not None

    # Ollama non-streaming generate must preserve done_reason="length"
    length_ollama = '{"response":"cut off","done":true,"done_reason":"length"}'
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=length_ollama))
    with patch("httpx.AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
        ollama = OllamaProvider()
        resp = await ollama.generate(prompt="hi", model_id="llama3", max_tokens=5)
    assert resp.finish_reason == "length"


@pytest.mark.asyncio
async def test_deepseek_and_together_stream_events_report_errors_explicitly():
    from app.providers.deepseek_provider import DeepSeekProvider
    from app.providers.together_provider import TogetherProvider

    for provider_cls in (DeepSeekProvider, TogetherProvider):
        p = provider_cls(api_key="")
        p.api_key = None
        events = [e async for e in p.stream_events(prompt="hi", model_id="test-model")]
        assert len(events) == 1
        assert events[0].error is not None
        assert events[0].delta == ""


@pytest.mark.asyncio
async def test_anthropic_and_gemini_stream_events_avoid_trailing_space(monkeypatch):
    from app.models.schemas import ProviderResponse
    from app.providers.external_providers import AnthropicProvider, GeminiProvider

    for provider_cls in (AnthropicProvider, GeminiProvider):
        p = provider_cls(api_key="test-key")

        async def fake_generate(*args, **kwargs):
            return ProviderResponse(
                content="hello world",
                finish_reason="end_turn",
                is_mock=False,
                model="test",
                provider=p.provider_id,
            )

        monkeypatch.setattr(p, "generate", fake_generate)
        events = [e async for e in p.stream_events(prompt="hi", model_id="test")]
        assembled = "".join(e.delta for e in events if e.delta)
        assert assembled == "hello world"
        assert events[-1].finish_reason == "end_turn"


@pytest.mark.asyncio
async def test_v1_streaming_completes_half_open_circuit_breaker_probe():
    from app.providers.base import ModelProvider
    from app.storage.models import ModelRecord

    probe_provider_id = "test-recovery"
    probe_model_id = "test-recovery-model"
    saw_pending_during_stream = False

    class FakeRecoveryProvider(ModelProvider):
        def __init__(self):
            super().__init__(provider_id=probe_provider_id, name="Fake Recovery")

        async def generate(self, prompt, model_id, system_prompt=None, temperature=0.7, max_tokens=None):
            raise NotImplementedError

        async def stream(self, prompt, model_id, system_prompt=None, temperature=0.7, max_tokens=None):
            yield "recovered"

        async def stream_events(
            self, prompt, model_id, system_prompt=None, temperature=0.7, max_tokens=None, messages=None
        ):
            nonlocal saw_pending_during_stream
            saw_pending_during_stream = circuit_breaker.half_open_pending.get(probe_provider_id) is True
            yield StreamEvent(delta="recovered")
            yield StreamEvent(finish_reason="stop")

        async def check_health(self):
            return {"status": "CONNECTED"}

    provider_registry.register_provider(probe_provider_id, FakeRecoveryProvider())
    created_model = False
    async with AsyncSessionLocal() as session:
        existing = (
            await session.execute(select(ModelRecord).filter_by(id=probe_model_id))
        ).scalar_one_or_none()
        if not existing:
            session.add(
                ModelRecord(
                    id=probe_model_id,
                    name="Test Recovery Model",
                    provider=probe_provider_id,
                    type="CLOUD",
                    tier="FAST",
                    is_active=True,
                )
            )
            await session.commit()
            created_model = True

    # Put non-mock provider into OPEN state with expired cooldown so next call is a half-open probe
    circuit_breaker.failures[probe_provider_id] = circuit_breaker.failure_threshold
    circuit_breaker.last_failure_time[probe_provider_id] = 0.0
    circuit_breaker.half_open_pending[probe_provider_id] = False

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": probe_model_id,
                    "messages": [{"role": "user", "content": "Half-open recovery probe"}],
                    "stream": True,
                },
            ) as sres:
                assert sres.status_code == 200
                async for _ in sres.aiter_lines():
                    pass

        if _background_tasks:
            await asyncio.gather(*list(_background_tasks))

        # Half-open reservation was active during stream, then cleared and failures reset on success
        assert saw_pending_during_stream is True
        assert circuit_breaker.failures.get(probe_provider_id, 0) == 0
        assert circuit_breaker.half_open_pending.get(probe_provider_id) is False
        assert circuit_breaker.is_available(probe_provider_id) is True
    finally:
        provider_registry._providers.pop(probe_provider_id, None)
        if created_model:
            from sqlalchemy import delete
            async with AsyncSessionLocal() as session:
                await session.execute(delete(ModelRecord).where(ModelRecord.id == probe_model_id))
                await session.commit()


@pytest.mark.asyncio
async def test_v1_preserves_multi_turn_message_roles_to_provider(monkeypatch):
    mock_provider = provider_registry.get_provider("mock")
    captured_non_stream = []
    captured_stream = []

    orig_generate = mock_provider.generate
    orig_stream_events = mock_provider.stream_events

    async def spy_generate(*args, **kwargs):
        captured_non_stream.append(kwargs.get("messages"))
        return await orig_generate(*args, **kwargs)

    async def spy_stream_events(*args, **kwargs):
        captured_stream.append(kwargs.get("messages"))
        yield StreamEvent(delta="ok")
        yield StreamEvent(finish_reason="stop")

    monkeypatch.setattr(mock_provider, "generate", spy_generate)
    monkeypatch.setattr(mock_provider, "stream_events", spy_stream_events)

    multi_turn = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "My name is Ada."},
        {"role": "assistant", "content": "Hello Ada!"},
        {"role": "user", "content": "What is my name?"},
    ]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/v1/chat/completions",
            json={"model": "mock-fast", "messages": multi_turn},
        )
        assert res.status_code == 200
        assert captured_non_stream == [multi_turn]

        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "mock-fast", "messages": multi_turn, "stream": True},
        ) as sres:
            assert sres.status_code == 200
            async for _ in sres.aiter_lines():
                pass
        assert captured_stream == [multi_turn]

    if _background_tasks:
        await asyncio.gather(*list(_background_tasks))
    monkeypatch.setattr(mock_provider, "stream_events", orig_stream_events)


@pytest.mark.asyncio
async def test_v1_context_window_analysis_includes_system_prompt():
    # 160,000 chars (~40,000 tokens) exceeds mock-fast's 32,768 context window
    huge_system = "Reference document text. " * 6400
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [
                    {"role": "system", "content": huge_system},
                    {"role": "user", "content": "Hi"},
                ],
            },
        )
        assert res.status_code == 200
        req_id = res.headers["X-Model-Router-Request-Id"]

    async with AsyncSessionLocal() as session:
        req_rec = (
            await session.execute(select(RequestRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        dec_rec = (
            await session.execute(select(RoutingDecisionRecord).filter_by(request_id=req_id))
        ).scalar_one_or_none()
        assert req_rec is not None
        assert req_rec.context_size >= 39000
        assert dec_rec is not None
        # mock-fast (32768 window) must have been rejected due to system_prompt context size
        assert "mock-fast" in (dec_rec.rejected_candidates or {})


@pytest.mark.asyncio
async def test_v1_framework_errors_return_openai_envelope():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Body validation error (empty messages list -> 422 RequestValidationError)
        res_val = await client.post(
            "/v1/chat/completions",
            json={"model": "mock-fast", "messages": []},
        )
        assert res_val.status_code == 422
        val_body = res_val.json()
        assert "detail" not in val_body
        assert val_body["error"]["type"] == "invalid_request_error"
        assert "messages" in val_body["error"]["message"]

        # 2. Unknown /v1 route (Starlette HTTPException 404)
        res_404 = await client.post("/v1/embeddings", json={"input": "hello"})
        assert res_404.status_code == 404
        body_404 = res_404.json()
        assert "detail" not in body_404
        assert "error" in body_404
        assert body_404["error"]["message"]



