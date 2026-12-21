import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from main import app
from app.storage.models import RequestRecord
from app.storage.database import AsyncSessionLocal, Base, engine
from sqlalchemy import delete

@pytest.fixture
async def db_session():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_export_traffic_edge_cases(db_session, client):
    await db_session.execute(delete(RequestRecord))
    await db_session.commit()

    # Empty CSV has header only (no data rows)
    empty_csv = await client.get("/api/traffic/export?format=csv")
    assert empty_csv.status_code == 200
    assert list(csv.DictReader(io.StringIO(empty_csv.text))) == []

    # Invalid format rejected
    bad_fmt = await client.get("/api/traffic/export?format=xml")
    assert bad_fmt.status_code == 422

    # Long prompt truncation + exact boundary timestamps
    boundary = datetime.now(timezone.utc).replace(tzinfo=None)
    long_prompt = "x" * 500
    await _insert_record(
        db_session,
        request_id="req_long",
        timestamp=boundary,
        prompt=long_prompt,
    )

    resp = await client.get(
        "/api/traffic/export",
        params={
            "format": "json",
            "start_date": boundary.isoformat(),
            "end_date": boundary.isoformat(),
            "limit": 5000,
        },
    )
    assert resp.status_code == 200
    row = next(r for r in resp.json() if r["request_id"] == "req_long")
    assert len(row["prompt_preview"]) == 200


async def _insert_record(
    session,
    *,
    request_id: str,
    timestamp,
    prompt="hello world",
    complexity=0.2,
    provider="openai",
    cost_saved=0.1,
    latency_ms=12.5,
):
    record = RequestRecord(
        request_id=request_id,
        timestamp=timestamp,
        prompt=prompt,
        task_type="chat",
        complexity=complexity,
        routing_policy="balanced",
        selected_model="gpt-6.2-sol",
        provider=provider,
        status="success",
        fallback_used=False,
        input_tokens=10,
        output_tokens=20,
        total_tokens=30,
        cost_saved=cost_saved,
        total_latency_ms=latency_ms,
    )
    session.add(record)
    await session.commit()
    return record


@pytest.mark.asyncio
async def test_export_traffic_json_and_csv_roundtrip(db_session, client):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    req_id = f"req_{uuid.uuid4().hex[:8]}"
    await _insert_record(db_session, request_id=req_id, timestamp=now)

    resp_json = await client.get("/api/traffic/export?format=json")
    assert resp_json.status_code == 200
    assert "traffic-export.json" in resp_json.headers["content-disposition"]
    payload = resp_json.json()
    assert any(r["request_id"] == req_id for r in payload)

    resp_csv = await client.get("/api/traffic/export?format=csv")
    assert resp_csv.status_code == 200
    assert "traffic-export.csv" in resp_csv.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(resp_csv.text)))
    assert any(r["request_id"] == req_id for r in rows)
    assert set(rows[0].keys()) == {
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
    }


@pytest.mark.asyncio
async def test_export_traffic_limit_and_validation(db_session, client):
    base = datetime.now(timezone.utc).replace(tzinfo=None)
    for i in range(3):
        await _insert_record(
            db_session,
            request_id=f"req_lim_{i}_{uuid.uuid4().hex[:6]}",
            timestamp=base - timedelta(minutes=i),
        )

    resp = await client.get("/api/traffic/export?format=json&limit=2")
    assert resp.status_code == 200
    assert len(resp.json()) == 2

    assert (await client.get("/api/traffic/export?limit=0")).status_code == 422
    assert (await client.get("/api/traffic/export?limit=5001")).status_code == 422


@pytest.mark.asyncio
async def test_export_traffic_date_range_and_invalid_range(db_session, client):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await _insert_record(db_session, request_id="req_old", timestamp=now - timedelta(hours=5))
    await _insert_record(db_session, request_id="req_mid", timestamp=now - timedelta(hours=1))

    ok = await client.get(
        "/api/traffic/export",
        params={
            "format": "json",
            "start_date": (now - timedelta(hours=2)).isoformat(),
            "end_date": now.isoformat(),
        },
    )
    assert ok.status_code == 200
    ids = {r["request_id"] for r in ok.json()}
    assert "req_mid" in ids
    assert "req_old" not in ids

    bad = await client.get(
        "/api/traffic/export",
        params={
            "start_date": now.isoformat(),
            "end_date": (now - timedelta(hours=2)).isoformat(),
        },
    )
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_export_traffic_empty_and_null_prompt(db_session, client):
    empty_resp = await client.get("/api/traffic/export?format=json")
    assert empty_resp.status_code == 200
    assert empty_resp.json() == []

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await _insert_record(
        db_session,
        request_id="req_null_prompt",
        timestamp=now,
        prompt="",
    )

    resp_json = await client.get("/api/traffic/export?format=json")
    assert resp_json.status_code == 200
    row = next(r for r in resp_json.json() if r["request_id"] == "req_null_prompt")
    assert row["prompt_preview"] == ""