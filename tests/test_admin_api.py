"""Tests for S3-T4 & S3-T5 Admin REST API endpoints (/api/v1/admin/*)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import AuditLog, SystemSetting, User, utc_now
from app.db.session import create_session_factory
from app.errors import JstApiError, register_exception_handlers
from app.jushuitan.token_manager import TokenInfo
from app.services.audit_service import REDACTED_VALUE, AuditService
from app.services.auth_service import hash_password


class FakeSyncService:
    """Controllable SyncService stub for testing POST /api/v1/admin/sync."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None]] = []
        self.error_to_raise: Exception | None = None
        self.result_payload: dict[str, Any] = {"orders": 42}

    async def sync_scope(
        self,
        scope: str,
        *,
        backfill_days: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append((scope, backfill_days))
        if self.error_to_raise is not None:
            raise self.error_to_raise
        return self.result_payload


class FakeTokenManager:
    """Controllable JstTokenManager stub for testing POST /api/v1/admin/jst-token/refresh."""

    def __init__(self) -> None:
        self.calls: list[bool] = []
        self.error_to_raise: Exception | None = None

    async def refresh_token(self, force: bool = False) -> TokenInfo:
        self.calls.append(force)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        now = utc_now()
        return TokenInfo(
            access_token="secret-new-access-token",
            refresh_token="secret-new-refresh-token",
            expires_at=now + timedelta(days=30, hours=1),
            updated_at=now,
        )


def _build_admin_test_app() -> tuple[
    FastAPI,
    sessionmaker[Session],
    FakeSyncService,
    FakeTokenManager,
    dict[str, User],
]:
    settings = Settings(
        app_env="dev",
        database_url="sqlite:///:memory:",
        jwt_secret_key="test-jwt-secret-key-at-least-32-bytes-long",
        mcp_api_key="isolated-mcp-key-not-a-jwt",
        default_release_label="APP_PASS",
        default_low_stock_threshold=5,
        default_supplier_overdue_hours=24,
        scheduler_enabled=False,
        dev_mock_mode=False,
    )
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)

    with session_factory() as db:
        admin = User(
            username="admin1",
            password_hash=hash_password("AdminPass123!"),
            role="admin",
            is_active=True,
            created_at=utc_now(),
        )
        operator1 = User(
            username="operator1",
            password_hash=hash_password("OperatorPass123!"),
            role="operator",
            is_active=True,
            created_at=utc_now(),
        )
        operator2 = User(
            username="operator2",
            password_hash=hash_password("Operator2Pass123!"),
            role="operator",
            is_active=True,
            created_at=utc_now(),
        )
        viewer = User(
            username="viewer1",
            password_hash=hash_password("ViewerPass123!"),
            role="viewer",
            is_active=True,
            created_at=utc_now(),
        )
        db.add_all([admin, operator1, operator2, viewer])
        db.commit()
        for user in (admin, operator1, operator2, viewer):
            db.refresh(user)
            db.expunge(user)

    fake_sync = FakeSyncService()
    fake_token_manager = FakeTokenManager()

    app = FastAPI()
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.sync_service = fake_sync
    app.state.token_manager = fake_token_manager
    register_exception_handlers(app)
    app.include_router(auth_router)
    app.include_router(admin_router)

    return (
        app,
        session_factory,
        fake_sync,
        fake_token_manager,
        {
            "admin": admin,
            "operator1": operator1,
            "operator2": operator2,
            "viewer": viewer,
        },
    )


def _login_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_admin_endpoints_require_authentication() -> None:
    app, _, _, _, users = _build_admin_test_app()
    with TestClient(app) as client:
        assert client.get("/api/v1/admin/settings").status_code == 401
        assert client.put("/api/v1/admin/settings", json={}).status_code == 401
        assert client.post("/api/v1/admin/sync", json={"scope": "orders"}).status_code == 401
        assert client.post("/api/v1/admin/jst-token/refresh").status_code == 401
        assert client.get("/api/v1/admin/audit-logs").status_code == 401
        assert client.get("/api/v1/admin/users").status_code == 401
        assert (
            client.post(
                "/api/v1/admin/users",
                json={"username": "newbie", "password": "Password123!", "role": "viewer"},
            ).status_code
            == 401
        )
        assert (
            client.patch(
                f"/api/v1/admin/users/{users['viewer'].id}",
                json={"is_active": False},
            ).status_code
            == 401
        )


def test_rbac_enforcement_and_audit_log_row_level_isolation() -> None:
    app, session_factory, _, _, users = _build_admin_test_app()
    audit_service = AuditService()

    with session_factory() as db:
        audit_service.record(
            db,
            user=users["operator1"],
            action="order.release",
            target_id="1001",
            request_payload={"remark": "op1 release"},
            result_status="success",
        )
        audit_service.record(
            db,
            user=users["operator1"],
            action="order.remark",
            target_id="1002",
            request_payload={"remark": "op1 note"},
            result_status="success",
        )
        audit_service.record(
            db,
            user=users["operator2"],
            action="order.release",
            target_id="2001",
            request_payload={"remark": "op2 release"},
            result_status="success",
        )
        audit_service.record(
            db,
            user=users["admin"],
            action="admin.settings",
            target_id="system",
            request_payload={"low_stock_threshold": 8},
            result_status="success",
        )

    with TestClient(app) as client:
        viewer_headers = _login_headers(client, "viewer1", "ViewerPass123!")
        op1_headers = _login_headers(client, "operator1", "OperatorPass123!")
        admin_headers = _login_headers(client, "admin1", "AdminPass123!")

        # Viewer is rejected with 403 on all admin endpoints including /audit-logs.
        assert client.get("/api/v1/admin/settings", headers=viewer_headers).status_code == 403
        assert (
            client.put(
                "/api/v1/admin/settings",
                json={"low_stock_threshold": 10},
                headers=viewer_headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/admin/sync",
                json={"scope": "orders"},
                headers=viewer_headers,
            ).status_code
            == 403
        )
        assert (
            client.post("/api/v1/admin/jst-token/refresh", headers=viewer_headers).status_code
            == 403
        )
        assert client.get("/api/v1/admin/audit-logs", headers=viewer_headers).status_code == 403
        assert client.get("/api/v1/admin/users", headers=viewer_headers).status_code == 403
        assert (
            client.post(
                "/api/v1/admin/users",
                json={"username": "u_v", "password": "Password123!", "role": "viewer"},
                headers=viewer_headers,
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/admin/users/{users['viewer'].id}",
                json={"is_active": False},
                headers=viewer_headers,
            ).status_code
            == 403
        )

        # Operator is rejected with 403 on all admin-only endpoints.
        for resp in (
            client.get("/api/v1/admin/settings", headers=op1_headers),
            client.put(
                "/api/v1/admin/settings",
                json={"low_stock_threshold": 10},
                headers=op1_headers,
            ),
            client.post("/api/v1/admin/sync", json={"scope": "orders"}, headers=op1_headers),
            client.post("/api/v1/admin/jst-token/refresh", headers=op1_headers),
            client.get("/api/v1/admin/users", headers=op1_headers),
            client.post(
                "/api/v1/admin/users",
                json={"username": "u_op", "password": "Password123!", "role": "viewer"},
                headers=op1_headers,
            ),
            client.patch(
                f"/api/v1/admin/users/{users['viewer'].id}",
                json={"is_active": False},
                headers=op1_headers,
            ),
        ):
            assert resp.status_code == 403
            assert resp.json()["code"] == "FORBIDDEN"

        # Operator CAN access /audit-logs and sees ONLY own records.
        op_logs_resp = client.get("/api/v1/admin/audit-logs", headers=op1_headers)
        assert op_logs_resp.status_code == 200
        op_logs = op_logs_resp.json()
        assert op_logs["total"] == 2
        assert op_logs["has_more"] is False
        assert {item["username"] for item in op_logs["items"]} == {"operator1"}
        assert {item["target_id"] for item in op_logs["items"]} == {"1001", "1002"}

        # Operator filtering by action/target_id still stays isolated to own records.
        op_filtered = client.get(
            "/api/v1/admin/audit-logs",
            params={"action": "order.release"},
            headers=op1_headers,
        )
        assert op_filtered.status_code == 200
        assert op_filtered.json()["total"] == 1
        assert op_filtered.json()["items"][0]["target_id"] == "1001"
        assert op_filtered.json()["items"][0]["request_payload"] == {"remark": "op1 release"}

        # Admin sees everyone's audit logs with pagination and filtering.
        admin_page1 = client.get(
            "/api/v1/admin/audit-logs",
            params={"page": 1, "page_size": 2},
            headers=admin_headers,
        )
        assert admin_page1.status_code == 200
        p1 = admin_page1.json()
        assert p1["total"] == 4
        assert len(p1["items"]) == 2
        assert p1["has_more"] is True

        admin_all = client.get("/api/v1/admin/audit-logs", headers=admin_headers)
        assert admin_all.status_code == 200
        assert {item["username"] for item in admin_all.json()["items"]} == {
            "admin1",
            "operator1",
            "operator2",
        }


def test_get_and_put_settings_updates_db_and_writes_audit_log() -> None:
    app, session_factory, _, _, _ = _build_admin_test_app()
    with TestClient(app) as client:
        admin_headers = _login_headers(client, "admin1", "AdminPass123!")

        r_get = client.get("/api/v1/admin/settings", headers=admin_headers)
        assert r_get.status_code == 200
        assert r_get.json() == {
            "release_label": "APP_PASS",
            "low_stock_threshold": 5,
            "supplier_overdue_hours": 24,
        }

        r_put = client.put(
            "/api/v1/admin/settings",
            json={
                "release_label": "DRP_APPROVED",
                "low_stock_threshold": 12,
                "supplier_overdue_hours": 36,
            },
            headers=admin_headers,
        )
        assert r_put.status_code == 200
        assert r_put.json() == {
            "release_label": "DRP_APPROVED",
            "low_stock_threshold": 12,
            "supplier_overdue_hours": 36,
        }

        r_get_after = client.get("/api/v1/admin/settings", headers=admin_headers)
        assert r_get_after.status_code == 200
        assert r_get_after.json() == r_put.json()

    with session_factory() as db:
        rows = {row.key: row.value for row in db.scalars(select(SystemSetting)).all()}
        assert rows["release_label"] == "DRP_APPROVED"
        assert rows["low_stock_threshold"] == "12"
        assert rows["supplier_overdue_hours"] == "36"

        logs = list(db.scalars(select(AuditLog).where(AuditLog.action == "admin.settings")).all())
        assert len(logs) == 1
        assert logs[0].target_id == "system"
        assert logs[0].result_status == "success"
        assert AuditService.parse_payload(logs[0].request_payload) == {
            "release_label": "DRP_APPROVED",
            "low_stock_threshold": 12,
            "supplier_overdue_hours": 36,
        }


def test_manual_sync_success_and_failure_audit_logs() -> None:
    app, session_factory, fake_sync, _, _ = _build_admin_test_app()
    with TestClient(app) as client:
        admin_headers = _login_headers(client, "admin1", "AdminPass123!")

        # Success with scope + backfill_days
        fake_sync.result_payload = {"orders": 17}
        r_ok = client.post(
            "/api/v1/admin/sync",
            json={"scope": "orders", "backfill_days": 7},
            headers=admin_headers,
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["scope"] == "orders"
        assert body["result"] == {"orders": 17}
        assert body["synced_at"].endswith("+08:00")
        assert fake_sync.calls[-1] == ("orders", 7)

        # Success with scope="all" and no backfill_days
        fake_sync.result_payload = {
            "archives": {"shops": 2},
            "skus": 5,
            "inventory": 5,
            "orders": 3,
        }
        r_all = client.post(
            "/api/v1/admin/sync",
            json={"scope": "all"},
            headers=admin_headers,
        )
        assert r_all.status_code == 200
        assert fake_sync.calls[-1] == ("all", None)

        # Failure raises upstream error and records failed audit log
        fake_sync.error_to_raise = JstApiError("聚水潭同步超时")
        r_fail = client.post(
            "/api/v1/admin/sync",
            json={"scope": "inventory", "backfill_days": 3},
            headers=admin_headers,
        )
        assert r_fail.status_code == 502
        assert r_fail.json()["code"] == "JST_API_ERROR"
        assert r_fail.json()["message"] == "聚水潭同步超时"

    with session_factory() as db:
        logs = list(
            db.scalars(
                select(AuditLog).where(AuditLog.action == "admin.sync").order_by(AuditLog.id.asc())
            ).all()
        )
        assert len(logs) == 3
        assert logs[0].target_id == "orders"
        assert logs[0].result_status == "success"
        assert AuditService.parse_payload(logs[0].request_payload) == {
            "scope": "orders",
            "backfill_days": 7,
        }
        assert logs[1].target_id == "all"
        assert logs[1].result_status == "success"
        assert logs[2].target_id == "inventory"
        assert logs[2].result_status == "failed"
        assert logs[2].error_message == "聚水潭同步超时"


def test_manual_jst_token_refresh_success_and_failure_audit_logs() -> None:
    app, session_factory, _, fake_token_manager, _ = _build_admin_test_app()
    with TestClient(app) as client:
        admin_headers = _login_headers(client, "admin1", "AdminPass123!")

        r_ok = client.post("/api/v1/admin/jst-token/refresh", headers=admin_headers)
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["remaining_days"] == 30
        assert body["expires_at"].endswith("+08:00")
        assert body["updated_at"].endswith("+08:00")
        assert "access_token" not in body
        assert "refresh_token" not in body
        assert fake_token_manager.calls == [True]

        fake_token_manager.error_to_raise = JstApiError("refresh_token 已过期")
        r_fail = client.post("/api/v1/admin/jst-token/refresh", headers=admin_headers)
        assert r_fail.status_code == 502
        assert r_fail.json()["code"] == "JST_API_ERROR"
        assert r_fail.json()["message"] == "refresh_token 已过期"

    with session_factory() as db:
        logs = list(
            db.scalars(
                select(AuditLog)
                .where(AuditLog.action == "admin.token_refresh")
                .order_by(AuditLog.id.asc())
            ).all()
        )
        assert len(logs) == 2
        assert logs[0].target_id == "jst_token_state"
        assert logs[0].result_status == "success"
        assert "secret-new-access-token" not in logs[0].request_payload
        assert logs[1].target_id == "jst_token_state"
        assert logs[1].result_status == "failed"
        assert logs[1].error_message == "refresh_token 已过期"


def test_users_crud_duplicate_redaction_and_last_active_admin_protection() -> None:
    app, session_factory, _, _, users = _build_admin_test_app()
    # Add an inactive admin to ensure inactive admins do NOT satisfy last-active-admin protection.
    with session_factory() as db:
        db.add(
            User(
                username="inactive_admin",
                password_hash=hash_password("InactiveAdmin123!"),
                role="admin",
                is_active=False,
                created_at=utc_now(),
            )
        )
        db.commit()

    with TestClient(app) as client:
        admin_headers = _login_headers(client, "admin1", "AdminPass123!")

        # List users ordered by id ASC
        r_list = client.get("/api/v1/admin/users", headers=admin_headers)
        assert r_list.status_code == 200
        listed = r_list.json()
        assert [u["id"] for u in listed] == sorted(u["id"] for u in listed)
        assert all("password_hash" not in u for u in listed)

        # Create user -> 201 and can authenticate
        raw_secret_pw = "NewOperatorSecret99!"
        r_create = client.post(
            "/api/v1/admin/users",
            json={"username": "ops_new", "password": raw_secret_pw, "role": "operator"},
            headers=admin_headers,
        )
        assert r_create.status_code == 201
        created = r_create.json()
        assert created["username"] == "ops_new"
        assert created["role"] == "operator"
        assert created["is_active"] is True
        assert created["created_at"].endswith("+08:00")
        assert _login_headers(client, "ops_new", raw_secret_pw)

        # Duplicate username -> 409 INVALID_STATE
        r_dup = client.post(
            "/api/v1/admin/users",
            json={"username": "ops_new", "password": "AnotherPassword123!", "role": "viewer"},
            headers=admin_headers,
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["code"] == "INVALID_STATE"
        assert r_dup.json()["message"] == "用户名已存在"

        # PATCH missing user -> 404 NOT_FOUND
        r_missing = client.patch(
            "/api/v1/admin/users/999999",
            json={"is_active": False},
            headers=admin_headers,
        )
        assert r_missing.status_code == 404
        assert r_missing.json()["code"] == "NOT_FOUND"

        # Last active admin protection: cannot disable or demote the only active admin
        admin1_id = users["admin"].id
        r_disable_last = client.patch(
            f"/api/v1/admin/users/{admin1_id}",
            json={"is_active": False},
            headers=admin_headers,
        )
        assert r_disable_last.status_code == 409
        assert r_disable_last.json()["code"] == "INVALID_STATE"
        assert r_disable_last.json()["message"] == "系统至少需要保留一名启用状态的管理员"

        r_demote_last = client.patch(
            f"/api/v1/admin/users/{admin1_id}",
            json={"role": "operator"},
            headers=admin_headers,
        )
        assert r_demote_last.status_code == 409
        assert r_demote_last.json()["code"] == "INVALID_STATE"
        assert r_demote_last.json()["message"] == "系统至少需要保留一名启用状态的管理员"

        # Resetting password on a regular user works and redacts password in audit log
        new_ops_pw = "RotatedOpsSecret88!"
        r_reset_pw = client.patch(
            f"/api/v1/admin/users/{created['id']}",
            json={"role": "viewer", "password": new_ops_pw},
            headers=admin_headers,
        )
        assert r_reset_pw.status_code == 200
        assert r_reset_pw.json()["role"] == "viewer"
        assert _login_headers(client, "ops_new", new_ops_pw)

        # Create a second active admin -> now demoting/disabling admin1 succeeds
        r_admin2 = client.post(
            "/api/v1/admin/users",
            json={"username": "admin2", "password": "Admin2Password123!", "role": "admin"},
            headers=admin_headers,
        )
        assert r_admin2.status_code == 201
        admin2_id = r_admin2.json()["id"]
        admin2_headers = _login_headers(client, "admin2", "Admin2Password123!")

        r_demote_ok = client.patch(
            f"/api/v1/admin/users/{admin1_id}",
            json={"role": "operator", "is_active": False},
            headers=admin2_headers,
        )
        assert r_demote_ok.status_code == 200
        assert r_demote_ok.json()["role"] == "operator"
        assert r_demote_ok.json()["is_active"] is False

        # Now admin2 is the sole active admin and cannot be disabled
        r_disable_admin2 = client.patch(
            f"/api/v1/admin/users/{admin2_id}",
            json={"is_active": False},
            headers=admin2_headers,
        )
        assert r_disable_admin2.status_code == 409
        assert r_disable_admin2.json()["code"] == "INVALID_STATE"

    with session_factory() as db:
        create_logs = list(
            db.scalars(
                select(AuditLog)
                .where(AuditLog.action == "admin.user_create")
                .order_by(AuditLog.id.asc())
            ).all()
        )
        assert len(create_logs) == 2
        assert create_logs[0].target_id == str(created["id"])
        assert raw_secret_pw not in create_logs[0].request_payload
        assert AuditService.parse_payload(create_logs[0].request_payload) == {
            "username": "ops_new",
            "role": "operator",
            "password": REDACTED_VALUE,
        }

        update_logs = list(
            db.scalars(
                select(AuditLog)
                .where(AuditLog.action == "admin.user_update")
                .order_by(AuditLog.id.asc())
            ).all()
        )
        assert len(update_logs) == 2
        assert new_ops_pw not in update_logs[0].request_payload
        assert AuditService.parse_payload(update_logs[0].request_payload) == {
            "role": "viewer",
            "password": REDACTED_VALUE,
        }
        assert update_logs[1].target_id == str(admin1_id)
        assert AuditService.parse_payload(update_logs[1].request_payload) == {
            "role": "operator",
            "is_active": False,
        }
