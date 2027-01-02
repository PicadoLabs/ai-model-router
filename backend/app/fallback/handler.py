import re
import asyncio
import logging
from typing import List, Optional, Tuple, Any, Dict
from app.models.schemas import ProviderResponse, ModelMetadata
from app.providers.registry import provider_registry
from app.fallback.circuit_breaker import circuit_breaker
from app.config.settings import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

RETRYABLE_ERRORS = [
    "timeout",
    "connection error",
    "rate limit",
    "429",
    "503",
    "service unavailable",
    "econnreset",
    "connecterror",
]


def is_retryable(error_str: Optional[str]) -> bool:
    if not error_str:
        return False
    low = error_str.lower()
    return any(keyword in low for keyword in RETRYABLE_ERRORS)


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CLIENT_STATUS_RE = re.compile(r"\b(400|401|403|404|405|409|413|422)\b")
_CLIENT_ERROR_KEYWORDS = (
    "bad request",
    "invalid request",
    "invalid_request",
    "context length",
    "context window",
    "unprocessable entity",
)


def is_client_error(error_str: Optional[str]) -> bool:
    """Return True for client-side 4xx errors that should not trip a provider circuit breaker."""
    if not error_str:
        return False
    low = _URL_RE.sub("", error_str).lower()
    if _CLIENT_STATUS_RE.search(low):
        return True
    return any(keyword in low for keyword in _CLIENT_ERROR_KEYWORDS)


async def _invoke_provider(
    provider: Any,
    *,
    provider_id: str,
    model_id: str,
    prompt: str,
    system_prompt: Optional[str],
    temperature: float,
    stage: str,
    max_tokens: Optional[int] = None,
    messages: Optional[List[Dict[str, str]]] = None,
) -> ProviderResponse:
    try:
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "model_id": model_id,
            "system_prompt": system_prompt,
            "temperature": temperature,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if messages is not None:
            kwargs["messages"] = messages
        return await provider.generate(**kwargs)
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        logger.warning(
            "Provider generate failed (%s, provider=%s, model=%s): %s",
            stage,
            provider_id,
            model_id,
            err_msg,
        )
        return ProviderResponse(
            content="",
            model=model_id,
            provider=provider_id,
            finish_reason="error",
            error=err_msg,
            provider_latency_ms=0.0,
            input_tokens=0,
            output_tokens=0,
            is_mock=False,
        )


async def execute_with_fallback(
    prompt: str,
    selected_model_id: str,
    selected_provider_id: str,
    all_models: List[ModelMetadata],
    system_prompt: Optional[str] = None,
    temperature: float = 0.7,
    max_retries: int = 1,
    max_tokens: Optional[int] = None,
    messages: Optional[List[Dict[str, str]]] = None,
) -> Tuple[ProviderResponse, bool, Optional[str], Optional[str]]:
    """
    Executes model generation with configurable retries and fallback hierarchy.
    Returns: (ProviderResponse, fallback_used, original_model, fallback_reason)
    """
    current_model_id = selected_model_id
    current_provider_id = selected_provider_id
    fallback_used = False
    original_model = selected_model_id
    fallback_reason = None

    # Step 1: Attempt primary model with retries
    provider = provider_registry.get_provider(current_provider_id)
    if not provider:
        provider = provider_registry.get_provider("mock")
        current_provider_id = "mock"
        current_model_id = "mock-balanced"
        fallback_used = True
        fallback_reason = f"Provider '{selected_provider_id}' is not loaded. Fell back to Mock."

    if not circuit_breaker.is_available(current_provider_id):
        fallback_reason = f"Provider '{current_provider_id}' circuit breaker is OPEN."
        fallback_used = True
    elif provider is not None:
        for attempt in range(max_retries + 1):
            resp = await _invoke_provider(
                provider=provider,
                provider_id=current_provider_id,
                model_id=current_model_id,
                prompt=prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                stage="primary",
                max_tokens=max_tokens,
                messages=messages,
            )

            if not resp.error and resp.finish_reason != "error":
                circuit_breaker.record_success(current_provider_id)
                return resp, fallback_used, original_model if fallback_used else None, fallback_reason

            if not is_retryable(resp.error) or attempt == max_retries:
                fallback_reason = resp.error or "Unknown primary model execution error."
                if not is_client_error(resp.error):
                    circuit_breaker.record_failure(current_provider_id)
                else:
                    circuit_breaker.release_half_open(current_provider_id)
                break

            await asyncio.sleep(0.5 * (attempt + 1))

    # Step 2: Determine Fallback Candidate
    fallback_used = True
    # Priority: Mock model or alternative healthy active provider (excluding the failed provider)
    candidate_fallbacks = [
        m for m in all_models
        if m.id != selected_model_id
        and m.is_active
        and m.provider != current_provider_id
        and (m.provider == "mock" or circuit_breaker.is_available(m.provider))
    ]
    if not candidate_fallbacks:
        candidate_fallbacks = [m for m in all_models if m.id != selected_model_id and m.is_active]

    fallback_target = candidate_fallbacks[0] if candidate_fallbacks else None

    if fallback_target:
        fb_provider_id = fallback_target.provider
        fb_model_id = fallback_target.id
        fb_provider = provider_registry.get_provider(fb_provider_id)
        if not fb_provider:
            fb_provider = provider_registry.get_provider("mock")
            fb_provider_id = "mock"
            fb_model_id = "mock-balanced"

        if fb_provider is not None:
            fb_resp = await _invoke_provider(
                fb_provider,
                provider_id=fb_provider_id,
                model_id=fb_model_id,
                prompt=prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                stage="fallback",
                max_tokens=max_tokens,
                messages=messages,
            )
            if not fb_resp.error and fb_resp.finish_reason != "error":
                circuit_breaker.record_success(fb_provider_id)
                return (
                    fb_resp,
                    True,
                    original_model,
                    f"Primary model failed: {fallback_reason} -> Fallback to {fallback_target.id}",
                )
            if not is_client_error(fb_resp.error):
                circuit_breaker.record_failure(fb_provider_id)
            else:
                circuit_breaker.release_half_open(fb_provider_id)

    # Step 3: Emergency Hard Mock fallback
    emergency_mock = provider_registry.get_provider("mock")
    if emergency_mock is not None:
        emergency_resp = await _invoke_provider(
            emergency_mock,
            provider_id="mock",
            model_id="mock-balanced",
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=temperature,
            stage="emergency_mock",
            max_tokens=max_tokens,
            messages=messages,
        )
        return emergency_resp, True, original_model, f"Emergency fallback triggered due to: {fallback_reason}"

    return (
        ProviderResponse(
            content="",
            model="mock-balanced",
            provider="mock",
            finish_reason="error",
            error=fallback_reason or "All providers unavailable.",
            provider_latency_ms=0.0,
            input_tokens=0,
            output_tokens=0,
            is_mock=True,
        ),
        True,
        original_model,
        f"Emergency fallback triggered due to: {fallback_reason}",
    )