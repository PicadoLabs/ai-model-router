import uuid
import pytest
from httpx import AsyncClient, ASGITransport
from main import app
from app.storage.database import init_db, AsyncSessionLocal
from app.storage.models import ApiKeyRecord, WorkspaceRecord
from app.auth.security import generate_api_key
from app.config.settings import get_settings

settings = get_settings()


@pytest.fixture(autouse=True)
async def setup_database():
    await init_db()


@pytest.fixture
def enforce_auth():
    original = settings.AUTH_REQUIRED
    settings.AUTH_REQUIRED = True
    try:
        yield
    finally:
        settings.AUTH_REQUIRED = original


async def _seed_workspace_and_key(
    workspace_id: str,
    key_name: str,
    *,
    is_admin: bool = False,
):
    raw_key, key_hash, key_prefix = generate_api_key()
    key_id = f"key_{uuid.uuid4().hex[:8]}"
    async with AsyncSessionLocal() as session:
        if workspace_id != "default":
            session.add(
                WorkspaceRecord(
                    id=workspace_id,
                    name=f"Workspace {workspace_id}",
                    is_active=True,
                )
            )
            await session.flush()
        session.add(
            ApiKeyRecord(
                id=key_id,
                key_hash=key_hash,
                key_prefix=key_prefix,
                name=key_name,
                workspace_id=workspace_id,
                is_admin=is_admin,
                is_active=True,
            )
        )
        await session.commit()
    return key_id, raw_key


@pytest.mark.asyncio
async def test_admin_endpoints_reject_unauthenticated_when_auth_required(enforce_auth):
    transport = ASGITransport(app=app)
    rule_payload = {
        "name": "Test Rule",
        "condition_field": "task_type",
        "condition_operator": "==",
        "condition_value": "CODING",
        "action_type": "FORCE_TIER",
        "action_target": "POWER",
    }
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # API keys
        assert (await client.get("/api/keys")).status_code == 401
        assert (await client.post("/api/keys", json={"name": "unauth"})).status_code == 401
        assert (await client.delete("/api/keys/key_nonexistent")).status_code == 401

        # Workspaces
        assert (await client.get("/api/workspaces")).status_code == 401
        assert (await client.post("/api/workspaces", json={"name": "unauth"})).status_code == 401
        assert (await client.get("/api/workspaces/default")).status_code == 401
        assert (await client.put("/api/workspaces/default", json={"name": "hacked"})).status_code == 401

        # Routing rules
        assert (await client.get("/api/rules")).status_code == 401
        assert (await client.post("/api/rules", json=rule_payload)).status_code == 401
        assert (await client.put("/api/rules/rule-code-reasoning", json=rule_payload)).status_code == 401
        assert (await client.delete("/api/rules/rule-code-reasoning")).status_code == 401


@pytest.mark.asyncio
async def test_tenant_isolation_on_keys_workspaces_and_rules(enforce_auth):
    ws_a = f"ws_a_{uuid.uuid4().hex[:6]}"
    ws_b = f"ws_b_{uuid.uuid4().hex[:6]}"
    key_a_id, key_a = await _seed_workspace_and_key(ws_a, "Tenant A Key")
    key_b_id, _key_b = await _seed_workspace_and_key(ws_b, "Tenant B Key")

    headers_a = {"X-API-Key": key_a}
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Tenant A listing keys only sees Tenant A keys (never Tenant B)
        res_list = await client.get("/api/keys", headers=headers_a)
        assert res_list.status_code == 200
        listed = res_list.json()
        assert len(listed) >= 1
        assert all(k["workspace_id"] == ws_a for k in listed)
        assert not any(k["id"] == key_b_id for k in listed)

        # 2. Tenant A explicitly querying Tenant B's keys is forbidden
        res_cross_list = await client.get(f"/api/keys?workspace_id={ws_b}", headers=headers_a)
        assert res_cross_list.status_code == 403

        # 3. Tenant A cannot create a key in Tenant B or default workspace
        assert (
            await client.post("/api/keys", json={"name": "cross", "workspace_id": ws_b}, headers=headers_a)
        ).status_code == 403
        assert (
            await client.post("/api/keys", json={"name": "master", "workspace_id": "default"}, headers=headers_a)
        ).status_code == 403

        # 4. Non-admin tenant cannot mint new keys or revoke keys (admin-only to prevent rate-limit bypass)
        res_own_create = await client.post("/api/keys", json={"name": "own-key"}, headers=headers_a)
        assert res_own_create.status_code == 403

        res_own_revoke = await client.delete(f"/api/keys/{key_a_id}", headers=headers_a)
        assert res_own_revoke.status_code == 403

        # 5. Tenant A cannot revoke Tenant B's key
        res_cross_revoke = await client.delete(f"/api/keys/{key_b_id}", headers=headers_a)
        assert res_cross_revoke.status_code == 403

        # 6. Tenant A only sees its own workspace and cannot inspect/create/modify other workspaces
        res_ws_list = await client.get("/api/workspaces", headers=headers_a)
        assert res_ws_list.status_code == 200
        assert [w["id"] for w in res_ws_list.json()] == [ws_a]

        assert (await client.get(f"/api/workspaces/{ws_a}", headers=headers_a)).status_code == 200
        assert (await client.get(f"/api/workspaces/{ws_b}", headers=headers_a)).status_code == 403
        assert (await client.post("/api/workspaces", json={"name": "Unauthorized WS"}, headers=headers_a)).status_code == 403
        assert (await client.put(f"/api/workspaces/{ws_b}", json={"is_active": False}, headers=headers_a)).status_code == 403

        # 7. Tenant A can read rules, but cannot create/update/delete global routing rules
        assert (await client.get("/api/rules", headers=headers_a)).status_code == 200
        rule_payload = {
            "name": "Unauthorized Rule",
            "condition_field": "task_type",
            "condition_operator": "==",
            "condition_value": "CODING",
            "action_type": "FORCE_TIER",
            "action_target": "FAST",
        }
        assert (await client.post("/api/rules", json=rule_payload, headers=headers_a)).status_code == 403
        assert (await client.put("/api/rules/rule-code-reasoning", json=rule_payload, headers=headers_a)).status_code == 403
        assert (await client.delete("/api/rules/rule-code-reasoning", headers=headers_a)).status_code == 403


@pytest.mark.asyncio
async def test_default_workspace_non_admin_key_has_no_admin_privileges(enforce_auth):
    _key_id, default_app_key = await _seed_workspace_and_key(
        "default", "Default Workspace App Key", is_admin=False
    )
    headers = {"X-API-Key": default_app_key}
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Non-admin key in 'default' workspace must NOT get admin privileges (CWE-269)
        assert (await client.post("/api/keys", json={"name": "escalated"}, headers=headers)).status_code == 403
        assert (await client.post("/api/workspaces", json={"name": "unauth-ws"}, headers=headers)).status_code == 403
        assert (
            await client.post(
                "/api/rules",
                json={
                    "name": "Unauthorized",
                    "condition_field": "task_type",
                    "condition_operator": "==",
                    "condition_value": "CODING",
                    "action_type": "FORCE_TIER",
                    "action_target": "FAST",
                },
                headers=headers,
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_admin_key_has_full_management_access_and_defaults_new_keys_non_admin(enforce_auth):
    _admin_key_id, admin_key = await _seed_workspace_and_key(
        "default", "Admin Master Key", is_admin=True
    )
    headers = {"Authorization": f"Bearer {admin_key}"}
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Workspace CRUD
        ws_id = f"ws_adm_{uuid.uuid4().hex[:6]}"
        res_ws = await client.post("/api/workspaces", json={"id": ws_id, "name": "Admin Created"}, headers=headers)
        assert res_ws.status_code == 200
        assert (await client.put(f"/api/workspaces/{ws_id}", json={"rate_limit_rpm": 240}, headers=headers)).status_code == 200

        # API Key CRUD across workspaces; omitting is_admin creates a non-admin key by default
        res_app_key = await client.post("/api/keys", json={"name": "Default App Key"}, headers=headers)
        assert res_app_key.status_code == 200
        assert res_app_key.json()["is_admin"] is False
        app_key_raw = res_app_key.json()["key"]
        assert (
            await client.post("/api/workspaces", json={"name": "should-fail"}, headers={"X-API-Key": app_key_raw})
        ).status_code == 403

        res_key = await client.post("/api/keys", json={"name": "Managed Key", "workspace_id": ws_id}, headers=headers)
        assert res_key.status_code == 200
        managed_key_id = res_key.json()["id"]
        assert (await client.get(f"/api/keys?workspace_id={ws_id}", headers=headers)).status_code == 200
        assert (await client.delete(f"/api/keys/{managed_key_id}", headers=headers)).status_code == 200

        # Routing Rule CRUD
        rule_id = f"rule-{uuid.uuid4().hex[:6]}"
        rule_payload = {
            "id": rule_id,
            "name": "Admin Rule",
            "condition_field": "task_type",
            "condition_operator": "==",
            "condition_value": "CODING",
            "action_type": "FORCE_TIER",
            "action_target": "POWER",
        }
        assert (await client.post("/api/rules", json=rule_payload, headers=headers)).status_code == 200
        rule_payload["priority"] = 20
        assert (await client.put(f"/api/rules/{rule_id}", json=rule_payload, headers=headers)).status_code == 200
        assert (await client.delete(f"/api/rules/{rule_id}", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_non_admin_cannot_override_or_disable_key_rate_limits(enforce_auth):
    ws_id = f"ws_rl_{uuid.uuid4().hex[:6]}"
    _key_id, tenant_key = await _seed_workspace_and_key(ws_id, "Tenant Key")
    headers = {"X-API-Key": tenant_key}
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Negative / zero rate limits are rejected by schema validation (422)
        res_neg = await client.post(
            "/api/keys",
            json={"name": "neg-rpm", "rate_limit_rpm": -1},
            headers=headers,
        )
        assert res_neg.status_code == 422

        res_zero = await client.post(
            "/api/keys",
            json={"name": "zero-rpm", "rate_limit_rpm": 0},
            headers=headers,
        )
        assert res_zero.status_code == 422

        # Non-admin caller cannot override per-key RPM/TPM above (or independent of) workspace cap
        res_override = await client.post(
            "/api/keys",
            json={"name": "high-rpm", "rate_limit_rpm": 999999},
            headers=headers,
        )
        assert res_override.status_code == 403


@pytest.mark.asyncio
async def test_seeded_dev_key_is_disabled_when_auth_required():
    from sqlalchemy import select
    from app.auth.security import hash_api_key

    orig_auth = settings.AUTH_REQUIRED
    orig_env = settings.APP_ENV
    dev_raw_key = "mr_live_dev_master_key_12345"
    try:
        # Explicitly guarantee an active seeded dev key exists in DB
        async with AsyncSessionLocal() as session:
            existing = (
                await session.execute(select(ApiKeyRecord).filter_by(id="key_dev_default"))
            ).scalar_one_or_none()
            if existing:
                existing.is_active = True
            else:
                session.add(
                    ApiKeyRecord(
                        id="key_dev_default",
                        key_hash=hash_api_key(dev_raw_key),
                        key_prefix="mr_live_dev_...",
                        name="Default Development Key",
                        workspace_id="default",
                        is_active=True,
                    )
                )
            await session.commit()

        # Switch to AUTH_REQUIRED=True and run startup init_db()
        settings.AUTH_REQUIRED = True
        await init_db()

        # 1. Verify init_db() explicitly deactivated key_dev_default in the database
        async with AsyncSessionLocal() as session:
            dev_rec = (
                await session.execute(select(ApiKeyRecord).filter_by(id="key_dev_default"))
            ).scalar_one_or_none()
            assert dev_rec is not None
            assert dev_rec.is_active is False

        # 2. Verify HTTP authentication also rejects the dev key with 401
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/api/keys", headers={"X-API-Key": dev_raw_key})
            assert res.status_code == 401
    finally:
        settings.AUTH_REQUIRED = orig_auth
        settings.APP_ENV = orig_env


def test_cli_create_admin_key_bootstraps_first_admin(enforce_auth):
    import json
    from typer.testing import CliRunner
    from app.cli.main import app as cli_app

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["create-admin-key", "--name", "Bootstrap CLI Admin", "--workspace", "default", "--json"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["workspace_id"] == "default"
    assert data["is_admin"] is True
    assert data["key"].startswith("mr_live_")

