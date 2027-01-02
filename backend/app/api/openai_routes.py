import asyncio
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analyzer.analyzer import analyze_request
from app.analyzer.heuristics import estimate_tokens
from app.api.routes import _publish_in_memory_traffic_event, db_model_to_meta
from app.auth.rate_limiter import rate_limiter
from app.auth.security import AuthContext, get_auth_context
from app.budgets.manager import check_budget_threshold
from app.config.settings import get_settings
from app.fallback.circuit_breaker import circuit_breaker
from app.fallback.handler import execute_with_fallback, is_client_error
from app.models.schemas import ModelMetadata
from app.observability.events import log_router_event
from app.providers.registry import provider_registry
from app.router.engine import route_request
from app.storage.database import AsyncSessionLocal, get_db
from app.storage.models import (
    ModelRecord,
    RequestRecord,
    ResponseRecord,
    RoutingDecisionRecord,
    RoutingPolicyRecord,
    RoutingRuleRecord,
)

logger = logging.getLogger("model_router.openai_routes")
settings = get_settings()

router = APIRouter(prefix="/v1", tags=["OpenAI Compatible"])

# Strong references to background stream-finalization tasks so they survive client disconnects
_background_tasks: Set[asyncio.Task] = set()

POLICY_ALIASES: Dict[str, Optional[str]] = {
    "auto": None,
    "balanced": "balanced",
    "cost-first": "lowest_cost",
    "lowest_cost": "lowest_cost",
    "cost_optimized": "lowest_cost",
    "latency-first": "lowest_latency",
    "lowest_latency": "lowest_latency",
    "speed_optimized": "lowest_latency",
    "quality-first": "highest_quality",
    "highest_quality": "highest_quality",
    "quality_first": "highest_quality",
}

_FINISH_REASON_MAP: Dict[str, str] = {
    "stop": "stop",
    "end_turn": "stop",
    "stop_sequence": "stop",
    "eos": "stop",
    "load": "stop",
    "length": "length",
    "max_tokens": "length",
    "max_token": "length",
    "model_context_window_exceeded": "length",
    "content_filter": "content_filter",
    "safety": "content_filter",
    "recitation": "content_filter",
    "blocklist": "content_filter",
    "prohibited_content": "content_filter",
    "spii": "content_filter",
    "tool_calls": "tool_calls",
    "tool_use": "tool_calls",
    "function_call": "tool_calls",
    "error": "error",
}


def normalize_openai_finish_reason(reason: Optional[str]) -> str:
    """Translate provider-specific finish reasons into standard OpenAI finish_reason values."""
    if not reason:
        return "stop"
    return _FINISH_REASON_MAP.get(reason.strip().lower(), "stop")


class OpenAIChatMessage(BaseModel):
    role: str
    content: Union[str, List[Dict[str, Any]], None] = ""

    model_config = ConfigDict(extra="allow")


class OpenAIChatCompletionRequest(BaseModel):
    model: Optional[str] = "auto"
    messages: List[OpenAIChatMessage] = Field(..., min_length=1)
    temperature: Optional[float] = Field(0.7, ge=0.0, le=2.0)
    max_tokens: Optional[int] = Field(None, gt=0)
    max_completion_tokens: Optional[int] = Field(None, gt=0)
    stream: bool = False
    stream_options: Optional[Dict[str, Any]] = None
    user: Optional[str] = None
    # Options below are declared so they are validated explicitly. Model Router only
    # accepts their no-op values; anything that would change the output is rejected.
    n: Optional[int] = None
    stop: Optional[Union[str, List[str]]] = None
    top_p: Optional[float] = None
    frequency_penalty: Optional[float] = None
    presence_penalty: Optional[float] = None
    logit_bias: Optional[Dict[str, Any]] = None
    logprobs: Optional[bool] = None
    top_logprobs: Optional[int] = None
    seed: Optional[int] = None
    modalities: Optional[List[str]] = None
    audio: Optional[Dict[str, Any]] = None
    prediction: Optional[Dict[str, Any]] = None
    web_search_options: Optional[Dict[str, Any]] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Any] = None
    functions: Optional[List[Dict[str, Any]]] = None
    function_call: Optional[Any] = None
    response_format: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(extra="allow")


SUPPORTED_MESSAGE_ROLES = {"system", "developer", "user", "assistant"}


def openai_error(
    status_code: int,
    message: str,
    *,
    error_type: str = "invalid_request_error",
    param: Optional[str] = None,
    code: Optional[str] = None,
) -> HTTPException:
    """Build an HTTPException whose body follows the OpenAI `{"error": {...}}` schema."""
    return HTTPException(
        status_code=status_code,
        detail={
            "error": {
                "message": message,
                "type": error_type,
                "param": param,
                "code": code,
            }
        },
    )


def _unsupported(params: List[str]) -> HTTPException:
    return openai_error(
        400,
        (
            f"Unsupported OpenAI parameter(s): {', '.join(params)}. "
            "Model Router does not support these values yet."
        ),
        param=params[0],
        code="unsupported_parameter",
    )


def _validate_supported_options(req: OpenAIChatCompletionRequest) -> None:
    """
    Reject OpenAI options that would change the output but cannot be honored, instead of
    silently ignoring them. `null` and no-op values (e.g. `n=1`, `top_p=1`) stay accepted.
    """
    unsupported: List[str] = []

    def check(name: str, value: Any, *no_op_values: Any) -> None:
        if value is not None and value not in no_op_values:
            unsupported.append(name)

    check("n", req.n, 1)
    check("stop", req.stop, "", [])
    check("top_p", req.top_p, 1, 1.0)
    check("frequency_penalty", req.frequency_penalty, 0, 0.0)
    check("presence_penalty", req.presence_penalty, 0, 0.0)
    check("logit_bias", req.logit_bias, {})
    check("logprobs", req.logprobs, False)
    check("top_logprobs", req.top_logprobs, 0)
    check("seed", req.seed)
    check("modalities", req.modalities, ["text"])
    check("audio", req.audio)
    check("prediction", req.prediction)
    check("web_search_options", req.web_search_options)
    check("tools", req.tools)
    check("tool_choice", req.tool_choice)
    check("functions", req.functions)
    check("function_call", req.function_call)
    if req.response_format is not None and req.response_format.get("type") != "text":
        unsupported.append("response_format")

    if unsupported:
        raise _unsupported(unsupported)

    if req.stream_options is not None and not req.stream:
        raise openai_error(
            400,
            "The 'stream_options' parameter is only allowed when 'stream' is enabled.",
            param="stream_options",
            code="invalid_value",
        )


def _validate_messages(messages: List[OpenAIChatMessage]) -> None:
    """
    Reject message roles and content parts that cannot be forwarded to providers (images,
    audio, files, tool calls) so a request never succeeds with silently dropped input.
    """
    for i, msg in enumerate(messages):
        role = msg.role.strip().lower()
        if role not in SUPPORTED_MESSAGE_ROLES:
            raise openai_error(
                400,
                f"Unsupported message role '{msg.role}'. Supported roles: system, developer, user, assistant.",
                param=f"messages[{i}].role",
                code="unsupported_parameter",
            )
        extras = msg.model_extra or {}
        for field in ("tool_calls", "function_call", "audio"):
            if extras.get(field):
                raise _unsupported([f"messages[{i}].{field}"])
        if isinstance(msg.content, list):
            for j, part in enumerate(msg.content):
                part_type = part.get("type") if isinstance(part, dict) else None
                if part_type != "text" or not isinstance(part.get("text"), str):
                    raise openai_error(
                        400,
                        (
                            f"Unsupported content part type '{part_type}'. "
                            "Only 'text' content parts are supported."
                        ),
                        param=f"messages[{i}].content[{j}]",
                        code="unsupported_parameter",
                    )


def _extract_text_content(content: Union[str, List[Dict[str, Any]], None]) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # Content parts are validated by _validate_messages to be text-only.
    return "\n".join(part["text"] for part in content)


def _estimate_stream_usage(
    prompt: str,
    content: str,
    system_prompt: Optional[str] = None,
) -> Tuple[int, int]:
    """Estimate (prompt_tokens, completion_tokens) for streamed responses (~4 chars/token)."""
    combined_input = f"{system_prompt}\n{prompt}" if system_prompt else prompt
    prompt_tokens = max(1, len(combined_input) // 4)
    completion_tokens = max(1, len(content) // 4) if content else 0
    return prompt_tokens, completion_tokens


def _build_provider_messages(messages: List[OpenAIChatMessage]) -> List[Dict[str, str]]:
    """Preserve exact role-tagged turns for provider execution."""
    out: List[Dict[str, str]] = []
    for msg in messages:
        role = msg.role.strip().lower()
        text = _extract_text_content(msg.content).strip()
        if text:
            out.append({"role": role, "content": text})
    return out


def _extract_prompts(messages: List[OpenAIChatMessage]) -> Tuple[str, Optional[str]]:
    system_parts: List[str] = []
    conversation_parts: List[Tuple[str, str]] = []

    for msg in messages:
        role = msg.role.strip().lower()
        text = _extract_text_content(msg.content).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            system_parts.append(text)
        else:
            conversation_parts.append((role, text))

    system_prompt = "\n\n".join(system_parts) if system_parts else None

    if len(conversation_parts) == 1 and conversation_parts[0][0] == "user":
        prompt = conversation_parts[0][1]
    else:
        prompt = "\n".join(f"{role}: {text}" for role, text in conversation_parts)

    if not prompt.strip():
        raise openai_error(
            400,
            "At least one non-system message with text content is required.",
            param="messages",
            code="invalid_value",
        )

    return prompt, system_prompt


def _resolve_model_and_policy(
    requested_model: Optional[str],
    active_models: List[ModelMetadata],
) -> Tuple[Optional[str], str]:
    default_policy = settings.DEFAULT_ROUTING_POLICY
    if not requested_model or not requested_model.strip():
        return None, default_policy

    cleaned = requested_model.strip()
    lowered = cleaned.lower()
    if lowered in POLICY_ALIASES:
        return None, POLICY_ALIASES[lowered] or default_policy

    exact_match = next((m.id for m in active_models if m.id == cleaned), None)
    if exact_match:
        return exact_match, default_policy

    # Unknown external model IDs (e.g. "gpt-4o") fall back to automatic routing
    # so existing OpenAI SDK codebases work as a 1-line drop-in replacement.
    return None, default_policy


async def _finalize_stream_telemetry(
    *,
    req_id: str,
    auth: AuthContext,
    prompt: str,
    system_prompt: Optional[str] = None,
    analysis: Any,
    decision: Any,
    policy_name: str,
    models: List[ModelMetadata],
    target_meta: Optional[ModelMetadata],
    model_id: str,
    provider_id: str,
    full_content: str,
    finish_reason: str,
    status: str,
    is_fallback: bool,
    routing_latency_ms: float,
    provider_latency_ms: float,
    total_latency_ms: float,
    first_token_ms: Optional[float],
) -> None:
    """
    Persists streamed request telemetry and budget charge atomically in a detached task
    so client disconnects at or before `[DONE]` never drop usage accounting.
    """
    try:
        async with AsyncSessionLocal() as stream_db:
            if status == "FAILED" and not full_content:
                in_tok = 0
                out_tok = 0
                actual_cost = 0.0
                base_cost = 0.0
                saved_cost = 0.0
            else:
                in_tok, out_tok = _estimate_stream_usage(
                    prompt, full_content, system_prompt=system_prompt
                )
                actual_meta = next((m for m in models if m.id == model_id), target_meta)
                cost_in = actual_meta.cost_per_input_token if actual_meta else 0.0
                cost_out = actual_meta.cost_per_output_token if actual_meta else 0.0
                actual_cost = round((in_tok * cost_in) + (out_tok * cost_out), 6)

                res_base = await stream_db.execute(
                    select(ModelRecord).filter_by(id=settings.BASELINE_MODEL_ID)
                )
                base_m = res_base.scalar_one_or_none()
                base_cost = (
                    round(
                        (in_tok * base_m.cost_per_input_token)
                        + (out_tok * base_m.cost_per_output_token),
                        6,
                    )
                    if base_m
                    else 0.0
                )
                saved_cost = max(0.0, round(base_cost - actual_cost, 6))

            # Defer commit so budget update and all three records commit atomically together
            if actual_cost > 0.0:
                await check_budget_threshold(stream_db, actual_cost, commit=False)

            req_record = RequestRecord(
                request_id=req_id,
                workspace_id=auth.workspace_id,
                api_key_id=auth.api_key_id,
                prompt=prompt,
                task_type=analysis.task_type.value,
                complexity=analysis.complexity,
                context_size=analysis.context_size,
                reasoning_required=analysis.reasoning_required,
                coding_required=analysis.coding_required,
                routing_policy=policy_name,
                selected_model=model_id,
                provider=provider_id,
                status=status,
                fallback_used=is_fallback,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=in_tok + out_tok,
                estimated_cost=actual_cost,
                baseline_cost=base_cost,
                cost_saved=saved_cost,
                routing_latency_ms=round(routing_latency_ms, 2),
                provider_latency_ms=round(provider_latency_ms, 2),
                total_latency_ms=round(total_latency_ms, 2),
                time_to_first_token_ms=round(first_token_ms, 2) if first_token_ms else 0.0,
            )
            stream_db.add(req_record)

            decision_record = RoutingDecisionRecord(
                decision_id=decision.decision_id,
                request_id=req_id,
                selected_model=decision.selected_model,
                confidence=decision.confidence,
                reasons=decision.reasons,
                candidate_scores=[s.model_dump() for s in decision.candidate_scores],
                rejected_candidates=decision.rejected_candidates,
                policy_used=policy_name,
            )
            stream_db.add(decision_record)

            resp_record = ResponseRecord(
                response_id=f"resp_{uuid.uuid4().hex[:12]}",
                request_id=req_id,
                model_id=model_id,
                provider=provider_id,
                content=full_content,
                finish_reason=finish_reason,
                is_mock=(provider_id == "mock"),
            )
            stream_db.add(resp_record)
            await stream_db.commit()

            _publish_in_memory_traffic_event(req_record)

            log_router_event(
                event_name="openai_chat_completion_stream",
                request_id=req_id,
                model=model_id,
                provider=provider_id,
                duration_ms=round(total_latency_ms, 2),
                metadata={
                    "tokens": in_tok + out_tok,
                    "cost": actual_cost,
                    "fallback": is_fallback,
                    "workspace_id": auth.workspace_id,
                    "status": status,
                },
            )
    except Exception as exc:
        logger.warning("Failed to persist streamed telemetry for %s: %s", req_id, exc)


def _schedule_stream_finalization(coro: Any) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def drain_background_tasks(timeout: float = 5.0) -> None:
    """Await pending stream-finalization tasks during lifespan shutdown with a bounded timeout."""
    pending = list(_background_tasks)
    if not pending:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(
            "Timed out after %.1fs waiting for %d stream finalization task(s) on shutdown",
            timeout,
            len(pending),
        )


@router.get("/models")
async def list_openai_models(
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """OpenAI-compatible model listing endpoint (`GET /v1/models`)."""
    res = await db.execute(
        select(ModelRecord).filter_by(is_active=True).order_by(ModelRecord.id)
    )
    db_models = res.scalars().all()
    now_ts = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": m.id,
                "object": "model",
                "created": int(m.created_at.timestamp()) if m.created_at else now_ts,
                "owned_by": m.provider,
            }
            for m in db_models
        ],
    }


@router.post("/chat/completions")
async def create_openai_chat_completion(
    req: OpenAIChatCompletionRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """
    OpenAI-compatible drop-in chat completions endpoint (`POST /v1/chat/completions`).
    Supports both non-streaming JSON responses and OpenAI SSE streaming (`stream=True`).
    """
    await rate_limiter.enforce_rate_limit(
        identifier=auth.api_key_id or auth.workspace_id,
        limit_rpm=auth.rate_limit_rpm,
    )

    _validate_supported_options(req)
    _validate_messages(req.messages)
    prompt, system_prompt = _extract_prompts(req.messages)
    provider_messages = _build_provider_messages(req.messages)
    include_usage = bool(req.stream and req.stream_options and req.stream_options.get("include_usage"))
    temperature = req.temperature if req.temperature is not None else 0.7
    effective_max_tokens = (
        req.max_completion_tokens
        if req.max_completion_tokens is not None
        else req.max_tokens
    )

    t_start = time.perf_counter()
    req_id = f"req_{uuid.uuid4().hex[:12]}"
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created_ts = int(time.time())

    # 1. Analyze Request (include system/developer text in context_size so long-context
    # filtering accounts for all input tokens forwarded to the provider)
    analysis = await analyze_request(prompt)
    full_input_text = f"{system_prompt}\n{prompt}" if system_prompt else prompt
    analysis.context_size = max(analysis.context_size, estimate_tokens(full_input_text))

    # 2. Fetch Active Models & Resolve Model / Policy
    res_m = await db.execute(select(ModelRecord).filter_by(is_active=True))
    db_models = res_m.scalars().all()
    models = [db_model_to_meta(m) for m in db_models]

    force_model, policy_name = _resolve_model_and_policy(req.model, models)
    res_p = await db.execute(select(RoutingPolicyRecord).filter_by(id=policy_name))
    policy = res_p.scalar_one_or_none()
    weights = {
        "quality_weight": policy.quality_weight if policy else 0.35,
        "cost_weight": policy.cost_weight if policy else 0.25,
        "speed_weight": policy.speed_weight if policy else 0.20,
        "capability_weight": policy.capability_weight if policy else 0.15,
        "reliability_weight": policy.reliability_weight if policy else 0.05,
    }

    # 3. Fetch Rules & Budget Check
    res_r = await db.execute(select(RoutingRuleRecord).filter_by(is_enabled=True))
    rules = res_r.scalars().all()
    budget_pct, _ = await check_budget_threshold(db, 0.0)

    # 4. Route Request
    decision = route_request(
        analysis=analysis,
        available_models=models,
        policy_weights=weights,
        policy_name=policy_name,
        rules=rules,
        budget_percent=budget_pct,
        request_id=req_id,
    )

    routing_latency_ms = (time.perf_counter() - t_start) * 1000.0

    selected_model_id = force_model or decision.selected_model
    target_meta = next((m for m in models if m.id == selected_model_id), None)
    selected_provider_id = target_meta.provider if target_meta else decision.provider

    if req.stream:
        async def openai_stream_generator():
            p_id = selected_provider_id
            m_id = selected_model_id
            is_fallback = False

            if not circuit_breaker.is_available(p_id):
                p_id = "mock"
                m_id = "mock-balanced"
                is_fallback = True

            provider = provider_registry.get_provider(p_id)
            if not provider:
                provider = provider_registry.get_provider("mock")
                p_id = "mock"
                m_id = "mock-balanced"
                is_fallback = True

            full_content = ""
            first_token_ms: Optional[float] = None
            finish_reason = "stop"
            status = "FALLBACK" if is_fallback else "SUCCESS"
            t_stream_start = time.perf_counter()
            breaker_completed = False
            stream_completed = False
            role_emitted = False

            try:
                async for event in provider.stream_events(
                    prompt=prompt,
                    model_id=m_id,
                    system_prompt=system_prompt,
                    temperature=temperature,
                    max_tokens=effective_max_tokens,
                    messages=provider_messages,
                ):
                    if event.error:
                        finish_reason = "error"
                        status = "FAILED"
                        if not is_client_error(event.error):
                            circuit_breaker.record_failure(p_id)
                        else:
                            circuit_breaker.release_half_open(p_id)
                        breaker_completed = True
                        error_payload = {
                            "error": {
                                "message": event.error,
                                "type": "server_error",
                                "code": "provider_error",
                            }
                        }
                        yield f"data: {json.dumps(error_payload)}\n\n"
                        yield "data: [DONE]\n\n"
                        return

                    if event.delta:
                        if not role_emitted:
                            role_chunk = {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": m_id,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"role": "assistant", "content": ""},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                            yield f"data: {json.dumps(role_chunk)}\n\n"
                            role_emitted = True
                        if first_token_ms is None:
                            first_token_ms = (time.perf_counter() - t_stream_start) * 1000.0
                        full_content += event.delta
                        delta_chunk = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": m_id,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": event.delta},
                                    "finish_reason": None,
                                }
                            ],
                        }
                        yield f"data: {json.dumps(delta_chunk)}\n\n"

                    if event.finish_reason is not None:
                        finish_reason = normalize_openai_finish_reason(event.finish_reason)

                if not role_emitted:
                    role_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": m_id,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": ""},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(role_chunk)}\n\n"

                circuit_breaker.record_success(p_id)
                breaker_completed = True
                stream_completed = True

                final_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": m_id,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": finish_reason,
                        }
                    ],
                }
                yield f"data: {json.dumps(final_chunk)}\n\n"
                if include_usage:
                    prompt_tokens, completion_tokens = _estimate_stream_usage(
                        prompt, full_content, system_prompt=system_prompt
                    )
                    usage_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": m_id,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": prompt_tokens + completion_tokens,
                        },
                    }
                    yield f"data: {json.dumps(usage_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as exc:
                err_str = str(exc) or type(exc).__name__
                logger.warning("Streaming error in /v1/chat/completions (%s): %s", m_id, err_str)
                finish_reason = "error"
                status = "FAILED"
                if not is_client_error(err_str):
                    circuit_breaker.record_failure(p_id)
                else:
                    circuit_breaker.release_half_open(p_id)
                breaker_completed = True
                error_payload = {
                    "error": {
                        "message": err_str,
                        "type": "server_error",
                        "code": "stream_error",
                    }
                }
                yield f"data: {json.dumps(error_payload)}\n\n"
                yield "data: [DONE]\n\n"
            finally:
                if not breaker_completed:
                    circuit_breaker.release_half_open(p_id)
                if not stream_completed and status != "FAILED":
                    status = "CANCELLED"
                    finish_reason = "cancelled"
                t_total_ms = (time.perf_counter() - t_start) * 1000.0
                provider_latency_ms = (time.perf_counter() - t_stream_start) * 1000.0
                _schedule_stream_finalization(
                    _finalize_stream_telemetry(
                        req_id=req_id,
                        auth=auth,
                        prompt=prompt,
                        system_prompt=system_prompt,
                        analysis=analysis,
                        decision=decision,
                        policy_name=policy_name,
                        models=models,
                        target_meta=target_meta,
                        model_id=m_id,
                        provider_id=p_id,
                        full_content=full_content,
                        finish_reason=finish_reason,
                        status=status,
                        is_fallback=is_fallback,
                        routing_latency_ms=routing_latency_ms,
                        provider_latency_ms=provider_latency_ms,
                        total_latency_ms=t_total_ms,
                        first_token_ms=first_token_ms,
                    )
                )

        return StreamingResponse(
            openai_stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Model-Router-Request-Id": req_id,
            },
        )

    # 5. Non-Streaming Execution with Fallback & Retries
    provider_resp, fallback_used, orig_model, fallback_reason = await execute_with_fallback(
        prompt=prompt,
        selected_model_id=selected_model_id,
        selected_provider_id=selected_provider_id,
        all_models=models,
        system_prompt=system_prompt,
        temperature=temperature,
        max_tokens=effective_max_tokens,
        messages=provider_messages,
    )

    total_latency_ms = (time.perf_counter() - t_start) * 1000.0
    actual_model_id = provider_resp.model or selected_model_id
    actual_provider_id = provider_resp.provider or selected_provider_id
    normalized_finish_reason = normalize_openai_finish_reason(provider_resp.finish_reason)

    # 6. Calculate Costs & Update Budget
    actual_model_meta = next((m for m in models if m.id == actual_model_id), target_meta)
    cost_in_rate = actual_model_meta.cost_per_input_token if actual_model_meta else 0.0
    cost_out_rate = actual_model_meta.cost_per_output_token if actual_model_meta else 0.0
    actual_cost = round(
        (provider_resp.input_tokens * cost_in_rate)
        + (provider_resp.output_tokens * cost_out_rate),
        6,
    )

    res_base = await db.execute(
        select(ModelRecord).filter_by(id=settings.BASELINE_MODEL_ID)
    )
    base_m = res_base.scalar_one_or_none()
    base_cost = 0.0
    if base_m:
        base_cost = round(
            (provider_resp.input_tokens * base_m.cost_per_input_token)
            + (provider_resp.output_tokens * base_m.cost_per_output_token),
            6,
        )
    saved_cost = max(0.0, round(base_cost - actual_cost, 6))

    await check_budget_threshold(db, actual_cost, commit=False)

    # 7. Persist Request, Decision, and Response atomically with budget update
    req_record = RequestRecord(
        request_id=req_id,
        workspace_id=auth.workspace_id,
        api_key_id=auth.api_key_id,
        prompt=prompt,
        task_type=analysis.task_type.value,
        complexity=analysis.complexity,
        context_size=analysis.context_size,
        reasoning_required=analysis.reasoning_required,
        coding_required=analysis.coding_required,
        routing_policy=policy_name,
        selected_model=actual_model_id,
        provider=actual_provider_id,
        status="FALLBACK" if fallback_used else ("FAILED" if provider_resp.error else "SUCCESS"),
        fallback_used=fallback_used,
        original_model=orig_model,
        fallback_reason=fallback_reason,
        input_tokens=provider_resp.input_tokens,
        output_tokens=provider_resp.output_tokens,
        total_tokens=provider_resp.total_tokens,
        estimated_cost=actual_cost,
        baseline_cost=base_cost,
        cost_saved=saved_cost,
        routing_latency_ms=round(routing_latency_ms, 2),
        provider_latency_ms=round(provider_resp.provider_latency_ms, 2),
        total_latency_ms=round(total_latency_ms, 2),
        time_to_first_token_ms=provider_resp.time_to_first_token_ms,
    )
    db.add(req_record)

    decision_record = RoutingDecisionRecord(
        decision_id=decision.decision_id,
        request_id=req_id,
        selected_model=decision.selected_model,
        confidence=decision.confidence,
        reasons=decision.reasons,
        candidate_scores=[s.model_dump() for s in decision.candidate_scores],
        rejected_candidates=decision.rejected_candidates,
        policy_used=policy_name,
    )
    db.add(decision_record)

    resp_record = ResponseRecord(
        response_id=f"resp_{uuid.uuid4().hex[:12]}",
        request_id=req_id,
        model_id=actual_model_id,
        provider=actual_provider_id,
        content=provider_resp.content,
        finish_reason=normalized_finish_reason,
        is_mock=provider_resp.is_mock,
    )
    db.add(resp_record)
    await db.commit()

    _publish_in_memory_traffic_event(req_record)

    log_router_event(
        event_name="openai_chat_completion",
        request_id=req_id,
        model=actual_model_id,
        provider=actual_provider_id,
        duration_ms=round(total_latency_ms, 2),
        metadata={
            "tokens": provider_resp.total_tokens,
            "cost": actual_cost,
            "fallback": fallback_used,
            "workspace_id": auth.workspace_id,
        },
    )

    payload = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created_ts,
        "model": actual_model_id,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": provider_resp.content,
                },
                "finish_reason": normalized_finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": provider_resp.input_tokens,
            "completion_tokens": provider_resp.output_tokens,
            "total_tokens": provider_resp.total_tokens,
        },
    }
    return JSONResponse(
        content=payload,
        headers={
            "X-Model-Router-Request-Id": req_id,
            "X-Model-Router-Model": actual_model_id,
        },
    )
