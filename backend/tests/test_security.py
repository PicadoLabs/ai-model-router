from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from app.auth import security


def _make_db(api_key, workspace=None):
    if workspace is None:
        workspace = SimpleNamespace(
            is_active=True,
            rate_limit_rpm=120,
            rate_limit_tpm=200000,
        )
    results = [
        SimpleNamespace(scalar_one_or_none=lambda: api_key),
        SimpleNamespace(scalar_one_or_none=lambda: workspace),
    ]
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=results),
        commit=AsyncMock(),
    )
    return db


@pytest.mark.asyncio
async def test_last_used_at_none_commits_once(monkeypatch):
    now = datetime(2026, 12, 21, 14, 30, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        security.datetime,
        "datetime",
        SimpleNamespace(now=lambda tz=None: now),
    )

    api_key = SimpleNamespace(
        id="k1",
        workspace_id="default",
        name="test",
        key_prefix="mr_live_1234",
        is_active=True,
        expires_at=None,
        last_used_at=None,
        rate_limit_rpm=None,
        rate_limit_tpm=None,
    )
    db = _make_db(api_key)

    ctx = await security.get_auth_context(x_api_key="mr_live_secret", db=db)
    assert ctx.is_authenticated is True
    assert api_key.last_used_at == now
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_last_used_at_within_window_skips_commit(monkeypatch):
    now = datetime(2026, 12, 21, 14, 30, 0, tzinfo=timezone.utc)
    recent = now - timedelta(seconds=120)
    monkeypatch.setattr(
        security.datetime,
        "datetime",
        SimpleNamespace(now=lambda tz=None: now),
    )

    api_key = SimpleNamespace(
        id="k1",
        workspace_id="default",
        name="test",
        key_prefix="mr_live_1234",
        is_active=True,
        expires_at=None,
        last_used_at=recent,
        rate_limit_rpm=None,
        rate_limit_tpm=None,
    )
    db = _make_db(api_key)

    await security.get_auth_context(x_api_key="mr_live_secret", db=db)
    assert api_key.last_used_at == recent
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_last_used_at_stale_offset_commits(monkeypatch):
    now = datetime(2026, 12, 21, 14, 30, 0, tzinfo=timezone.utc)
    ist = timezone(timedelta(hours=5, minutes=30))
    ist_stale = (now - timedelta(seconds=600)).astimezone(ist)
    monkeypatch.setattr(
        security.datetime,
        "datetime",
        SimpleNamespace(now=lambda tz=None: now),
    )

    api_key = SimpleNamespace(
        id="k1",
        workspace_id="default",
        name="test",
        key_prefix="mr_live_1234",
        is_active=True,
        expires_at=None,
        last_used_at=ist_stale,
        rate_limit_rpm=None,
        rate_limit_tpm=None,
    )
    db = _make_db(api_key)

    await security.get_auth_context(x_api_key="mr_live_secret", db=db)
    assert api_key.last_used_at == now
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_last_used_at_stale_naive_commits(monkeypatch):
    now = datetime(2026, 12, 21, 14, 30, 0, tzinfo=timezone.utc)
    naive_stale = (now - timedelta(seconds=301)).replace(tzinfo=None)
    monkeypatch.setattr(
        security.datetime,
        "datetime",
        SimpleNamespace(now=lambda tz=None: now),
    )

    api_key = SimpleNamespace(
        id="k1",
        workspace_id="default",
        name="test",
        key_prefix="mr_live_1234",
        is_active=True,
        expires_at=None,
        last_used_at=naive_stale,
        rate_limit_rpm=None,
        rate_limit_tpm=None,
    )
    db = _make_db(api_key)

    await security.get_auth_context(x_api_key="mr_live_secret", db=db)
    assert api_key.last_used_at == now
    db.commit.assert_awaited_once()
    