from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from app.fallback import handler
from app.models.schemas import ProviderResponse


class _FakeCircuitBreaker:
    def __init__(self, unavailable=None):
        self.unavailable = set(unavailable or [])
        self.successes = []
        self.failures = []
        self.released = []

    def is_available(self, provider_id: str) -> bool:
        return provider_id not in self.unavailable

    def record_success(self, provider_id: str) -> None:
        self.successes.append(provider_id)

    def release_half_open(self, provider_id: str) -> None:
        self.released.append(provider_id)

    def record_failure(self, provider_id: str) -> None:
        self.failures.append(provider_id)


class _FakeRegistry:
    def __init__(self, providers):
        self._providers = providers

    def get_provider(self, provider_id: str):
        return self._providers.get(provider_id)


def _ok_response(model: str, provider: str, content: str = "ok") -> ProviderResponse:
    return ProviderResponse(
        content=content,
        model=model,
        provider=provider,
        finish_reason="stop",
        error=None,
        provider_latency_ms=12.5,
        input_tokens=10,
        output_tokens=5,
        is_mock=False,
    )


def _error_response(model: str, provider: str, error: str = "boom") -> ProviderResponse:
    return ProviderResponse(
        content="",
        model=model,
        provider=provider,
        finish_reason="error",
        error=error,
        provider_latency_ms=0.0,
        input_tokens=0,
        output_tokens=0,
        is_mock=False,
    )


def _models():
    return [
        SimpleNamespace(id="gpt-primary", provider="openai", is_active=True),
        SimpleNamespace(id="claude-fallback", provider="anthropic", is_active=True),
        SimpleNamespace(id="mock-balanced", provider="mock", is_active=True),
    ]


def test_is_retryable_edge_cases():
    assert handler.is_retryable(None) is False
    assert handler.is_retryable("") is False
    assert handler.is_retryable("invalid api key") is False
    assert handler.is_retryable("ConnectError: network unreachable") is True
    assert handler.is_retryable("ReadTimeoutException") is True
    assert handler.is_retryable("HTTP 503 Service Unavailable") is True


@pytest.mark.asyncio
async def test_invoke_provider_wraps_exception_with_model_field():
    provider = SimpleNamespace(
        generate=AsyncMock(side_effect=ConnectionError("socket reset"))
    )

    resp = await handler._invoke_provider(
        provider=provider,
        provider_id="openai",
        model_id="gpt-primary",
        prompt="hi",
        system_prompt=None,
        temperature=0.7,
        stage="primary",
    )

    assert resp.model == "gpt-primary"
    assert resp.provider == "openai"
    assert resp.finish_reason == "error"
    assert resp.error is not None
    assert "ConnectionError" in resp.error
    assert resp.is_mock is False


@pytest.mark.asyncio
async def test_invoke_provider_handles_empty_exception_message():
    provider = SimpleNamespace(generate=AsyncMock(side_effect=RuntimeError()))

    resp = await handler._invoke_provider(
        provider=provider,
        provider_id="openai",
        model_id="gpt-primary",
        prompt="hi",
        system_prompt=None,
        temperature=0.7,
        stage="primary",
    )

    assert resp.finish_reason == "error"
    assert resp.error == "RuntimeError"


@pytest.mark.asyncio
async def test_primary_connect_error_retries_and_falls_back(monkeypatch):
    primary = SimpleNamespace(
        generate=AsyncMock(side_effect=ConnectionError("ConnectError: EOF"))
    )
    fallback = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("claude-fallback", "anthropic", "from-fb"))
    )
    mock_provider = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("mock-balanced", "mock", "from-mock"))
    )

    cb = _FakeCircuitBreaker()
    monkeypatch.setattr(
        handler,
        "provider_registry",
        _FakeRegistry({"openai": primary, "anthropic": fallback, "mock": mock_provider}),
    )
    monkeypatch.setattr(handler, "circuit_breaker", cb)
    monkeypatch.setattr(handler.asyncio, "sleep", AsyncMock())

    resp, fallback_used, original_model, reason = await handler.execute_with_fallback(
        prompt="hello",
        selected_model_id="gpt-primary",
        selected_provider_id="openai",
        all_models=_models(),
        max_retries=1,
    )

    assert primary.generate.await_count == 2
    assert fallback.generate.await_count == 1
    assert cb.failures == ["openai"]
    assert cb.successes == ["anthropic"]
    assert resp.content == "from-fb"
    assert fallback_used is True
    assert original_model == "gpt-primary"
    assert reason is not None and "claude-fallback" in reason


@pytest.mark.asyncio
async def test_primary_and_fallback_exceptions_reach_emergency_mock(monkeypatch):
    primary = SimpleNamespace(generate=AsyncMock(side_effect=RuntimeError("down")))
    fallback = SimpleNamespace(generate=AsyncMock(side_effect=TimeoutError("timed out")))
    mock_provider = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("mock-balanced", "mock", "emergency-ok"))
    )

    cb = _FakeCircuitBreaker()
    monkeypatch.setattr(
        handler,
        "provider_registry",
        _FakeRegistry({"openai": primary, "anthropic": fallback, "mock": mock_provider}),
    )
    monkeypatch.setattr(handler, "circuit_breaker", cb)
    monkeypatch.setattr(handler.asyncio, "sleep", AsyncMock())

    resp, fallback_used, original_model, reason = await handler.execute_with_fallback(
        prompt="hello",
        selected_model_id="gpt-primary",
        selected_provider_id="openai",
        all_models=_models(),
        max_retries=0,
    )

    assert resp.content == "emergency-ok"
    assert fallback_used is True
    assert original_model == "gpt-primary"
    assert "openai" in cb.failures
    assert "anthropic" in cb.failures
    assert mock_provider.generate.await_count == 1
    assert reason is not None and reason.startswith("Emergency fallback triggered")


@pytest.mark.asyncio
async def test_open_circuit_breaker_skips_primary(monkeypatch):
    primary = SimpleNamespace(generate=AsyncMock(side_effect=AssertionError("should not run")))
    fallback = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("claude-fallback", "anthropic", "fb-ok"))
    )
    mock_provider = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("mock-balanced", "mock", "mock-ok"))
    )

    cb = _FakeCircuitBreaker(unavailable={"openai"})
    monkeypatch.setattr(
        handler,
        "provider_registry",
        _FakeRegistry({"openai": primary, "anthropic": fallback, "mock": mock_provider}),
    )
    monkeypatch.setattr(handler, "circuit_breaker", cb)

    resp, fallback_used, original_model, _ = await handler.execute_with_fallback(
        prompt="hello",
        selected_model_id="gpt-primary",
        selected_provider_id="openai",
        all_models=_models(),
    )

    assert primary.generate.await_count == 0
    assert fallback.generate.await_count == 1
    assert resp.content == "fb-ok"
    assert fallback_used is True
    assert original_model == "gpt-primary"


@pytest.mark.asyncio
async def test_fallback_error_response_records_failure_and_uses_mock(monkeypatch):
    primary = SimpleNamespace(
        generate=AsyncMock(return_value=_error_response("gpt-primary", "openai", "500"))
    )
    fallback = SimpleNamespace(
        generate=AsyncMock(return_value=_error_response("claude-fallback", "anthropic", "503"))
    )
    mock_provider = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("mock-balanced", "mock", "recovered"))
    )

    cb = _FakeCircuitBreaker()
    monkeypatch.setattr(
        handler,
        "provider_registry",
        _FakeRegistry({"openai": primary, "anthropic": fallback, "mock": mock_provider}),
    )
    monkeypatch.setattr(handler, "circuit_breaker", cb)
    monkeypatch.setattr(handler.asyncio, "sleep", AsyncMock())

    resp, fallback_used, _, _ = await handler.execute_with_fallback(
        prompt="hello",
        selected_model_id="gpt-primary",
        selected_provider_id="openai",
        all_models=_models(),
        max_retries=0,
    )

    assert cb.failures == ["openai", "anthropic"]
    assert resp.content == "recovered"
    assert fallback_used is True


@pytest.mark.asyncio
async def test_missing_mock_provider_returns_structured_error(monkeypatch):
    primary = SimpleNamespace(generate=AsyncMock(side_effect=RuntimeError("boom")))
    cb = _FakeCircuitBreaker()
    monkeypatch.setattr(handler, "provider_registry", _FakeRegistry({"openai": primary}))
    monkeypatch.setattr(handler, "circuit_breaker", cb)
    monkeypatch.setattr(handler.asyncio, "sleep", AsyncMock())

    resp, fallback_used, original_model, _ = await handler.execute_with_fallback(
        prompt="hello",
        selected_model_id="gpt-primary",
        selected_provider_id="openai",
        all_models=[SimpleNamespace(id="gpt-primary", provider="openai", is_active=True)],
        max_retries=0,
    )

    assert resp.finish_reason == "error"
    assert resp.model == "mock-balanced"
    assert resp.is_mock is True
    assert fallback_used is True
    assert original_model == "gpt-primary"


@pytest.mark.parametrize(
    ("error_str", "expected"),
    [
        ("HTTP 400 Bad Request", True),
        ("422 Unprocessable Entity", True),
        ("context length exceeded", True),
        ("429 Too Many Requests", False),
        ("503 Service Unavailable", False),
        ("timeout", False),
        ("Connection error to http://localhost:11434", False),
        ("Connection error to http://localhost:400", False),
        ("Connection error to http://localhost:11434/invalid_request", False),
        (None, False),
        ("", False),
    ],
)
def test_is_client_error(error_str, expected):
    assert handler.is_client_error(error_str) is expected


@pytest.mark.asyncio
async def test_client_4xx_errors_do_not_record_circuit_breaker_failure(monkeypatch):
    primary = SimpleNamespace(
        generate=AsyncMock(return_value=_error_response("gpt-primary", "openai", "400 Bad Request"))
    )
    fallback = SimpleNamespace(
        generate=AsyncMock(return_value=_error_response("claude-fallback", "anthropic", "422 Unprocessable Entity"))
    )
    mock_provider = SimpleNamespace(
        generate=AsyncMock(return_value=_ok_response("mock-balanced", "mock", "recovered"))
    )

    cb = _FakeCircuitBreaker()
    monkeypatch.setattr(
        handler,
        "provider_registry",
        _FakeRegistry({"openai": primary, "anthropic": fallback, "mock": mock_provider}),
    )
    monkeypatch.setattr(handler, "circuit_breaker", cb)
    monkeypatch.setattr(handler.asyncio, "sleep", AsyncMock())

    resp, fallback_used, _, _ = await handler.execute_with_fallback(
        prompt="hello",
        selected_model_id="gpt-primary",
        selected_provider_id="openai",
        all_models=_models(),
        max_retries=0,
    )

    assert cb.failures == []
    assert cb.released == ["openai", "anthropic"]
    assert resp.content == "recovered"
    assert fallback_used is True
