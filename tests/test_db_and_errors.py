"""Tests for configuration, Alembic schema migration, SQLite PRAGMAs, ORM, and error handlers."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic.config import Config
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from alembic import command
from app.config import get_settings
from app.db import (
    AuditLog,
    BaseArchiveCache,
    InventoryCache,
    JstTokenState,
    OrderCache,
    SkuCache,
    SystemSetting,
    User,
    create_db_engine,
    create_session_factory,
    get_db,
)
from app.errors import (
    AppError,
    BadRequestError,
    ForbiddenError,
    InvalidStateError,
    JstApiError,
    JstRateLimitedError,
    NotFoundError,
    OrderAlreadyReleasedError,
    ShortageConfirmRequiredError,
    UnauthorizedError,
    register_exception_handlers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {
    "jst_token_state",
    "sku_cache",
    "inventory_cache",
    "order_cache",
    "base_archive_cache",
    "users",
    "audit_logs",
    "system_settings",
}


def _make_alembic_config(database_url: str | None = None) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    if database_url is not None:
        cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def test_settings_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYNC_INITIAL_ORDER_DAYS", "21")
    monkeypatch.setenv("SYNC_INITIAL_SKU_DAYS", "45")
    monkeypatch.setenv("JST_WEBHOOK_TOKEN", "test-hook-token")
    monkeypatch.setenv("DEV_MOCK_MODE", "true")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.sync_initial_order_days == 21
        assert settings.sync_initial_sku_days == 45
        assert settings.jst_webhook_token == "test-hook-token"
        assert settings.dev_mock_mode is True
        assert settings.scheduler_enabled is False
        assert settings.default_release_label == "APP_PASS"
        assert settings.default_low_stock_threshold == 5
        assert settings.default_supplier_overdue_hours == 24
    finally:
        get_settings.cache_clear()


def test_alembic_upgrade_and_downgrade_on_temp_sqlite(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "sub" / "test_jushuitan.db"
    db_url = f"sqlite:///{db_file}"
    cfg = _make_alembic_config(db_url)

    command.upgrade(cfg, "head")
    assert db_file.exists()

    engine = create_db_engine(db_url)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert EXPECTED_TABLES.issubset(tables)

        sku_indexes = {idx["name"] for idx in inspector.get_indexes("sku_cache")}
        assert {
            "ix_sku_cache_i_id",
            "ix_sku_cache_name",
            "ix_sku_cache_barcode",
            "ix_sku_cache_jst_modified",
        }.issubset(sku_indexes)

        inv_indexes = {idx["name"] for idx in inspector.get_indexes("inventory_cache")}
        assert {
            "ix_inventory_cache_available",
            "ix_inventory_cache_jst_modified",
        }.issubset(inv_indexes)

        order_indexes = {idx["name"] for idx in inspector.get_indexes("order_cache")}
        assert {
            "ix_order_cache_so_id",
            "ix_order_cache_shop_id",
            "ix_order_cache_status",
            "ix_order_cache_pay_date",
            "ix_order_cache_jst_modified",
        }.issubset(order_indexes)

        audit_indexes = {idx["name"] for idx in inspector.get_indexes("audit_logs")}
        assert {
            "ix_audit_logs_user_id",
            "ix_audit_logs_action",
            "ix_audit_logs_target_id",
            "ix_audit_logs_created_at",
        }.issubset(audit_indexes)
    finally:
        engine.dispose()

    command.downgrade(cfg, "base")
    engine = create_db_engine(db_url)
    try:
        remaining = set(inspect(engine).get_table_names())
        assert EXPECTED_TABLES.isdisjoint(remaining)
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_db_engine(db_url)
    try:
        assert EXPECTED_TABLES.issubset(set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()


def test_alembic_reads_database_url_from_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "from_settings.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    try:
        cfg = _make_alembic_config(database_url=None)
        command.upgrade(cfg, "head")
        engine = create_db_engine(db_url)
        try:
            assert EXPECTED_TABLES.issubset(set(inspect(engine).get_table_names()))
        finally:
            engine.dispose()
    finally:
        get_settings.cache_clear()


def test_sqlite_wal_and_pragmas_active(tmp_path: Path) -> None:
    db_file = tmp_path / "wal_check.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    try:
        with engine.connect() as conn:
            journal_mode = conn.execute(text("PRAGMA journal_mode;")).scalar_one()
            busy_timeout = conn.execute(text("PRAGMA busy_timeout;")).scalar_one()
            foreign_keys = conn.execute(text("PRAGMA foreign_keys;")).scalar_one()

        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        assert int(foreign_keys) == 1
    finally:
        engine.dispose()


def test_orm_models_roundtrip_and_get_db_dependency(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'orm_test.db'}"
    command.upgrade(_make_alembic_config(db_url), "head")

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    now = datetime.now(UTC)

    try:
        with session_factory() as session:
            session.add_all(
                [
                    JstTokenState(
                        id=1,
                        access_token="tok-a",
                        refresh_token="tok-r",
                        expires_at=now + timedelta(days=30),
                        updated_at=now,
                    ),
                    SkuCache(
                        sku_id="SKU-1",
                        i_id="STYLE-1",
                        name="Cotton Tee",
                        properties_value="Black;L",
                        barcode="6901234567890",
                        enabled=True,
                        synced_at=now,
                    ),
                    InventoryCache(
                        sku_id="SKU-1",
                        qty=20,
                        order_lock=3,
                        available=17,
                        synced_at=now,
                    ),
                    OrderCache(
                        o_id=987654321,
                        so_id="SO-20261226-01",
                        shop_id=101,
                        shop_name="Flagship",
                        status="WaitConfirm",
                        pay_date=now,
                        labels_json="[]",
                        items_json="[]",
                        synced_at=now,
                    ),
                    BaseArchiveCache(
                        archive_type="warehouses",
                        payload_json="[]",
                        synced_at=now,
                    ),
                    User(
                        username="admin",
                        password_hash="hashed",
                        role="admin",
                        is_active=True,
                        created_at=now,
                    ),
                    AuditLog(
                        user_id=1,
                        username="admin",
                        action="order.release",
                        target_id="987654321",
                        request_payload="{}",
                        result_status="success",
                        created_at=now,
                    ),
                    SystemSetting(
                        key="release_label",
                        value="APP_PASS",
                        updated_at=now,
                    ),
                ]
            )
            session.commit()

        app = FastAPI()
        app.state.session_factory = session_factory

        @app.get("/check")
        def check_route(db: Session = Depends(get_db)) -> dict[str, object]:  # noqa: B008
            token = db.get(JstTokenState, 1)
            inv = db.get(InventoryCache, "SKU-1")
            assert token is not None
            assert inv is not None
            assert token.expires_at.tzinfo == UTC
            return {"available": inv.available, "tz": str(token.expires_at.tzinfo)}

        client = TestClient(app)
        resp = client.get("/check")
        assert resp.status_code == 200
        assert resp.json() == {"available": 17, "tz": "UTC"}
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_code"),
    [
        (UnauthorizedError("token invalid"), 401, "UNAUTHORIZED"),
        (ForbiddenError("no permission"), 403, "FORBIDDEN"),
        (NotFoundError("order missing"), 404, "NOT_FOUND"),
        (BadRequestError("invalid arg", detail={"field": "sku_id"}), 400, "BAD_REQUEST"),
        (InvalidStateError("bad state"), 409, "INVALID_STATE"),
        (OrderAlreadyReleasedError(), 409, "ORDER_ALREADY_RELEASED"),
        (
            ShortageConfirmRequiredError(detail={"shortage_skus": ["SKU-1"]}),
            409,
            "SHORTAGE_CONFIRM_REQUIRED",
        ),
        (JstApiError("upstream error", detail={"jst_code": 100}), 502, "JST_API_ERROR"),
        (JstRateLimitedError(), 429, "JST_RATE_LIMITED"),
        (
            AppError(code="CUSTOM_ERR", message="custom", status_code=418, detail=1),
            418,
            "CUSTOM_ERR",
        ),
    ],
)
def test_app_error_exception_handler_formats_contract_json(
    exc: AppError,
    expected_status: int,
    expected_code: str,
) -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise exc

    client = TestClient(app)
    resp = client.get("/boom")

    assert resp.status_code == expected_status
    body = resp.json()
    assert set(body.keys()) == {"code", "message", "detail"}
    assert body["code"] == expected_code
    assert body["message"] == exc.message
    assert body["detail"] == exc.detail


def test_validation_and_http_exception_handlers_format_contract_json() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/items/{item_id}")
    def get_item(item_id: int) -> dict[str, int]:
        if item_id == 0:
            raise HTTPException(status_code=404, detail="item not found")
        return {"item_id": item_id}

    client = TestClient(app)

    resp_http = client.get("/items/0")
    assert resp_http.status_code == 404
    assert resp_http.json() == {
        "code": "NOT_FOUND",
        "message": "item not found",
        "detail": None,
    }

    resp_validation = client.get("/items/not-an-int")
    assert resp_validation.status_code == 422
    body = resp_validation.json()
    assert set(body.keys()) == {"code", "message", "detail"}
    assert body["code"] == "VALIDATION_ERROR"
    assert isinstance(body["detail"], list)
    assert len(body["detail"]) >= 1
