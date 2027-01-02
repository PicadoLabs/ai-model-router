import uuid
import time
import asyncio
import csv
import io
import json
import logging
from collections import deque
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sse_starlette.sse import EventSourceResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, func

from app.storage.database import get_db, AsyncSessionLocal
from app.storage.redis_client import get_redis
from app.storage.models import (
    ModelRecord,
    RoutingPolicyRecord,
    RoutingRuleRecord,
    RequestRecord,
    RoutingDecisionRecord,
    ResponseRecord,
    FeedbackRecord,
    BudgetRecord,
    ExperimentRecord,
    WorkspaceRecord,
    ApiKeyRecord,
)
from app.auth.security import (
    get_auth_context,
    AuthContext,
    generate_api_key,
    hash_api_key,
    is_admin_context,
    require_admin_access,
    require_workspace_access,
)
from app.auth.rate_limiter import rate_limiter
from app.router.thompson_sampling import thompson_bandit
from app.models.schemas import (
    ModelMetadata,
    RequestAnalysis,
    RoutingDecision,
    ProviderResponse,
    ModelTier,
)
from app.analyzer.analyzer import analyze_request
from app.router.engine import route_request
from app.fallback.handler import execute_with_fallback
from app.budgets.manager import check_budget_threshold
from app.observability.events import log_router_event
from app.observability.metrics import metrics_collector
from app.observability.tracing import router_tracer
from app.analytics.service import get_system_analytics, calculate_cost_savings
from app.providers.registry import provider_registry
from app.fallback.circuit_breaker import circuit_breaker
from app.config.settings import get_settings
from app.storage.events_channel import get_broadcaster

logger = logging.getLogger("model_router.routes")

router = APIRouter()
settings = get_settings()


class RouteOnlyRequest(BaseModel):
    prompt: str = Field(..., min_length=1, description="Prompt text to analyze and route")
    policy: Optional[str] = None
    analyzer_mode: Optional[str] = None


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    system_prompt: Optional[str] = None
    policy: Optional[str] = None
    analyzer_mode: Optional[str] = None
    force_model: Optional[str] = None
    temperature: float = 0.7
    max_retries: int = 1
    stream: bool = False
    stream: bool = False


class FeedbackSubmitRequest(BaseModel):
    request_id: str
    rating: int = Field(..., description="1 for up, -1 for down")
    comment: Optional[str] = None


class ModelCreateRequest(BaseModel):
    id: str
    name: str
    provider: str
    type: str = "LOCAL"
    tier: str = "BALANCED"
    context_window: int = 32768
    supports_coding: bool = True
    supports_reasoning: bool = True
    supports_vision: bool = False
    supports_tools: bool = True
    quality_score: float = 0.85
    speed_score: float = 0.85
    cost_per_input_token: float = 0.0
    cost_per_output_token: float = 0.0


class RuleCreateRequest(BaseModel):
    id: Optional[str] = None
    name: str
    description: Optional[str] = None
    priority: int = 10
    is_enabled: bool = True
    condition_field: str
    condition_operator: str
    condition_value: str
    action_type: str
    action_target: str


class WorkspaceCreateRequest(BaseModel):
    id: Optional[str] = None
    name: str
    description: Optional[str] = None
    daily_budget: float = 100.0
    monthly_budget: float = 1000.0
    rate_limit_rpm: int = 120
    rate_limit_tpm: int = 200000


class WorkspaceUpdateRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    daily_budget: Optional[float] = None
    monthly_budget: Optional[float] = None
    rate_limit_rpm: Optional[int] = None
    rate_limit_tpm: Optional[int] = None
    is_active: Optional[bool] = None


class ApiKeyCreateRequest(BaseModel):
    name: str
    workspace_id: Optional[str] = None
    rate_limit_rpm: Optional[int] = Field(None, gt=0)
    rate_limit_tpm: Optional[int] = Field(None, gt=0)


# Helper to convert DB model record to Pydantic ModelMetadata
def db_model_to_meta(m: ModelRecord) -> ModelMetadata:
    return ModelMetadata(
        id=m.id,
        name=m.name,
        provider=m.provider,
        type=m.type,
        tier=ModelTier(m.tier) if m.tier in [t.value for t in ModelTier] else ModelTier.BALANCED,
        context_window=m.context_window,
        supports_coding=m.supports_coding,
        supports_reasoning=m.supports_reasoning,
        supports_vision=m.supports_vision,
        supports_tools=m.supports_tools,
        quality_score=m.quality_score,
        speed_score=m.speed_score,
        reliability_score=m.reliability_score,
        cost_per_input_token=m.cost_per_input_token,
        cost_per_output_token=m.cost_per_output_token,
        availability=m.availability,
        is_active=m.is_active,
    )


@router.post("/api/route", response_model=Dict[str, Any])
async def api_route_prompt(
    req: RouteOnlyRequest, 
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db)
):
    """
    Dry-run routing inspection endpoint:
    Analyzes request and produces structured routing decision without invoking provider.
    """
    # Enforce Rate Limiting per workspace / API key
    await rate_limiter.enforce_rate_limit(
        identifier=auth.api_key_id or auth.workspace_id,
        limit_rpm=auth.rate_limit_rpm,
    )

    t_start = time.perf_counter()
    req_id = f"req_{uuid.uuid4().hex[:12]}"
    
    # 1. Analyze Request
    analysis = await analyze_request(req.prompt, req.analyzer_mode)
    
    # 2. Fetch Models & Policy
    res_m = await db.execute(select(ModelRecord).filter_by(is_active=True))
    db_models = res_m.scalars().all()
    models = [db_model_to_meta(m) for m in db_models]

    policy_name = req.policy or settings.DEFAULT_ROUTING_POLICY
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

    # 4. Routing Decision
    decision = route_request(
        analysis=analysis,
        available_models=models,
        policy_weights=weights,
        policy_name=policy_name,
        rules=rules,
        budget_percent=budget_pct,
        request_id=req_id,
    )

    t_route_ms = (time.perf_counter() - t_start) * 1000.0

    return {
        "request_id": req_id,
        "analysis": analysis.model_dump(),
        "decision": decision.model_dump(),
        "routing_latency_ms": round(t_route_ms, 2),
    }


def build_traffic_event_payload(req_record: RequestRecord) -> Dict[str, Any]:
    """
    Construct the SSE traffic event payload from an in-memory RequestRecord.
    Preserves exact schema and serialization expected by frontend and server.py.
    """
    ts = getattr(req_record, "timestamp", None)
    if ts and hasattr(ts, "isoformat"):
        timestamp_str = ts.isoformat()
    elif ts:
        timestamp_str = str(ts)
    else:
        timestamp_str = datetime.now(timezone.utc).isoformat()

    return {
        "request_id": req_record.request_id,
        "timestamp": timestamp_str,
        "prompt": req_record.prompt,
        "task_type": req_record.task_type,
        "complexity": req_record.complexity,
        "selected_model": req_record.selected_model,
        "provider": req_record.provider,
        "status": req_record.status,
        "total_latency_ms": req_record.total_latency_ms,
        "estimated_cost": req_record.estimated_cost,
    }


def _publish_in_memory_traffic_event(req_record: RequestRecord) -> None:
    """
    Publish routing decision event payload to in-memory broadcaster after successful DB commit.
    Non-blocking, zero additional DB queries.
    """
    try:
        payload = build_traffic_event_payload(req_record)
        get_broadcaster().publish_nowait(payload)
    except Exception as exc:
        logger.warning("Failed to publish traffic event to in-memory broadcaster: %s", exc)


@router.post("/api/route/run", response_model=Dict[str, Any])
@router.post("/api/route/stream", response_model=Dict[str, Any])
@router.post("/api/generate", response_model=Dict[str, Any])
async def api_generate_response(
    req: GenerateRequest, 
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db)
):
    """
    End-to-End routed execution:
    Analyzes -> Routes -> Executes Selected Model / Fallback -> Records Decision & Metrics.
    """
    # Enforce Rate Limiting per workspace / API key
    await rate_limiter.enforce_rate_limit(
        identifier=auth.api_key_id or auth.workspace_id,
        limit_rpm=auth.rate_limit_rpm,
    )

    t_start = time.perf_counter()
    req_id = f"req_{uuid.uuid4().hex[:12]}"
    
    # 1. Analyze Request
    analysis = await analyze_request(req.prompt, req.analyzer_mode)

    # 2. Fetch Models & Policy
    res_m = await db.execute(select(ModelRecord).filter_by(is_active=True))
    db_models = res_m.scalars().all()
    models = [db_model_to_meta(m) for m in db_models]

    policy_name = req.policy or settings.DEFAULT_ROUTING_POLICY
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
    budget_pct, budget_mode = await check_budget_threshold(db, 0.0)

    # 4. Route
    decision = route_request(
        analysis=analysis,
        available_models=models,
        policy_weights=weights,
        policy_name=policy_name,
        rules=rules,
        budget_percent=budget_pct,
        request_id=req_id,
    )

    t_routing_done = time.perf_counter()
    routing_latency_ms = (t_routing_done - t_start) * 1000.0

    # If force model requested, override
    selected_model_id = req.force_model or decision.selected_model
    target_meta = next((m for m in models if m.id == selected_model_id), None)
    selected_provider_id = target_meta.provider if target_meta else decision.provider

    if req.stream:
        from app.storage.database import AsyncSessionLocal
        import json
        
        async def stream_generator():
            p_id = selected_provider_id
            m_id = selected_model_id
            is_fallback = False
            
            if not circuit_breaker.is_available(p_id):
                p_id = "mock"
                m_id = "mock-balanced"
                is_fallback = True

            provider = provider_registry.get_provider(p_id) or provider_registry.get_provider("mock")
            full_content = ""
            first_token_ms = None
            t_stream_start = time.perf_counter()
            
            yield {"event": "start", "data": json.dumps({"model": m_id, "provider": p_id})}
            
            try:
                async for chunk in provider.stream(
                    prompt=req.prompt,
                    model_id=m_id,
                    system_prompt=req.system_prompt,
                    temperature=req.temperature,
                ):
                    if first_token_ms is None:
                        first_token_ms = (time.perf_counter() - t_stream_start) * 1000.0
                    full_content += chunk
                    yield {"event": "chunk", "data": json.dumps({"chunk": chunk})}
            except Exception as e:
                yield {"event": "error", "data": json.dumps({"error": str(e)})}
            
            t_total = time.perf_counter() - t_start
            
            async with AsyncSessionLocal() as stream_db:
                in_tok = max(1, len(req.prompt) // 4)
                out_tok = max(1, len(full_content) // 4)
                cost_in = target_meta.cost_per_input_token if target_meta else 0.0
                cost_out = target_meta.cost_per_output_token if target_meta else 0.0
                actual_cost = round((in_tok * cost_in) + (out_tok * cost_out), 6)
                
                res_base = await stream_db.execute(select(ModelRecord).filter_by(id=settings.BASELINE_MODEL_ID))
                base_m = res_base.scalar_one_or_none()
                base_cost = round((in_tok * base_m.cost_per_input_token) + (out_tok * base_m.cost_per_output_token), 6) if base_m else 0.0
                saved_cost = max(0.0, round(base_cost - actual_cost, 6))

                from app.budgets.manager import check_budget_threshold
                await check_budget_threshold(stream_db, actual_cost)
                
                req_record = RequestRecord(
                    request_id=req_id,
                    workspace_id=auth.workspace_id,
                    api_key_id=auth.api_key_id,
                    prompt=req.prompt,
                    task_type=analysis.task_type.value,
                    complexity=analysis.complexity,
                    context_size=analysis.context_size,
                    reasoning_required=analysis.reasoning_required,
                    coding_required=analysis.coding_required,
                    routing_policy=policy_name,
                    selected_model=m_id,
                    provider=p_id,
                    status="SUCCESS",
                    fallback_used=is_fallback,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    total_tokens=in_tok + out_tok,
                    estimated_cost=actual_cost,
                    baseline_cost=base_cost,
                    cost_saved=saved_cost,
                    routing_latency_ms=round(routing_latency_ms, 2),
                    provider_latency_ms=round((time.perf_counter() - t_stream_start) * 1000.0, 2),
                    total_latency_ms=round(t_total * 1000.0, 2),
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
                    model_id=m_id,
                    provider=p_id,
                    content=full_content,
                    finish_reason="stop",
                    is_mock=(p_id == "mock"),
                )
                stream_db.add(resp_record)
                await stream_db.commit()

                # Post-commit: publish to in-memory broadcaster for live SSE clients
                _publish_in_memory_traffic_event(req_record)

                log_router_event(
                    event_name="request_completed_stream",
                    request_id=req_id,
                    model=m_id,
                    provider=p_id,
                    duration_ms=round(t_total * 1000.0, 2),
                    metadata={"tokens": in_tok + out_tok, "cost": actual_cost, "fallback": is_fallback, "workspace_id": auth.workspace_id},
                )
            
            yield {"event": "done", "data": "[DONE]"}

        return EventSourceResponse(stream_generator())
    
    # 5. Provider Execution with Fallback & Retries (Non-stream)
    provider_resp, fallback_used, orig_model, fallback_reason = await execute_with_fallback(
        prompt=req.prompt,
        selected_model_id=selected_model_id,
        selected_provider_id=selected_provider_id,
        all_models=models,
        system_prompt=req.system_prompt,
        temperature=req.temperature,
        max_retries=req.max_retries,
    )

    total_latency_ms = (time.perf_counter() - t_start) * 1000.0

    # 6. Calculate actual costs
    actual_model_meta = next((m for m in models if m.id == provider_resp.model), target_meta)
    cost_in_rate = actual_model_meta.cost_per_input_token if actual_model_meta else 0.0
    cost_out_rate = actual_model_meta.cost_per_output_token if actual_model_meta else 0.0
    actual_cost = round((provider_resp.input_tokens * cost_in_rate) + (provider_resp.output_tokens * cost_out_rate), 6)

    # Baseline cost calculation
    res_base = await db.execute(select(ModelRecord).filter_by(id=settings.BASELINE_MODEL_ID))
    base_m = res_base.scalar_one_or_none()
    base_cost = 0.0
    if base_m:
        base_cost = round((provider_resp.input_tokens * base_m.cost_per_input_token) + (provider_resp.output_tokens * base_m.cost_per_output_token), 6)
    saved_cost = max(0.0, round(base_cost - actual_cost, 6))

    # Update budget spend
    await check_budget_threshold(db, actual_cost)

    # 7. Persistence
    req_record = RequestRecord(
        request_id=req_id,
        workspace_id=auth.workspace_id,
        api_key_id=auth.api_key_id,
        prompt=req.prompt,
        task_type=analysis.task_type.value,
        complexity=analysis.complexity,
        context_size=analysis.context_size,
        reasoning_required=analysis.reasoning_required,
        coding_required=analysis.coding_required,
        routing_policy=policy_name,
        selected_model=provider_resp.model or selected_model_id,
        provider=provider_resp.provider or selected_provider_id,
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
        model_id=provider_resp.model or selected_model_id,
        provider=provider_resp.provider or selected_provider_id,
        content=provider_resp.content,
        finish_reason=provider_resp.finish_reason,
        is_mock=provider_resp.is_mock,
    )
    db.add(resp_record)
    await db.commit()

    # Post-commit: publish to in-memory broadcaster for live SSE clients
    _publish_in_memory_traffic_event(req_record)

    # 8. Structured Observability Event
    log_router_event(
        event_name="request_completed",
        request_id=req_id,
        model=provider_resp.model,
        provider=provider_resp.provider,
        duration_ms=round(total_latency_ms, 2),
        metadata={"tokens": provider_resp.total_tokens, "cost": actual_cost, "fallback": fallback_used},
    )

    return {
        "request_id": req_id,
        "analysis": analysis.model_dump(),
        "decision": decision.model_dump(),
        "response": provider_resp.model_dump(),
        "metrics": {
            "routing_latency_ms": round(routing_latency_ms, 2),
            "provider_latency_ms": round(provider_resp.provider_latency_ms, 2),
            "total_latency_ms": round(total_latency_ms, 2),
            "estimated_cost_usd": actual_cost,
            "baseline_cost_usd": base_cost,
            "cost_saved_usd": saved_cost,
            "fallback_used": fallback_used,
            "fallback_reason": fallback_reason,
        },
    }



# Models & Registry Endpoints
@router.get("/api/models")
async def list_models(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(ModelRecord).order_by(ModelRecord.tier, ModelRecord.name))
    return res.scalars().all()


@router.post("/api/models")
async def create_model(req: ModelCreateRequest, db: AsyncSession = Depends(get_db)):
    record = ModelRecord(
        id=req.id,
        name=req.name,
        provider=req.provider,
        type=req.type,
        tier=req.tier,
        context_window=req.context_window,
        supports_coding=req.supports_coding,
        supports_reasoning=req.supports_reasoning,
        supports_vision=req.supports_vision,
        supports_tools=req.supports_tools,
        quality_score=req.quality_score,
        speed_score=req.speed_score,
        cost_per_input_token=req.cost_per_input_token,
        cost_per_output_token=req.cost_per_output_token,
    )
    db.add(record)
    await db.commit()
    return record


# Providers Endpoint (Never returning secrets)
@router.get("/api/providers")
async def list_providers(db: AsyncSession = Depends(get_db)):
    providers_info = []
    for pid, p in provider_registry.list_providers().items():
        health = await p.check_health()
        providers_info.append({
            "id": pid,
            "name": p.name,
            "status": health.get("status", "READY"),
            "base_url": p.base_url,
            "message": health.get("message"),
            "models_available": health.get("models_available", []),
            "credentials_status": "Loaded from environment (.env)" if getattr(p, "api_key", None) or pid in ["mock", "ollama"] else "Not configured",
        })
    return providers_info


# Live Traffic & Decisions
@router.get("/api/traffic")
async def get_traffic_feed(limit: int = 50, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(RequestRecord).order_by(desc(RequestRecord.timestamp)).limit(limit))
    return res.scalars().all()



def normalize_traffic_payload(raw_data: Any) -> Optional[Dict[str, Any]]:
    """
    Normalize Redis Pub/Sub messages to the standard 10-field traffic item contract.
    Handles both full traffic item dictionaries and structured log_router_event payloads.
    """
    try:
        if isinstance(raw_data, (str, bytes)):
            data = json.loads(raw_data)
        elif isinstance(raw_data, dict):
            data = raw_data
        else:
            return None

        if not isinstance(data, dict):
            return None

        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}

        request_id = data.get("request_id") or ""
        timestamp = data.get("timestamp") or datetime.datetime.now(datetime.timezone.utc).isoformat()
        prompt = data.get("prompt") or metadata.get("prompt") or ""
        task_type = data.get("task_type") or metadata.get("task_type") or "GENERAL_QA"
        complexity = float(data.get("complexity", metadata.get("complexity", 0.5)))
        selected_model = data.get("selected_model") or data.get("model") or ""
        provider = data.get("provider") or ""
        status = data.get("status") or metadata.get("status") or "SUCCESS"

        latency = data.get("total_latency_ms")
        if latency is None:
            latency = data.get("duration_ms", 0.0)
        total_latency_ms = float(latency or 0.0)

        cost = data.get("estimated_cost")
        if cost is None:
            cost = metadata.get("cost", 0.0)
        estimated_cost = float(cost or 0.0)

        return {
            "request_id": request_id,
            "timestamp": timestamp,
            "prompt": prompt,
            "task_type": task_type,
            "complexity": complexity,
            "selected_model": selected_model,
            "provider": provider,
            "status": status,
            "total_latency_ms": round(total_latency_ms, 2),
            "estimated_cost": round(estimated_cost, 6),
        }
    except Exception as exc:
        logger.warning("Failed to normalize traffic payload: %s", exc)
        return None


@router.get("/api/traffic/stream")
async def traffic_stream():
    """
    SSE Live Stream endpoint for the Traffic Control Room visualization.
    Pushes newly persisted requests to connected frontend clients.
    Uses Redis Pub/Sub when available, otherwise falls back to InMemoryTrafficBroadcaster.
    """
    # In-Memory Broadcaster generator (primary fallback and standalone mechanism)
    async def in_memory_event_generator(initial_seen_ids=None, initial_seen_order=None):
        broadcaster = get_broadcaster()
        # 1. Register queue BEFORE fetching snapshot to avoid race conditions
        queue = broadcaster.subscribe()
        seen_ids = initial_seen_ids if initial_seen_ids is not None else set()
        seen_order = initial_seen_order if initial_seen_order is not None else deque()
        try:
            # 2. Fetch and send initial database snapshot if not already queued or seen
            initial_snapshot_event = None
            async with AsyncSessionLocal() as session:
                res = await session.execute(
                    select(RequestRecord).order_by(desc(RequestRecord.timestamp)).limit(1)
                )
                latest = res.scalar_one_or_none()
                if latest:
                    # Check if this latest record is already queued from an in-flight commit
                    queued_ids = broadcaster.get_queued_ids(queue)
                    if latest.request_id not in queued_ids and latest.request_id not in seen_ids:
                        seen_ids.add(latest.request_id)
                        seen_order.append(latest.request_id)
                        initial_snapshot_event = {
                            "event": "traffic_event",
                            "data": json.dumps(build_traffic_event_payload(latest)),
                        }

            if initial_snapshot_event:
                yield initial_snapshot_event

            # 3. Process queued events and wait without database polling
            while True:
                payload = await queue.get()
                req_id = payload.get("request_id")
                if req_id and req_id in seen_ids:
                    # Deduplicate against initial snapshot or previously yielded event
                    continue
                if req_id:
                    seen_ids.add(req_id)
                    seen_order.append(req_id)
                    if len(seen_order) > 500:
                        oldest = seen_order.popleft()
                        seen_ids.discard(oldest)

                yield {
                    "event": "traffic_event",
                    "data": json.dumps(payload),
                }
        finally:
            # Always unsubscribe in finally block on disconnect or termination
            broadcaster.unsubscribe(queue)

    redis = get_redis()
    if redis:
        async def redis_event_generator():
            pubsub = redis.pubsub()
            seen_ids = set()
            seen_order = deque()
            try:
                await pubsub.subscribe("traffic_stream")
                # 1. Initial snapshot from database
                initial_redis_event = None
                async with AsyncSessionLocal() as session:
                    res = await session.execute(
                        select(RequestRecord).order_by(desc(RequestRecord.timestamp)).limit(1)
                    )
                    latest = res.scalar_one_or_none()
                    if latest:
                        seen_ids.add(latest.request_id)
                        seen_order.append(latest.request_id)
                        initial_redis_event = {
                            "event": "traffic_event",
                            "data": json.dumps(build_traffic_event_payload(latest)),
                        }

                if initial_redis_event:
                    yield initial_redis_event

                # 2. Stream live events from Redis Pub/Sub
                async for message in pubsub.listen():
                    if message["type"] == "message":
                        payload = normalize_traffic_payload(message["data"])
                        if payload:
                            req_id = payload.get("request_id")
                            if req_id and req_id in seen_ids:
                                continue
                            if req_id:
                                seen_ids.add(req_id)
                                seen_order.append(req_id)
                                if len(seen_order) > 500:
                                    oldest = seen_order.popleft()
                                    seen_ids.discard(oldest)
                            yield {
                                "event": "traffic_event",
                                "data": json.dumps(payload),
                            }
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception as exc:
                logger.warning("Redis Pub/Sub error (%s); falling back to in-memory stream.", exc)
                async for evt in in_memory_event_generator(seen_ids, seen_order):
                    yield evt
            finally:
                try:
                    await pubsub.unsubscribe("traffic_stream")
                    await pubsub.close()
                except Exception:
                    pass

        return EventSourceResponse(redis_event_generator())

    return EventSourceResponse(in_memory_event_generator())


TRAFFIC_EXPORT_FIELDS = [
    "timestamp",
    "request_id",
    "prompt_preview",
    "task_type",
    "complexity",
    "selected_model",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost_saved",
    "total_latency_ms",
]


def _serialize_traffic_row(record: RequestRecord) -> dict:
    return {
        "timestamp": record.timestamp.isoformat() if record.timestamp else "",
        "request_id": record.request_id,
        "prompt_preview": (record.prompt or "")[:200],
        "task_type": record.task_type,
        "complexity": record.complexity,
        "selected_model": record.selected_model,
        "input_tokens": record.input_tokens,
        "output_tokens": record.output_tokens,
        "total_tokens": record.total_tokens,
        "cost_saved": record.cost_saved,
        "total_latency_ms": record.total_latency_ms,
    }


@router.get("/api/traffic/export")
async def export_traffic(
    format: str = Query("json", pattern="^(csv|json)$"),
    limit: int = Query(1000, ge=1, le=5000),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="start_date must be less than or equal to end_date",
        )

    stmt = select(RequestRecord)
    if start_date is not None:
        stmt = stmt.where(RequestRecord.timestamp >= start_date)
    if end_date is not None:
        stmt = stmt.where(RequestRecord.timestamp <= end_date)
    stmt = stmt.order_by(desc(RequestRecord.timestamp)).limit(limit)

    headers = {
        "Content-Disposition": f"attachment; filename=traffic-export.{format}",
    }

    if format == "json":
        async def json_generator():
            stream = await db.stream_scalars(stmt.execution_options(yield_per=250))
            yield "["
            first = True
            async for record in stream:
                if not first:
                    yield ","
                first = False
                yield json.dumps(_serialize_traffic_row(record))
            yield "]"

        return StreamingResponse(
            json_generator(),
            media_type="application/json",
            headers=headers,
        )

    async def csv_generator():
        stream = await db.stream_scalars(stmt.execution_options(yield_per=250))
        header_buf = io.StringIO()
        header_writer = csv.DictWriter(header_buf, fieldnames=TRAFFIC_EXPORT_FIELDS)
        header_writer.writeheader()
        yield header_buf.getvalue()

        async for record in stream:
            row_buf = io.StringIO()
            row_writer = csv.DictWriter(row_buf, fieldnames=TRAFFIC_EXPORT_FIELDS)
            row_writer.writerow(_serialize_traffic_row(record))
            yield row_buf.getvalue()

    return StreamingResponse(
        csv_generator(),
        media_type="text/csv",
        headers=headers,
    )


@router.get("/api/decisions/{decision_id_or_request_id}")
async def get_decision_details(decision_id_or_request_id: str, db: AsyncSession = Depends(get_db)):
    res_dec = await db.execute(
        select(RoutingDecisionRecord).filter(
            (RoutingDecisionRecord.decision_id == decision_id_or_request_id)
            | (RoutingDecisionRecord.request_id == decision_id_or_request_id)
        )
    )
    dec = res_dec.scalar_one_or_none()
    if not dec:
        raise HTTPException(status_code=404, detail="Decision not found")

    res_req = await db.execute(select(RequestRecord).filter_by(request_id=dec.request_id))
    req = res_req.scalar_one_or_none()

    res_resp = await db.execute(select(ResponseRecord).filter_by(request_id=dec.request_id))
    resp = res_resp.scalar_one_or_none()

    return {
        "decision": dec,
        "request": req,
        "response": resp,
    }


# Feedback & Thompson Sampling RL Auto-Tuning
@router.post("/api/feedback")
async def submit_feedback(req: FeedbackSubmitRequest, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(RequestRecord).filter_by(request_id=req.request_id))
    request_rec = res.scalar_one_or_none()
    if not request_rec:
        raise HTTPException(status_code=404, detail="Request ID not found")

    feedback_id = f"fb_{uuid.uuid4().hex[:10]}"
    feedback_rating = 1 if req.rating > 0 else -1
    feedback = FeedbackRecord(
        id=feedback_id,
        request_id=req.request_id,
        model_id=request_rec.selected_model,
        task_type=request_rec.task_type,
        rating=feedback_rating,
        comment=req.comment,
    )
    db.add(feedback)
    await db.commit()

    # Update Thompson Sampling Bayesian posterior (capture feedback_id prior to
    # record_feedback in case an insert-conflict rollback expires ORM instances)
    await thompson_bandit.record_feedback(
        task_type=request_rec.task_type,
        model_id=request_rec.selected_model,
        rating=feedback_rating,
        db=db,
    )

    return {"status": "success", "feedback_id": feedback_id}


@router.get("/api/rl/stats")
async def get_rl_bandit_stats(task_type: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """Returns learned Bayesian posterior reward distributions and empirical win rates."""
    return await thompson_bandit.get_stats(db=db, task_type=task_type)


# Analytics Endpoints
@router.get("/api/analytics")
async def get_analytics(db: AsyncSession = Depends(get_db)):
    return await get_system_analytics(db)


@router.get("/api/analytics/savings")
async def get_savings(baseline_model: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    return await calculate_cost_savings(db, baseline_model)


# Rules Endpoints
@router.get("/api/rules")
async def list_rules(
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(RoutingRuleRecord).order_by(desc(RoutingRuleRecord.priority)))
    return res.scalars().all()


@router.post("/api/rules")
async def create_rule(
    req: RuleCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    require_admin_access(auth)
    rule_id = req.id or f"rule-{uuid.uuid4().hex[:8]}"
    record = RoutingRuleRecord(
        id=rule_id,
        name=req.name,
        description=req.description,
        priority=req.priority,
        is_enabled=req.is_enabled,
        condition_field=req.condition_field,
        condition_operator=req.condition_operator,
        condition_value=req.condition_value,
        action_type=req.action_type,
        action_target=req.action_target,
    )
    db.add(record)
    await db.commit()
    return record


@router.put("/api/rules/{rule_id}")
async def update_rule(
    rule_id: str,
    req: RuleCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    require_admin_access(auth)
    res = await db.execute(select(RoutingRuleRecord).filter_by(id=rule_id))
    rule = res.scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    rule.name = req.name
    rule.description = req.description
    rule.priority = req.priority
    rule.is_enabled = req.is_enabled
    rule.condition_field = req.condition_field
    rule.condition_operator = req.condition_operator
    rule.condition_value = req.condition_value
    rule.action_type = req.action_type
    rule.action_target = req.action_target
    await db.commit()
    return rule


@router.delete("/api/rules/{rule_id}")
async def delete_rule(
    rule_id: str,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    require_admin_access(auth)
    res = await db.execute(select(RoutingRuleRecord).filter_by(id=rule_id))
    rule = res.scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    await db.delete(rule)
    await db.commit()
    return {"status": "deleted", "id": rule_id}


# Policies
@router.get("/api/policies")
async def list_policies(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(RoutingPolicyRecord))
    return res.scalars().all()


# Budgets
@router.get("/api/budgets")
async def get_budget(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(BudgetRecord).filter_by(id="default"))
    return res.scalar_one_or_none()


# Experiments
@router.get("/api/experiments")
async def list_experiments(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(ExperimentRecord))
    return res.scalars().all()


# Workspaces
@router.get("/api/workspaces")
async def list_workspaces(
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    ws_query = select(WorkspaceRecord)
    if not is_admin_context(auth):
        ws_query = ws_query.filter_by(id=auth.workspace_id)
    res = await db.execute(ws_query)
    workspaces = res.scalars().all()
    if not workspaces:
        return []
    
    agg_query = select(
        RequestRecord.workspace_id,
        func.count(RequestRecord.request_id).label("total_requests"),
        func.coalesce(func.sum(RequestRecord.estimated_cost), 0.0).label("total_spend"),
    )
    if not is_admin_context(auth):
        agg_query = agg_query.where(RequestRecord.workspace_id == auth.workspace_id)
    agg_res = await db.execute(agg_query.group_by(RequestRecord.workspace_id))
    stats_by_workspace = {
        row.workspace_id: (int(row.total_requests or 0), float(row.total_spend or 0.0))
        for row in agg_res.all()
    }

    items = []
    for ws in workspaces:
        total_requests, total_spend = stats_by_workspace.get(ws.id, (0, 0.0))
        items.append(
            {
                "id": ws.id,
                "name": ws.name,
                "description": ws.description,
                "daily_budget": ws.daily_budget,
                "monthly_budget": ws.monthly_budget,
                "rate_limit_rpm": ws.rate_limit_rpm,
                "rate_limit_tpm": ws.rate_limit_tpm,
                "is_active": ws.is_active,
                "total_requests": total_requests,
                "total_spend": round(total_spend, 6),
                "created_at": ws.created_at.isoformat() if ws.created_at else None,
            }
        )

    return items


@router.post("/api/workspaces")
async def create_workspace(
    req: WorkspaceCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    require_admin_access(auth)
    ws_id = req.id or f"ws_{uuid.uuid4().hex[:8]}"
    existing = await db.execute(select(WorkspaceRecord).filter_by(id=ws_id))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail=f"Workspace with id '{ws_id}' already exists")
    record = WorkspaceRecord(
        id=ws_id,
        name=req.name,
        description=req.description,
        daily_budget=req.daily_budget,
        monthly_budget=req.monthly_budget,
        rate_limit_rpm=req.rate_limit_rpm,
        rate_limit_tpm=req.rate_limit_tpm,
        is_active=True,
    )
    db.add(record)
    await db.commit()
    return record


@router.get("/api/workspaces/{workspace_id}")
async def get_workspace(
    workspace_id: str,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    require_workspace_access(auth, workspace_id)
    res = await db.execute(select(WorkspaceRecord).filter_by(id=workspace_id))
    ws = res.scalar_one_or_none()
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return ws


@router.put("/api/workspaces/{workspace_id}")
async def update_workspace(
    workspace_id: str,
    req: WorkspaceUpdateRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    require_admin_access(auth)
    res = await db.execute(select(WorkspaceRecord).filter_by(id=workspace_id))
    ws = res.scalar_one_or_none()
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if req.name is not None:
        ws.name = req.name
    if req.description is not None:
        ws.description = req.description
    if req.daily_budget is not None:
        ws.daily_budget = req.daily_budget
    if req.monthly_budget is not None:
        ws.monthly_budget = req.monthly_budget
    if req.rate_limit_rpm is not None:
        ws.rate_limit_rpm = req.rate_limit_rpm
    if req.rate_limit_tpm is not None:
        ws.rate_limit_tpm = req.rate_limit_tpm
    if req.is_active is not None:
        ws.is_active = req.is_active
    await db.commit()
    return ws


# API Keys
@router.get("/api/keys")
async def list_api_keys(
    workspace_id: Optional[str] = None,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    query = select(ApiKeyRecord)
    if not is_admin_context(auth):
        if workspace_id is not None:
            require_workspace_access(auth, workspace_id)
        query = query.filter_by(workspace_id=auth.workspace_id)
    elif workspace_id:
        query = query.filter_by(workspace_id=workspace_id)
    res = await db.execute(query)
    keys = res.scalars().all()
    return [
        {
            "id": k.id,
            "name": k.name,
            "key_prefix": k.key_prefix,
            "workspace_id": k.workspace_id,
            "rate_limit_rpm": k.rate_limit_rpm,
            "rate_limit_tpm": k.rate_limit_tpm,
            "is_active": k.is_active,
            "created_at": k.created_at.isoformat() if k.created_at else None,
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
            "expires_at": k.expires_at.isoformat() if k.expires_at else None,
        }
        for k in keys
    ]


@router.post("/api/keys")
async def create_api_key(
    req: ApiKeyCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    target_workspace_id = req.workspace_id or auth.workspace_id
    require_workspace_access(auth, target_workspace_id)

    if not is_admin_context(auth) and (
        req.rate_limit_rpm is not None or req.rate_limit_tpm is not None
    ):
        raise HTTPException(
            status_code=403,
            detail="Only administrators can configure custom per-key rate limits.",
        )

    # Verify workspace exists
    ws_res = await db.execute(select(WorkspaceRecord).filter_by(id=target_workspace_id))
    if not ws_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail=f"Workspace '{target_workspace_id}' not found")
    
    raw_key, key_hash, key_prefix = generate_api_key()
    key_id = f"key_{uuid.uuid4().hex[:8]}"
    record = ApiKeyRecord(
        id=key_id,
        key_hash=key_hash,
        key_prefix=key_prefix,
        name=req.name,
        workspace_id=target_workspace_id,
        rate_limit_rpm=req.rate_limit_rpm,
        rate_limit_tpm=req.rate_limit_tpm,
        is_active=True,
    )
    db.add(record)
    await db.commit()
    
    return {
        "id": record.id,
        "name": record.name,
        "key": raw_key,  # Returned only once upon creation
        "key_prefix": record.key_prefix,
        "workspace_id": record.workspace_id,
        "rate_limit_rpm": record.rate_limit_rpm,
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }


@router.delete("/api/keys/{key_id}")
async def revoke_api_key(
    key_id: str,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(ApiKeyRecord).filter_by(id=key_id))
    key = res.scalar_one_or_none()
    if not key:
        raise HTTPException(status_code=404, detail="API key not found")
    require_workspace_access(auth, key.workspace_id)
    key.is_active = False
    await db.commit()
    return {"status": "revoked", "id": key_id}


# Prometheus Metrics
@router.get("/metrics")
@router.get("/api/metrics")
async def get_prometheus_metrics():
    """Prometheus exposition metrics scraping endpoint."""
    content, content_type = metrics_collector.export_metrics()
    return Response(content=content, media_type=content_type)


# Benchmark & Pareto Evaluator
class BenchmarkRunRequest(BaseModel):
    dataset: str = "gsm8k"
    limit: int = Field(10, ge=1, le=100)
    policies: Optional[List[str]] = None
    models: Optional[List[str]] = None
    baseline_model: str = "gpt-6.2-astra"


@router.get("/api/benchmarks/datasets")
async def get_benchmark_datasets():
    """List available benchmark evaluation datasets."""
    return {
        "datasets": [
            {"id": "gsm8k", "name": "GSM8K", "category": "Math Reasoning", "description": "Grade school math multi-step word problems with numerical answers."},
            {"id": "humaneval", "name": "HumanEval", "category": "Code Synthesis", "description": "Python coding challenges with unit test assertions and syntax verification."},
            {"id": "mmlu", "name": "MMLU", "category": "General Knowledge", "description": "Multiple-choice knowledge benchmarks across science, engineering, and reasoning."},
        ]
    }


@router.post("/api/benchmarks/run")
async def run_benchmark_evaluation(req: BenchmarkRunRequest):
    """Execute benchmark suite and return Pareto frontier evaluation report."""
    from app.experiments.benchmark import benchmark_runner
    report = await benchmark_runner.run_benchmark(
        dataset_name=req.dataset,
        limit=req.limit,
        policies_to_test=req.policies,
        models_to_test=req.models,
        baseline_model=req.baseline_model,
    )
    return report.model_dump()


# Health Check
@router.get("/api/health")
async def get_health():
    return {
        "status": "healthy",
        "service": "Model Router AI Control Room",
        "version": "1.0.0",
        "environment": settings.APP_ENV,
    }
