import uuid
import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import delete
from main import app
from app.server import lifespan
from app.router.thompson_sampling import ThompsonSamplingBandit, thompson_bandit
from app.storage.database import init_db, AsyncSessionLocal
from app.storage.models import ModelRewardPosteriorRecord
from app.config.settings import get_settings

settings = get_settings()


@pytest.fixture(autouse=True)
async def setup_db():
    await init_db()
    async with AsyncSessionLocal() as session:
        await session.execute(delete(ModelRewardPosteriorRecord))
        await session.commit()
    thompson_bandit.reset_cache()


def test_thompson_sampling_prior_and_sampling():
    bandit = ThompsonSamplingBandit()

    # Prior for model with 0.9 quality
    prior = bandit._get_or_init_prior("CODING", "gpt-4o", 0.90)
    assert prior["alpha"] == 9.0
    assert prior["beta"] == 1.0

    # Sample quality with exploration rate 0.2
    sampled = bandit.sample_quality("CODING", "gpt-4o", 0.90, exploration_rate=0.20)
    assert 0.0 <= sampled <= 1.0

    # When exploration rate is 0.0, exact base quality returned
    exact = bandit.sample_quality("CODING", "gpt-4o", 0.90, exploration_rate=0.0)
    assert exact == 0.90


@pytest.mark.asyncio
async def test_thompson_sampling_feedback_learning():
    bandit = ThompsonSamplingBandit()
    task = "DEBUGGING"
    model = "mock-power"

    async with AsyncSessionLocal() as session:
        # Initial state
        prior = bandit._get_or_init_prior(task, model, 0.70)
        initial_alpha = prior["alpha"]

        # Record 5 positive ratings
        for _ in range(5):
            await bandit.record_feedback(task, model, rating=1, db=session)

        assert prior["alpha"] == initial_alpha + 5.0
        assert prior["pos"] == 5
        assert prior["total"] == 5

        # Record 2 negative ratings
        initial_beta = prior["beta"]
        for _ in range(2):
            await bandit.record_feedback(task, model, rating=-1, db=session)

        assert prior["beta"] == initial_beta + 2.0
        assert prior["neg"] == 2
        assert prior["total"] == 7

        # Check stats method
        stats = await bandit.get_stats(session, task_type=task)
        assert len(stats) >= 1
        stat_item = next(s for s in stats if s["model_id"] == model)
        assert stat_item["positive_feedback"] == 5
        assert stat_item["negative_feedback"] == 2
        assert stat_item["total_samples"] == 7
        assert 0.0 <= stat_item["posterior_mean"] <= 1.0


@pytest.mark.asyncio
async def test_api_feedback_rl_stats_endpoint_flow():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Generate a request to obtain a real request_id
        gen_res = await client.post(
            "/api/generate",
            json={"prompt": "Optimize this binary search tree in C++", "policy": "balanced"},
        )
        assert gen_res.status_code == 200
        req_id = gen_res.json()["request_id"]

        # 2. Submit positive feedback (+1)
        fb_res = await client.post(
            "/api/feedback",
            json={"request_id": req_id, "rating": 1, "comment": "Excellent answer"},
        )
        assert fb_res.status_code == 200
        assert fb_res.json()["status"] == "success"

        # 3. Query /api/rl/stats
        rl_res = await client.get("/api/rl/stats")
        assert rl_res.status_code == 200
        stats = rl_res.json()
        assert len(stats) >= 1
        assert any(s["positive_feedback"] >= 1 for s in stats)


@pytest.mark.asyncio
async def test_thompson_sampling_hydrate_restores_posteriors_after_restart():
    bandit = ThompsonSamplingBandit()
    task = "CODING"
    model = f"mock-model-{uuid.uuid4().hex[:6]}"

    async with AsyncSessionLocal() as session:
        bandit._get_or_init_prior(task, model, 0.75)
        for _ in range(4):
            await bandit.record_feedback(task, model, rating=1, db=session)
        await bandit.record_feedback(task, model, rating=-1, db=session)

    # Simulate process restart: clear in-memory cache completely
    bandit.reset_cache()
    assert (task, model) not in bandit._cache

    async with AsyncSessionLocal() as session:
        count = await bandit.hydrate(session)
        assert count >= 1

    cached = bandit._cache[(task, model)]
    assert cached["alpha"] == pytest.approx(11.5)  # 7.5 prior + 4 pos
    assert cached["beta"] == pytest.approx(3.5)    # 2.5 prior + 1 neg
    assert cached["pos"] == 4
    assert cached["neg"] == 1
    assert cached["total"] == 5


@pytest.mark.asyncio
async def test_thompson_sampling_atomic_updates_prevent_multi_worker_overwrite():
    worker_a = ThompsonSamplingBandit()
    worker_b = ThompsonSamplingBandit()
    task = "REASONING"
    model = f"mock-worker-{uuid.uuid4().hex[:6]}"

    # Worker A accumulates 3 positive ratings
    async with AsyncSessionLocal() as session:
        for _ in range(3):
            await worker_a.record_feedback(task, model, rating=1, db=session)

    # Worker B has an empty (un-hydrated) in-memory cache and records 2 negative + 1 positive
    assert (task, model) not in worker_b._cache
    async with AsyncSessionLocal() as session:
        await worker_b.record_feedback(task, model, rating=-1, db=session)
        await worker_b.record_feedback(task, model, rating=-1, db=session)
        await worker_b.record_feedback(task, model, rating=1, db=session)

    # Worker A (with stale cache) records 1 more positive rating
    async with AsyncSessionLocal() as session:
        await worker_a.record_feedback(task, model, rating=1, db=session)

        stats = await worker_a.get_stats(session, task_type=task)
        item = next(s for s in stats if s["model_id"] == model)
        # Default prior for 0.80 is alpha=8.0, beta=2.0
        assert item["alpha"] == pytest.approx(13.0)  # 8.0 + 3 + 1 + 1
        assert item["beta"] == pytest.approx(4.0)    # 2.0 + 2
        assert item["positive_feedback"] == 5
        assert item["negative_feedback"] == 2
        assert item["total_samples"] == 7

    # Worker A's cache was refreshed to the authoritative DB totals
    assert worker_a._cache[(task, model)]["total"] == 7
    assert worker_a._cache[(task, model)]["pos"] == 5
    assert worker_a._cache[(task, model)]["neg"] == 2


@pytest.mark.asyncio
async def test_lifespan_hydrates_global_thompson_bandit():
    task = "MATH"
    model = f"mock-lifespan-{uuid.uuid4().hex[:6]}"

    async with AsyncSessionLocal() as session:
        await thompson_bandit.record_feedback(task, model, rating=1, db=session)
        await thompson_bandit.record_feedback(task, model, rating=1, db=session)

    thompson_bandit.reset_cache()
    assert (task, model) not in thompson_bandit._cache

    async with lifespan(app):
        assert (task, model) in thompson_bandit._cache
        assert thompson_bandit._cache[(task, model)]["pos"] == 2
        assert thompson_bandit._cache[(task, model)]["total"] == 2


def test_sync_cache_entry_rejects_stale_lower_total():
    bandit = ThompsonSamplingBandit()
    key = ("CODING", "mock-fast")

    bandit._sync_cache_entry(key, alpha=13.0, beta_val=2.0, pos=5, neg=0, total=5)
    # Stale snapshot with lower total must not overwrite newer cached posterior
    bandit._sync_cache_entry(key, alpha=11.0, beta_val=2.0, pos=3, neg=0, total=3)
    assert bandit._cache[key]["total"] == 5
    assert bandit._cache[key]["alpha"] == 13.0

    # Equal or higher total is accepted
    bandit._sync_cache_entry(key, alpha=14.0, beta_val=2.0, pos=6, neg=0, total=6)
    assert bandit._cache[key]["total"] == 6
    assert bandit._cache[key]["alpha"] == 14.0


