"""Unit tests for SettingsService and SupplyService (single source of truth for supply)."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import InventoryCache, OrderCache, SkuCache
from app.db.session import create_session_factory
from app.errors import BadRequestError, JstApiError, NotFoundError
from app.services.settings_service import (
    SETTING_LOW_STOCK_THRESHOLD,
    SETTING_RELEASE_LABEL,
    SETTING_SUPPLIER_OVERDUE_HOURS,
    SYNC_CURSOR_PREFIX,
    SettingsService,
)
from app.services.supply_service import (
    MAX_REALTIME_SKU_BATCH,
    SupplyService,
    evaluate_inventory_map,
    evaluate_supply,
)


class FakeJstGateway:
    """In-memory stub for Jushuitan gateway.query_inventory."""

    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[list[str]] = []

    async def query_inventory(self, *, sku_ids: list[str]) -> Any:
        self.calls.append(list(sku_ids))
        return self.response


@pytest.fixture
def db_session() -> Iterator[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def app_settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        default_release_label="APP_PASS",
        default_low_stock_threshold=5,
        default_supplier_overdue_hours=24,
    )


def _seed_supply_catalog(db: Session) -> None:
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    db.add_all(
        [
            SkuCache(
                sku_id="SKU-1001-BLK-L",
                i_id="STYLE-1001",
                name="纯棉重磅短袖",
                properties_value="黑色;L",
                barcode="6901234567890",
                enabled=True,
                pic_url="https://img.example.com/1001.jpg",
                synced_at=now,
            ),
            SkuCache(
                sku_id="SKU-1002-WHT-M",
                i_id="STYLE-1002",
                name="Ice Silk Polo",
                properties_value="白色;M",
                barcode="6909999888877",
                enabled=True,
                synced_at=now,
            ),
            SkuCache(
                sku_id="SKU-1003-RED-S",
                i_id="STYLE-1003",
                name="针织开衫",
                properties_value="红色;S",
                barcode="6903333222211",
                enabled=True,
                synced_at=now,
            ),
            SkuCache(
                sku_id="SKU-1004-OVERSOLD",
                i_id="STYLE-1004",
                name="超卖测试款",
                properties_value="灰色;XL",
                barcode="6904444555566",
                enabled=True,
                synced_at=now,
            ),
            SkuCache(
                sku_id="SKU-1005-NO-INV",
                i_id="STYLE-1005",
                name="未同步库存商品",
                properties_value="均码",
                barcode="6905555666677",
                enabled=True,
                synced_at=now,
            ),
        ]
    )
    db.add_all(
        [
            InventoryCache(
                sku_id="SKU-1001-BLK-L",
                qty=20,
                order_lock=3,
                available=17,
                synced_at=now,
            ),
            InventoryCache(
                sku_id="SKU-1002-WHT-M",
                qty=8,
                order_lock=3,
                available=5,
                synced_at=now,
            ),
            InventoryCache(
                sku_id="SKU-1003-RED-S",
                qty=3,
                order_lock=3,
                available=0,
                synced_at=now,
            ),
            InventoryCache(
                sku_id="SKU-1004-OVERSOLD",
                qty=2,
                order_lock=5,
                available=-3,
                synced_at=now,
            ),
        ]
    )
    db.commit()


# ---------------------------------------------------------------------------
# evaluate_supply & evaluate_inventory_map
# ---------------------------------------------------------------------------


def test_evaluate_supply_cases() -> None:
    normal = evaluate_supply(qty=20, order_lock=3, low_stock_threshold=5)
    assert normal.qty == 20
    assert normal.order_lock == 3
    assert normal.available == 17
    assert normal.in_stock is True
    assert normal.low_stock is False

    low_upper = evaluate_supply(qty=8, order_lock=3, low_stock_threshold=5)
    assert low_upper.available == 5
    assert low_upper.in_stock is True
    assert low_upper.low_stock is True

    low_lower = evaluate_supply(qty=4, order_lock=3, low_stock_threshold=5)
    assert low_lower.available == 1
    assert low_lower.in_stock is True
    assert low_lower.low_stock is True

    zero = evaluate_supply(qty=3, order_lock=3, low_stock_threshold=5)
    assert zero.available == 0
    assert zero.in_stock is False
    assert zero.low_stock is False

    oversold = evaluate_supply(qty=2, order_lock=5, low_stock_threshold=5)
    assert oversold.available == -3
    assert oversold.in_stock is False
    assert oversold.low_stock is False

    threshold_zero = evaluate_supply(qty=1, order_lock=0, low_stock_threshold=0)
    assert threshold_zero.available == 1
    assert threshold_zero.in_stock is True
    assert threshold_zero.low_stock is False


def test_evaluate_inventory_map_omits_missing_skus(db_session: Session) -> None:
    _seed_supply_catalog(db_session)

    result = evaluate_inventory_map(
        db_session,
        ["SKU-1001-BLK-L", "SKU-1005-NO-INV", "SKU-1004-OVERSOLD"],
        low_stock_threshold=5,
    )
    assert set(result.keys()) == {"SKU-1001-BLK-L", "SKU-1004-OVERSOLD"}
    assert "SKU-1005-NO-INV" not in result

    eval_ok, synced_at = result["SKU-1001-BLK-L"]
    assert eval_ok.available == 17
    assert eval_ok.in_stock is True
    assert synced_at.tzinfo is not None

    eval_neg, _ = result["SKU-1004-OVERSOLD"]
    assert eval_neg.available == -3
    assert eval_neg.in_stock is False


# ---------------------------------------------------------------------------
# SupplyService.list_skus
# ---------------------------------------------------------------------------


def test_list_skus_keyword_search_all_fields(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)

    by_sku = SupplyService.list_skus(db_session, app_settings, keyword="sku-1001-blk")
    assert [item.sku_id for item in by_sku.items] == ["SKU-1001-BLK-L"]

    by_iid = SupplyService.list_skus(db_session, app_settings, keyword="style-1002")
    assert [item.sku_id for item in by_iid.items] == ["SKU-1002-WHT-M"]

    by_name_en = SupplyService.list_skus(db_session, app_settings, keyword="ice silk")
    assert [item.sku_id for item in by_name_en.items] == ["SKU-1002-WHT-M"]

    by_name_zh = SupplyService.list_skus(db_session, app_settings, keyword="重磅短袖")
    assert [item.sku_id for item in by_name_zh.items] == ["SKU-1001-BLK-L"]

    by_barcode = SupplyService.list_skus(db_session, app_settings, keyword="6903333222211")
    assert [item.sku_id for item in by_barcode.items] == ["SKU-1003-RED-S"]


def test_list_skus_stock_status_filters_and_missing_inventory_not_faked(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)

    all_res = SupplyService.list_skus(db_session, app_settings, stock_status="all")
    assert all_res.total == 5
    assert all_res.has_more is False
    by_id = {item.sku_id: item for item in all_res.items}

    missing = by_id["SKU-1005-NO-INV"]
    assert missing.qty is None
    assert missing.order_lock is None
    assert missing.available is None
    assert missing.in_stock is None
    assert missing.low_stock is None
    assert missing.synced_at is None

    in_stock_res = SupplyService.list_skus(db_session, app_settings, stock_status="in_stock")
    assert [item.sku_id for item in in_stock_res.items] == ["SKU-1001-BLK-L", "SKU-1002-WHT-M"]

    low_stock_res = SupplyService.list_skus(db_session, app_settings, stock_status="low_stock")
    assert [item.sku_id for item in low_stock_res.items] == ["SKU-1002-WHT-M"]
    assert low_stock_res.items[0].in_stock is True
    assert low_stock_res.items[0].low_stock is True

    out_res = SupplyService.list_skus(db_session, app_settings, stock_status="out_of_stock")
    assert [item.sku_id for item in out_res.items] == ["SKU-1003-RED-S", "SKU-1004-OVERSOLD"]
    assert all(item.in_stock is False and item.low_stock is False for item in out_res.items)

    page1 = SupplyService.list_skus(db_session, app_settings, page=1, page_size=2)
    assert page1.total == 5
    assert len(page1.items) == 2
    assert page1.has_more is True


# ---------------------------------------------------------------------------
# SupplyService.get_sku_detail
# ---------------------------------------------------------------------------


def test_get_sku_detail_includes_unshipped_and_excludes_sent_and_cancelled(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)
    base_time = datetime(2026, 12, 26, 8, 0, 0, tzinfo=UTC)

    db_session.add_all(
        [
            OrderCache(
                o_id=1001,
                so_id="SO-WAIT-CONFIRM",
                status="WaitConfirm",
                pay_date=base_time + timedelta(hours=3),
                items_json=json.dumps(
                    [
                        {"sku_id": "SKU-1001-BLK-L", "qty": 2},
                        {"sku_id": "SKU-1001-BLK-L", "qty": 1},
                    ]
                ),
                synced_at=base_time,
            ),
            OrderCache(
                o_id=1002,
                so_id="SO-QUESTION",
                status="Question",
                pay_date=base_time + timedelta(hours=2),
                items_json=json.dumps([{"sku_id": "SKU-1001-BLK-L", "qty": 4}]),
                synced_at=base_time,
            ),
            OrderCache(
                o_id=1003,
                so_id="SO-WAIT-OUTER",
                status="WaitOuterSent",
                pay_date=base_time + timedelta(hours=1),
                items_json=json.dumps([{"sku_id": "SKU-1001-BLK-L", "qty": 1}]),
                synced_at=base_time,
            ),
            OrderCache(
                o_id=1004,
                so_id="SO-DELIVERING",
                status="Delivering",
                pay_date=base_time,
                items_json=json.dumps([{"sku_id": "SKU-1001-BLK-L", "qty": 5}]),
                synced_at=base_time,
            ),
            # Prefix trap: must NOT match SKU-1001-BLK-L
            OrderCache(
                o_id=1005,
                so_id="SO-PREFIX-OTHER",
                status="WaitConfirm",
                pay_date=base_time + timedelta(hours=4),
                items_json=json.dumps([{"sku_id": "SKU-1001-BLK-L-EXTRA", "qty": 9}]),
                synced_at=base_time,
            ),
            # Excluded terminal statuses
            OrderCache(
                o_id=1006,
                so_id="SO-SENT",
                status="Sent",
                pay_date=base_time + timedelta(hours=5),
                items_json=json.dumps([{"sku_id": "SKU-1001-BLK-L", "qty": 2}]),
                synced_at=base_time,
            ),
            OrderCache(
                o_id=1007,
                so_id="SO-CANCELLED",
                status="Cancelled",
                pay_date=base_time + timedelta(hours=6),
                items_json=json.dumps([{"sku_id": "SKU-1001-BLK-L", "qty": 2}]),
                synced_at=base_time,
            ),
        ]
    )
    db_session.commit()

    detail = SupplyService.get_sku_detail(db_session, app_settings, "SKU-1001-BLK-L")
    assert detail.sku_id == "SKU-1001-BLK-L"
    assert detail.available == 17
    assert detail.in_stock is True
    assert [o.o_id for o in detail.related_orders] == [1001, 1002, 1003, 1004]
    assert detail.related_orders[0].qty == 3
    assert detail.related_orders[0].so_id == "SO-WAIT-CONFIRM"
    assert detail.related_orders[0].pay_date is not None
    assert detail.related_orders[0].pay_date.utcoffset() == timedelta(hours=8)


def test_get_sku_detail_not_found(db_session: Session, app_settings: Settings) -> None:
    with pytest.raises(NotFoundError):
        SupplyService.get_sku_detail(db_session, app_settings, "SKU-DOES-NOT-EXIST")


# ---------------------------------------------------------------------------
# SupplyService.check_supply & refresh_sku_inventory
# ---------------------------------------------------------------------------


async def test_check_supply_realtime_updates_cache_and_enforces_limits(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)

    gateway = FakeJstGateway(
        {
            "inventorys": [
                {
                    "sku_id": "SKU-1003-RED-S",
                    "qty": 12,
                    "order_lock": 2,
                    "modified": "2026-12-26 19:30:00",
                },
                {
                    "sku_id": "SKU-NEW-999",
                    "qty": 4,
                    "order_lock": 1,
                },
            ]
        }
    )

    resp = await SupplyService.check_supply(
        db_session,
        app_settings,
        sku_ids=["SKU-1003-RED-S", "SKU-NEW-999"],
        realtime=True,
        gateway=gateway,
    )
    assert gateway.calls == [["SKU-1003-RED-S", "SKU-NEW-999"]]
    assert len(resp.items) == 2
    assert resp.checked_at.utcoffset() == timedelta(hours=8)

    first, second = resp.items
    assert first.sku_id == "SKU-1003-RED-S"
    assert first.qty == 12
    assert first.order_lock == 2
    assert first.available == 10
    assert first.in_stock is True
    assert first.low_stock is False

    assert second.sku_id == "SKU-NEW-999"
    assert second.available == 3
    assert second.in_stock is True
    assert second.low_stock is True

    cached = db_session.get(InventoryCache, "SKU-1003-RED-S")
    assert cached is not None
    assert cached.qty == 12
    assert cached.order_lock == 2
    assert cached.available == 10
    assert cached.jst_modified == datetime(2026, 12, 26, 11, 30, 0, tzinfo=UTC)

    # Boundary: exactly MAX_REALTIME_SKU_BATCH (20) succeeds
    exact_20 = [f"SKU-BATCH-{i}" for i in range(MAX_REALTIME_SKU_BATCH)]
    batch_gw = FakeJstGateway({"datas": [{"sku_id": "SKU-BATCH-0", "qty": 6, "order_lock": 0}]})
    batch_resp = await SupplyService.check_supply(
        db_session,
        app_settings,
        sku_ids=exact_20,
        realtime=True,
        gateway=batch_gw,
    )
    assert len(batch_gw.calls[0]) == MAX_REALTIME_SKU_BATCH
    assert [item.sku_id for item in batch_resp.items] == ["SKU-BATCH-0"]

    # Reject > 20 SKUs
    too_many = [f"SKU-OVER-{i}" for i in range(MAX_REALTIME_SKU_BATCH + 1)]
    with pytest.raises(BadRequestError):
        await SupplyService.check_supply(
            db_session,
            app_settings,
            sku_ids=too_many,
            realtime=True,
            gateway=gateway,
        )

    # Reject missing/empty sku_ids on realtime=True
    with pytest.raises(BadRequestError):
        await SupplyService.check_supply(
            db_session,
            app_settings,
            sku_ids=None,
            keyword="短袖",
            realtime=True,
            gateway=gateway,
        )

    with pytest.raises(BadRequestError):
        await SupplyService.check_supply(
            db_session,
            app_settings,
            sku_ids=[],
            realtime=True,
            gateway=gateway,
        )

    # Reject missing gateway on realtime=True
    with pytest.raises(BadRequestError):
        await SupplyService.check_supply(
            db_session,
            app_settings,
            sku_ids=["SKU-1001-BLK-L"],
            realtime=True,
            gateway=None,
        )


async def test_check_supply_cache_mode_and_validation(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)

    by_ids = await SupplyService.check_supply(
        db_session,
        app_settings,
        sku_ids=["SKU-1002-WHT-M", "SKU-1005-NO-INV"],
        realtime=False,
    )
    assert [item.sku_id for item in by_ids.items] == ["SKU-1002-WHT-M", "SKU-1005-NO-INV"]
    assert by_ids.items[1].available is None

    by_kw = await SupplyService.check_supply(
        db_session,
        app_settings,
        keyword="短袖",
        realtime=False,
    )
    assert [item.sku_id for item in by_kw.items] == ["SKU-1001-BLK-L"]

    with pytest.raises(BadRequestError):
        await SupplyService.check_supply(db_session, app_settings, realtime=False)


async def test_refresh_sku_inventory_updates_or_raises_not_found(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)

    gw = FakeJstGateway(
        {"data": {"datas": [{"sku_id": "SKU-1005-NO-INV", "qty": 9, "order_lock": 4}]}}
    )
    refreshed = await SupplyService.refresh_sku_inventory(
        db_session,
        app_settings,
        "SKU-1005-NO-INV",
        gw,
    )
    assert refreshed.sku_id == "SKU-1005-NO-INV"
    assert refreshed.name == "未同步库存商品"
    assert refreshed.available == 5
    assert refreshed.in_stock is True
    assert refreshed.low_stock is True

    empty_gw = FakeJstGateway({"inventorys": []})
    with pytest.raises(NotFoundError):
        await SupplyService.refresh_sku_inventory(
            db_session,
            app_settings,
            "SKU-UNKNOWN-404",
            empty_gw,
        )

    malformed_gw = FakeJstGateway({"inventorys": [{"sku_id": "SKU-1001-BLK-L"}]})
    with pytest.raises(JstApiError):
        await SupplyService.refresh_sku_inventory(
            db_session,
            app_settings,
            "SKU-1001-BLK-L",
            malformed_gw,
        )


# ---------------------------------------------------------------------------
# SupplyService.list_out_of_stock
# ---------------------------------------------------------------------------


def test_list_out_of_stock_modes_and_limit_validation(
    db_session: Session,
    app_settings: Settings,
) -> None:
    _seed_supply_catalog(db_session)

    oos = SupplyService.list_out_of_stock(db_session, app_settings, mode="out_of_stock", limit=50)
    assert oos.mode == "out_of_stock"
    assert oos.total == 2
    # Ordered by lowest available first (-3 before 0)
    assert [item.sku_id for item in oos.items] == ["SKU-1004-OVERSOLD", "SKU-1003-RED-S"]

    oos_limited = SupplyService.list_out_of_stock(
        db_session,
        app_settings,
        mode="out_of_stock",
        limit=1,
    )
    assert oos_limited.total == 2
    assert [item.sku_id for item in oos_limited.items] == ["SKU-1004-OVERSOLD"]

    low = SupplyService.list_out_of_stock(db_session, app_settings, mode="low_stock", limit=50)
    assert low.mode == "low_stock"
    assert low.total == 1
    assert [item.sku_id for item in low.items] == ["SKU-1002-WHT-M"]

    with pytest.raises(BadRequestError):
        SupplyService.list_out_of_stock(db_session, app_settings, limit=201)

    with pytest.raises(BadRequestError):
        SupplyService.list_out_of_stock(db_session, app_settings, limit=0)


# ---------------------------------------------------------------------------
# SettingsService
# ---------------------------------------------------------------------------


def test_settings_service_fallback_override_validation_and_cursor_roundtrip(
    db_session: Session,
    app_settings: Settings,
) -> None:
    # Defaults when DB has no rows
    defaults = SettingsService.get_runtime_settings(db_session, app_settings)
    assert defaults.release_label == "APP_PASS"
    assert defaults.low_stock_threshold == 5
    assert defaults.supplier_overdue_hours == 24

    # DB overrides
    updated = SettingsService.update_runtime_settings(
        db_session,
        app_settings,
        release_label="  FAST_PASS  ",
        low_stock_threshold=10,
        supplier_overdue_hours=48,
    )
    assert updated.release_label == "FAST_PASS"
    assert updated.low_stock_threshold == 10
    assert updated.supplier_overdue_hours == 48

    assert SettingsService.get_value(db_session, SETTING_RELEASE_LABEL) == "FAST_PASS"
    assert SettingsService.get_value(db_session, SETTING_LOW_STOCK_THRESHOLD) == "10"
    assert SettingsService.get_value(db_session, SETTING_SUPPLIER_OVERDUE_HOURS) == "48"

    # Validation guards
    with pytest.raises(BadRequestError):
        SettingsService.update_runtime_settings(db_session, app_settings, release_label="   ")
    with pytest.raises(BadRequestError):
        SettingsService.update_runtime_settings(db_session, app_settings, low_stock_threshold=-1)
    with pytest.raises(BadRequestError):
        SettingsService.update_runtime_settings(db_session, app_settings, supplier_overdue_hours=0)

    # Zero threshold is valid
    zero_thresh = SettingsService.update_runtime_settings(
        db_session,
        app_settings,
        low_stock_threshold=0,
    )
    assert zero_thresh.low_stock_threshold == 0

    # Sync cursor round-trip (converts +08:00 to UTC ISO 8601)
    assert SettingsService.get_sync_cursor(db_session, "orders") is None

    shanghai_dt = datetime(2026, 12, 26, 19, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    SettingsService.set_sync_cursor(db_session, "orders", shanghai_dt)

    raw_cursor = SettingsService.get_value(db_session, f"{SYNC_CURSOR_PREFIX}orders")
    assert raw_cursor == "2026-12-26T11:30:00+00:00"

    loaded = SettingsService.get_sync_cursor(db_session, "orders")
    assert loaded == datetime(2026, 12, 26, 11, 30, 0, tzinfo=UTC)
    assert loaded is not None
    assert loaded.tzinfo == UTC
