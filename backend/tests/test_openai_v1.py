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
                "top_p": 0.9,  # Extra OpenAI field should be accepted cleanly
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
    openai = pytest.importorskip("openai")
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


@pytest.mark.asyncio
async def test_v1_streaming_completes_half_open_circuit_breaker_probe():
    # Put mock provider into OPEN state with expired cooldown so next call is a half-open probe
    circuit_breaker.failures["mock"] = circuit_breaker.failure_threshold
    circuit_breaker.last_failure_time["mock"] = 0.0

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "mock-fast",
                "messages": [{"role": "user", "content": "Half-open recovery probe"}],
                "stream": True,
            },
        ) as sres:
            assert sres.status_code == 200
            async for _ in sres.aiter_lines():
                pass

    if _background_tasks:
        await asyncio.gather(*list(_background_tasks))

    # Breaker must have recorded success and released the half-open reservation
    assert circuit_breaker.is_available("mock") is True
    assert "mock" not in circuit_breaker.half_open_pending

