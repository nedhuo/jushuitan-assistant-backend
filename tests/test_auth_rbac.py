"""Tests for Stage 2 JWT authentication, Argon2id hashing, RBAC, and MCP/JWT isolation."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import User, utc_now
from app.db.session import create_session_factory
from app.dev_seed import seed_dev_data
from app.main import create_app
from app.services.auth_service import bootstrap_admin_if_empty, hash_password


def _make_app_and_users():
    settings = Settings(
        app_env="dev",
        database_url="sqlite:///:memory:",
        jwt_secret_key="test-jwt-secret-key-at-least-32-bytes-long",
        mcp_api_key="isolated-mcp-key-not-a-jwt",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPassword123!",
        scheduler_enabled=False,
        dev_mock_mode=False,
    )
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        seed_dev_data(db, settings)
        bootstrap_admin_if_empty(db, settings)
        db.add_all(
            [
                User(
                    username="viewer1",
                    password_hash=hash_password("ViewerPass123!"),
                    role="viewer",
                    is_active=True,
                    created_at=utc_now(),
                ),
                User(
                    username="operator1",
                    password_hash=hash_password("OperatorPass123!"),
                    role="operator",
                    is_active=True,
                    created_at=utc_now(),
                ),
                User(
                    username="disabled1",
                    password_hash=hash_password("DisabledPass123!"),
                    role="viewer",
                    is_active=False,
                    created_at=utc_now(),
                ),
            ]
        )
        db.commit()
    app = create_app(
        settings=settings,
        session_factory=session_factory,
        start_scheduler=False,
    )
    return app, session_factory, settings


def test_prod_rejects_default_bootstrap_admin_password() -> None:
    settings = Settings(
        app_env="prod",
        database_url="sqlite:///:memory:",
        bootstrap_admin_password="change-me-admin-password",
    )
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        with pytest.raises(ValueError, match="weak default password"):
            bootstrap_admin_if_empty(db, settings)


def test_login_refresh_me_and_change_password_flow() -> None:
    app, _, settings = _make_app_and_users()
    with TestClient(app) as client:
        # Wrong password -> 401
        r_bad = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "wrong"},
        )
        assert r_bad.status_code == 401
        assert r_bad.json()["code"] == "UNAUTHORIZED"

        # Disabled user -> 401
        r_dis = client.post(
            "/api/v1/auth/login",
            json={"username": "disabled1", "password": "DisabledPass123!"},
        )
        assert r_dis.status_code == 401

        # Successful login
        r_ok = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPassword123!"},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["token_type"] == "bearer"
        assert body["user"]["username"] == "admin"
        assert body["user"]["role"] == "admin"
        access_token = body["access_token"]
        refresh_token = body["refresh_token"]

        # GET /me with access token
        r_me = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert r_me.status_code == 200
        assert r_me.json()["username"] == "admin"

        # Refresh token cannot be used as access token
        r_wrong_type = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {refresh_token}"},
        )
        assert r_wrong_type.status_code == 401

        # MCP_API_KEY cannot authenticate App REST API
        r_mcp_as_jwt = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {settings.mcp_api_key}"},
        )
        assert r_mcp_as_jwt.status_code == 401

        # App JWT cannot authenticate /mcp
        r_jwt_as_mcp = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r_jwt_as_mcp.status_code == 401

        # Refresh -> new access token
        r_ref = client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        assert r_ref.status_code == 200
        new_access = r_ref.json()["access_token"]
        assert client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {new_access}"},
        ).status_code == 200

        # Change password with wrong old password -> 400
        r_bad_pw = client.post(
            "/api/v1/auth/change-password",
            json={"old_password": "wrong", "new_password": "NewPassword456!"},
            headers={"Authorization": f"Bearer {new_access}"},
        )
        assert r_bad_pw.status_code == 400

        # Change password succeeds and invalidates old password
        r_chg = client.post(
            "/api/v1/auth/change-password",
            json={
                "old_password": "AdminPassword123!",
                "new_password": "NewPassword456!",
            },
            headers={"Authorization": f"Bearer {new_access}"},
        )
        assert r_chg.status_code == 200
        assert client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPassword123!"},
        ).status_code == 401
        assert client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "NewPassword456!"},
        ).status_code == 200
