import random
import datetime
from typing import Dict, Tuple, List, Optional
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update

from app.storage.models import ModelRewardPosteriorRecord
from app.config.settings import get_settings

settings = get_settings()


class ThompsonSamplingBandit:
    """
    Bayesian Thompson Sampling (Beta-Bernoulli Multi-Armed Bandit)
    for dynamic, feedback-driven model quality optimization per task type.
    """

    def __init__(self):
        # In-memory cache for sub-millisecond route sampling
        # Key: (task_type, model_id) -> {"alpha": float, "beta": float, "pos": int, "neg": int, "total": int}
        self._cache: Dict[Tuple[str, str], Dict[str, float]] = {}

    def _sync_cache_entry(
        self,
        key: Tuple[str, str],
        alpha: float,
        beta_val: float,
        pos: int,
        neg: int,
        total: int,
    ) -> Dict[str, float]:
        values = {
            "alpha": float(alpha),
            "beta": float(beta_val),
            "pos": int(pos),
            "neg": int(neg),
            "total": int(total),
        }
        if key in self._cache:
            # Reject stale snapshots with a lower sample count so overlapping
            # concurrent feedback requests never regress the in-memory posterior.
            if int(total) < int(self._cache[key].get("total", 0)):
                return self._cache[key]
            self._cache[key].update(values)
        else:
            self._cache[key] = values
        return self._cache[key]

    async def hydrate(self, db: AsyncSession) -> int:
        """
        Loads persisted Bayesian posteriors from the database into the in-memory cache.
        Called during application startup to prevent cold-start loss of accumulated learning.
        """
        res = await db.execute(select(ModelRewardPosteriorRecord))
        records = res.scalars().all()
        for r in records:
            key = (r.task_type.upper(), r.model_id.lower())
            self._sync_cache_entry(
                key=key,
                alpha=r.alpha,
                beta_val=r.beta_param,
                pos=r.positive_feedback,
                neg=r.negative_feedback,
                total=r.total_samples,
            )
        return len(records)

    def _get_or_init_prior(self, task_type: str, model_id: str, base_quality: float) -> Dict[str, float]:
        key = (task_type.upper(), model_id.lower())
        if key not in self._cache:
            # Scaled informative Bayesian prior based on model's initial benchmark quality
            alpha = max(1.0, base_quality * 10.0)
            beta_val = max(1.0, (1.0 - base_quality) * 10.0)
            self._cache[key] = {
                "alpha": alpha,
                "beta": beta_val,
                "pos": 0,
                "neg": 0,
                "total": 0,
            }
        return self._cache[key]

    def sample_quality(
        self,
        task_type: str,
        model_id: str,
        base_quality: float,
        exploration_rate: Optional[float] = None,
    ) -> float:
        """
        Samples a dynamic quality reward from Beta(alpha, beta) posterior distribution.
        Blends with base quality score according to the exploration rate.
        """
        if not settings.RL_ROUTING_ENABLED:
            return base_quality

        exp_rate = exploration_rate if exploration_rate is not None else settings.RL_EXPLORATION_RATE
        if exp_rate <= 0.0:
            return base_quality

        prior = self._get_or_init_prior(task_type, model_id, base_quality)
        alpha = prior["alpha"]
        beta_val = prior["beta"]

        # Sample from Beta distribution
        try:
            sampled_theta = random.betavariate(alpha, beta_val)
        except Exception:
            sampled_theta = base_quality

        # Blended dynamic score: exploitation baseline + exploration sample
        effective_quality = ((1.0 - exp_rate) * base_quality) + (exp_rate * sampled_theta)
        return min(1.0, max(0.05, effective_quality))

    async def record_feedback(
        self,
        task_type: str,
        model_id: str,
        rating: int,
        db: AsyncSession,
    ):
        """
        Atomically updates Beta posterior parameters based on user rating (+1 or -1)
        in the database and synchronizes the in-memory cache with the committed state.
        """
        task_upper = task_type.upper()
        model_lower = model_id.lower()
        key = (task_upper, model_lower)
        record_id = f"mrp_{task_upper}_{model_lower}"

        is_positive = rating > 0
        alpha_delta = 1.0 if is_positive else 0.0
        beta_delta = 0.0 if is_positive else 1.0
        pos_delta = 1 if is_positive else 0
        neg_delta = 0 if is_positive else 1
        now_utc = datetime.datetime.now(datetime.timezone.utc)

        update_stmt = (
            update(ModelRewardPosteriorRecord)
            .where(ModelRewardPosteriorRecord.id == record_id)
            .values(
                alpha=ModelRewardPosteriorRecord.alpha + alpha_delta,
                beta_param=ModelRewardPosteriorRecord.beta_param + beta_delta,
                positive_feedback=ModelRewardPosteriorRecord.positive_feedback + pos_delta,
                negative_feedback=ModelRewardPosteriorRecord.negative_feedback + neg_delta,
                total_samples=ModelRewardPosteriorRecord.total_samples + 1,
                updated_at=now_utc,
            )
        )

        # 1. Try atomic SQL UPDATE first to avoid overwriting concurrent or prior DB state
        result = await db.execute(update_stmt)

        if result.rowcount == 0:
            # No persisted row yet — initialize from in-memory prior (if present) or default 0.80
            prior = self._get_or_init_prior(task_type, model_id, 0.80)
            rec = ModelRewardPosteriorRecord(
                id=record_id,
                task_type=task_upper,
                model_id=model_lower,
                alpha=prior["alpha"] + alpha_delta,
                beta_param=prior["beta"] + beta_delta,
                positive_feedback=pos_delta,
                negative_feedback=neg_delta,
                total_samples=1,
                updated_at=now_utc,
            )
            db.add(rec)
            try:
                await db.commit()
            except IntegrityError:
                # Another worker inserted the row concurrently; retry the atomic UPDATE
                await db.rollback()
                await db.execute(update_stmt)
                await db.commit()
        else:
            await db.commit()

        # 2. Refresh in-memory cache from authoritative DB state
        # Use populate_existing so SQLAlchemy overwrites any identity-map cached
        # attributes with the latest committed row values (e.g. concurrent increments).
        res = await db.execute(
            select(ModelRewardPosteriorRecord)
            .filter_by(id=record_id)
            .execution_options(populate_existing=True)
        )
        persisted = res.scalar_one_or_none()
        if persisted:
            self._sync_cache_entry(
                key=key,
                alpha=persisted.alpha,
                beta_val=persisted.beta_param,
                pos=persisted.positive_feedback,
                neg=persisted.negative_feedback,
                total=persisted.total_samples,
            )

    async def get_stats(self, db: AsyncSession, task_type: Optional[str] = None) -> List[Dict]:
        """
        Fetches posterior reward distributions and empirical win rates.
        """
        query = select(ModelRewardPosteriorRecord)
        if task_type:
            query = query.filter_by(task_type=task_type.upper())
        res = await db.execute(query)
        records = res.scalars().all()

        stats = []
        for r in records:
            posterior_mean = r.alpha / (r.alpha + r.beta_param)
            win_rate = (r.positive_feedback / r.total_samples) if r.total_samples > 0 else posterior_mean
            stats.append({
                "id": r.id,
                "task_type": r.task_type,
                "model_id": r.model_id,
                "alpha": round(r.alpha, 2),
                "beta": round(r.beta_param, 2),
                "posterior_mean": round(posterior_mean, 4),
                "win_rate": round(win_rate, 4),
                "positive_feedback": r.positive_feedback,
                "negative_feedback": r.negative_feedback,
                "total_samples": r.total_samples,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            })
        return stats

    def reset_cache(self):
        """Clears in-memory cache (for testing)."""
        self._cache.clear()


thompson_bandit = ThompsonSamplingBandit()
