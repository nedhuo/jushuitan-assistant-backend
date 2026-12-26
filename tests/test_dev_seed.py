"""Tests for dev-only seed data module (app/dev_seed.py)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.base import Base, create_db_engine
from app.db.models import (
    BaseArchiveCache,
    InventoryCache,
    JstTokenState,
    OrderCache,
    SkuCache,
)
from app.db.session import create_session_factory
from app.dev_seed import main, seed_dev_data
from app.errors import ForbiddenError


@pytest.fixture
def db_session(tmp_path: Path) -> Iterator[Session]:
    """Provide an isolated SQLite session with all ORM tables created."""
    engine = create_db_engine(f"sqlite:///{tmp_path / 'dev_seed_test.db'}")
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.mark.parametrize("env_name", ["prod", "production", "staging", "test"])
def test_seed_dev_data_forbidden_outside_dev(db_session: Session, env_name: str) -> None:
    settings = Settings(app_env=env_name)

    with pytest.raises(ForbiddenError, match="APP_ENV=dev") as exc_info:
        seed_dev_data(db_session, settings)

    assert exc_info.value.code == "FORBIDDEN"
    assert exc_info.value.status_code == 403
    assert db_session.scalar(select(func.count()).select_from(SkuCache)) == 0
    assert db_session.scalar(select(func.count()).select_from(InventoryCache)) == 0
    assert db_session.scalar(select(func.count()).select_from(OrderCache)) == 0
    assert db_session.scalar(select(func.count()).select_from(BaseArchiveCache)) == 0
    assert db_session.get(JstTokenState, 1) is None


def test_seed_dev_data_populates_expected_fixtures_and_is_idempotent(db_session: Session) -> None:
    settings = Settings(app_env="dev")

    summary = seed_dev_data(db_session, settings)
    assert summary == {
        "skipped": 0,
        "skus": 7,
        "inventories": 6,
        "orders": 7,
        "archives": 4,
    }

    # 1. Verify base_archive_cache has all 4 archive types with realistic entries
    archives = {
        row.archive_type: json.loads(row.payload_json)
        for row in db_session.scalars(select(BaseArchiveCache)).all()
    }
    assert set(archives.keys()) == {"shops", "warehouses", "logistics", "suppliers"}
    for records in archives.values():
        assert isinstance(records, list)
        assert 2 <= len(records) <= 4
    assert {item["lc_id"] for item in archives["logistics"]} >= {"YTO", "SF", "ZTO"}

    # 2. Verify sku_cache and inventory_cache (single source of truth + strict missing-inventory)
    skus = {row.sku_id: row for row in db_session.scalars(select(SkuCache)).all()}
    inventories = {row.sku_id: row for row in db_session.scalars(select(InventoryCache)).all()}
    assert len(skus) == 7
    assert len(inventories) == 6

    for inv in inventories.values():
        assert inv.available == inv.qty - inv.order_lock

    # Normal in_stock
    assert (inventories["SKU-1001-BLK-L"].qty, inventories["SKU-1001-BLK-L"].order_lock) == (20, 3)
    assert inventories["SKU-1001-BLK-L"].available == 17
    # Low stock
    assert (inventories["SKU-1002-NVY-XL"].qty, inventories["SKU-1002-NVY-XL"].order_lock) == (5, 2)
    assert inventories["SKU-1002-NVY-XL"].available == 3
    # Zero stock
    assert (inventories["SKU-1003-BLU-32"].qty, inventories["SKU-1003-BLU-32"].order_lock) == (4, 4)
    assert inventories["SKU-1003-BLU-32"].available == 0
    # Oversold
    assert (inventories["SKU-1004-KHK-M"].qty, inventories["SKU-1004-KHK-M"].order_lock) == (1, 3)
    assert inventories["SKU-1004-KHK-M"].available == -2
    # Intentionally missing inventory_cache entry
    missing_inv_skus = set(skus.keys()) - set(inventories.keys())
    assert missing_inv_skus == {"SKU-1005-WHT-42"}

    # 3. Verify order_cache covers all required workflow scenarios
    orders = db_session.scalars(select(OrderCache)).all()
    assert len(orders) == 7
    now = datetime.now(UTC)

    wait_confirm_orders = [o for o in orders if o.status == "WaitConfirm"]
    question_orders = [o for o in orders if o.status == "Question"]
    wait_outer_orders = [o for o in orders if o.status == "WaitOuterSent"]
    sent_orders = [o for o in orders if o.status == "Sent"]

    assert len(wait_confirm_orders) == 3
    assert len(question_orders) == 1
    assert len(wait_outer_orders) == 2
    assert len(sent_orders) == 1

    # WaitConfirm: one all in-stock (unreleased), one with shortage, one with APP_PASS label
    unreleased_in_stock = []
    unreleased_shortage = []
    already_released = []
    for order in wait_confirm_orders:
        labels = json.loads(order.labels_json)
        items = json.loads(order.items_json)
        has_shortage = any(
            inventories[item["sku_id"]].available <= 0
            for item in items
            if item["sku_id"] in inventories
        )
        if settings.default_release_label in labels:
            already_released.append(order)
        elif has_shortage:
            unreleased_shortage.append(order)
        else:
            unreleased_in_stock.append(order)

    assert len(unreleased_in_stock) == 1
    assert len(unreleased_shortage) == 1
    assert len(already_released) == 1

    # WaitOuterSent: one overdue > 30h, one within 2h
    wait_hours = sorted((now - o.pay_date).total_seconds() / 3600 for o in wait_outer_orders)
    assert wait_hours[0] < 2.0
    assert wait_hours[1] > 30.0

    # Sent: must carry l_id tracking number
    assert sent_orders[0].l_id is not None and len(sent_orders[0].l_id) > 0

    # 4. Verify placeholder jst_token_state
    token = db_session.get(JstTokenState, 1)
    assert token is not None
    assert "placeholder" in token.access_token
    remaining_days = (token.expires_at - now).total_seconds() / 86400
    assert 19.5 <= remaining_days <= 20.5

    # 5. Second call is idempotent (skipped=1)
    second_summary = seed_dev_data(db_session, settings)
    assert second_summary == {
        "skipped": 1,
        "skus": 0,
        "inventories": 0,
        "orders": 0,
        "archives": 0,
    }
    assert db_session.scalar(select(func.count()).select_from(SkuCache)) == 7
    assert db_session.scalar(select(func.count()).select_from(OrderCache)) == 7


def test_seed_dev_data_force_preserves_existing_token(db_session: Session) -> None:
    settings = Settings(app_env="dev")
    existing_expiry = datetime.now(UTC) + timedelta(days=10)
    db_session.add(
        JstTokenState(
            id=1,
            access_token="existing-access-token",
            refresh_token="existing-refresh-token",
            expires_at=existing_expiry,
        )
    )
    db_session.commit()

    first = seed_dev_data(db_session, settings)
    assert first["skipped"] == 0

    forced = seed_dev_data(db_session, settings, force=True)
    assert forced["skipped"] == 0
    assert forced["skus"] == 7

    token = db_session.get(JstTokenState, 1)
    assert token is not None
    assert token.access_token == "existing-access-token"
    assert token.refresh_token == "existing-refresh-token"


def test_cli_main_dev_and_prod_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_url = f"sqlite:///{tmp_path / 'cli_seed.db'}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("APP_ENV", "prod")
    get_settings.cache_clear()
    try:
        assert main([]) == 1
        captured = capsys.readouterr()
        assert "APP_ENV=dev" in captured.err

        monkeypatch.setenv("APP_ENV", "dev")
        get_settings.cache_clear()

        assert main([]) == 0
        captured_first = capsys.readouterr()
        assert '"skipped": 0' in captured_first.out
        assert '"skus": 7' in captured_first.out

        assert main([]) == 0
        captured_second = capsys.readouterr()
        assert '"skipped": 1' in captured_second.out
    finally:
        get_settings.cache_clear()
