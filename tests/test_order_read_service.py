"""Unit tests for Stage 1 read-only OrderService and helper functions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import InventoryCache, OrderCache
from app.db.session import create_session_factory
from app.errors import BadRequestError, JstApiError, NotFoundError
from app.services.order_service import (
    OrderService,
    build_order_summary,
    parse_labels,
    parse_order_items,
    upsert_raw_order,
)
from app.services.settings_service import SettingsService
from app.services.supply_service import evaluate_inventory_map, evaluate_supply


class FakeOrderGateway:
    """In-memory stub for Jushuitan gateway.query_orders."""

    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def query_orders(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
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


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _seed_orders_and_inventory(db: Session, now: datetime) -> None:
    db.add_all(
        [
            # Normal in_stock (available=17)
            InventoryCache(
                sku_id="SKU-1001-BLK-L",
                qty=20,
                order_lock=3,
                available=17,
                synced_at=now,
            ),
            # Low stock (available=3 <= 5)
            InventoryCache(
                sku_id="SKU-1002-LOW",
                qty=5,
                order_lock=2,
                available=3,
                synced_at=now,
            ),
            # Zero stock (available=0 -> out of stock)
            InventoryCache(
                sku_id="SKU-1003-ZERO",
                qty=4,
                order_lock=4,
                available=0,
                synced_at=now,
            ),
            # Oversold (available=-2 -> out of stock)
            InventoryCache(
                sku_id="SKU-1004-OVER",
                qty=1,
                order_lock=3,
                available=-2,
                synced_at=now,
            ),
            # Exact prefix SKU to verify sku_id exact matching
            InventoryCache(
                sku_id="SKU-1001",
                qty=10,
                order_lock=0,
                available=10,
                synced_at=now,
            ),
            # Note: SKU-MISSING-INV is intentionally absent from inventory_cache
        ]
    )

    db.add_all(
        [
            # 1001: WaitConfirm, recent (2h ago), all in stock (normal + low_stock)
            OrderCache(
                o_id=1001,
                so_id="SO-2026-0001",
                shop_id=101,
                shop_name="官方旗舰店",
                order_type="分销Plus",
                order_from="drp-d",
                status="WaitConfirm",
                pay_date=now - timedelta(hours=2),
                labels_json=_dump([]),
                buyer_message="请尽快发货",
                remark="",
                wms_co_id=10023,
                lc_id="YTO",
                logistics_company="圆通速递",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 2,
                        },
                        {
                            "sku_id": "SKU-1002-LOW",
                            "name": "复古卫衣",
                            "properties_value": "藏青;XL",
                            "qty": 1,
                        },
                    ]
                ),
                jst_modified=now - timedelta(hours=1),
                synced_at=now,
            ),
            # 1002: WaitConfirm, 5h ago, contains zero-stock SKU -> shortage
            OrderCache(
                o_id=1002,
                so_id="SO-2026-0002",
                shop_id=102,
                shop_name="拼多多专营店",
                order_type="分销Plus",
                order_from="drp-d",
                status="WaitConfirm",
                pay_date=now - timedelta(hours=5),
                labels_json=_dump(["加急"]),
                buyer_message=None,
                remark="缺货待核",
                wms_co_id=10024,
                lc_id="ZTO",
                logistics_company="中通快递",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 1,
                        },
                        {
                            "sku_id": "SKU-1003-ZERO",
                            "name": "水洗牛仔裤",
                            "properties_value": "蓝色;32",
                            "qty": 1,
                        },
                    ]
                ),
                jst_modified=now - timedelta(hours=4),
                synced_at=now,
            ),
            # 1003: WaitConfirm, 40h ago (old but NOT WaitOuterSent -> NOT overdue),
            # missing inventory SKU only (has_out_of_stock must remain False)
            OrderCache(
                o_id=1003,
                so_id="SO-2026-0003",
                shop_id=101,
                shop_name="官方旗舰店",
                order_type="普通订单",
                order_from="tb",
                status="WaitConfirm",
                pay_date=now - timedelta(hours=40),
                labels_json=_dump(["APP_PASS"]),
                buyer_message=None,
                remark="已打标待流转",
                wms_co_id=10023,
                lc_id="SF",
                logistics_company="顺丰速运",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-MISSING-INV",
                            "name": "未同步库存跑鞋",
                            "properties_value": "白色;42",
                            "qty": 1,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=30),
                synced_at=now,
            ),
            # 1004: Question, 36h ago, oversold SKU -> shortage, recently modified 2h ago
            OrderCache(
                o_id=1004,
                so_id="SO-2026-0004",
                shop_id=103,
                shop_name="抖音服饰优选店",
                order_type="分销Plus",
                order_from="dy",
                status="Question",
                pay_date=now - timedelta(hours=36),
                labels_json=_dump([]),
                buyer_message="地址有误",
                remark="转异常",
                wms_co_id=10025,
                lc_id="YTO",
                logistics_company="圆通速递",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1004-OVER",
                            "name": "工装夹克",
                            "properties_value": "卡其;M",
                            "qty": 2,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=2),
                synced_at=now,
            ),
            # 1005: WaitOuterSent, 18h ago (NOT overdue at 24h, OVERDUE at 12h)
            OrderCache(
                o_id=1005,
                so_id="SO-2026-0005",
                shop_id=101,
                shop_name="官方旗舰店",
                order_type="分销Plus",
                order_from="drp-d",
                status="WaitOuterSent",
                pay_date=now - timedelta(hours=18),
                labels_json=_dump(["APP_PASS"]),
                buyer_message=None,
                remark="",
                wms_co_id=10023,
                lc_id="YTO",
                logistics_company="圆通速递",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1001",
                            "name": "基础短袖",
                            "properties_value": "均码",
                            "qty": 1,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=17),
                synced_at=now,
            ),
            # 1006: WaitOuterSent, exactly 24.0h ago (boundary: NOT > 24)
            OrderCache(
                o_id=1006,
                so_id="SO-2026-0006",
                shop_id=101,
                shop_name="官方旗舰店",
                order_type="分销Plus",
                order_from="drp-d",
                status="WaitOuterSent",
                pay_date=now - timedelta(hours=24),
                labels_json=_dump(["APP_PASS"]),
                buyer_message=None,
                remark="",
                wms_co_id=10023,
                lc_id="YTO",
                logistics_company="圆通速递",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 1,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=23),
                synced_at=now,
            ),
            # 1007: WaitOuterSent, 30.5h ago -> OVERDUE (shorter overdue)
            OrderCache(
                o_id=1007,
                so_id="SO-2026-0007",
                shop_id=102,
                shop_name="拼多多专营店",
                order_type="分销Plus",
                order_from="drp-d",
                status="WaitOuterSent",
                pay_date=now - timedelta(hours=30, minutes=30),
                labels_json=_dump(["APP_PASS"]),
                buyer_message=None,
                remark="等供销商发货",
                wms_co_id=10024,
                lc_id="ZTO",
                logistics_company="中通快递",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1003-ZERO",
                            "name": "水洗牛仔裤",
                            "properties_value": "蓝色;32",
                            "qty": 1,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=28),
                synced_at=now,
            ),
            # 1008: WaitOuterSent, 52.0h ago -> OVERDUE (longest overdue)
            OrderCache(
                o_id=1008,
                so_id="SO-2026-0008",
                shop_id=103,
                shop_name="抖音服饰优选店",
                order_type="分销Plus",
                order_from="dy",
                status="WaitOuterSent",
                pay_date=now - timedelta(hours=52),
                labels_json=_dump(["APP_PASS"]),
                buyer_message=None,
                remark="严重超时",
                wms_co_id=10025,
                lc_id="SF",
                logistics_company="顺丰速运",
                l_id=None,
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 3,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=50),
                synced_at=now,
            ),
            # 1009: Sent, 60h ago (already shipped -> never overdue)
            OrderCache(
                o_id=1009,
                so_id="SO-2026-0009",
                shop_id=101,
                shop_name="官方旗舰店",
                order_type="分销Plus",
                order_from="drp-d",
                status="Sent",
                pay_date=now - timedelta(hours=60),
                labels_json=_dump(["APP_PASS"]),
                buyer_message=None,
                remark="已发货",
                wms_co_id=10023,
                lc_id="YTO",
                logistics_company="圆通速递",
                l_id="YT1234567890",
                items_json=_dump(
                    [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 1,
                        }
                    ]
                ),
                jst_modified=now - timedelta(hours=55),
                synced_at=now,
            ),
        ]
    )
    db.commit()


# ---------------------------------------------------------------------------
# Parsing helpers & build_order_summary / supply tagging
# ---------------------------------------------------------------------------


def test_parse_helpers_handle_valid_and_malformed_json() -> None:
    assert parse_order_items('[{"sku_id":"A","qty":2}, "bad", 123]') == [{"sku_id": "A", "qty": 2}]
    assert parse_order_items("") == []
    assert parse_order_items("{not-json") == []
    assert parse_order_items('{"sku_id": "not-a-list"}') == []

    assert parse_labels('["APP_PASS", " 加急 ", "", null]') == ["APP_PASS", "加急"]
    assert parse_labels("") == []
    assert parse_labels("{invalid") == []
    assert parse_labels('{"label": "APP_PASS"}') == []


def test_line_item_supply_tagging_strictly_matches_supply_service(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    _seed_orders_and_inventory(db_session, now)

    mixed_order = OrderCache(
        o_id=9001,
        so_id="SO-MIXED-SUPPLY",
        status="WaitConfirm",
        pay_date=now - timedelta(hours=3, minutes=15),
        labels_json=_dump(["APP_PASS"]),
        items_json=_dump(
            [
                {"sku_id": "SKU-1001-BLK-L", "name": "正常有货", "qty": 2},
                {"sku_id": "SKU-1002-LOW", "name": "低库存", "qty": 1},
                {"sku_id": "SKU-1003-ZERO", "name": "零库存", "qty": 1},
                {"sku_id": "SKU-1004-OVER", "name": "超卖", "qty": 1},
                {"sku_id": "SKU-MISSING-INV", "name": "缺失库存", "qty": 1},
            ]
        ),
        synced_at=now,
    )
    runtime = SettingsService.get_runtime_settings(db_session, app_settings)
    inv_map = evaluate_inventory_map(
        db_session,
        ["SKU-1001-BLK-L", "SKU-1002-LOW", "SKU-1003-ZERO", "SKU-1004-OVER", "SKU-MISSING-INV"],
        runtime.low_stock_threshold,
    )

    summary = build_order_summary(mixed_order, inv_map, runtime, now=now)
    assert summary.is_released is True
    assert summary.has_out_of_stock is True
    assert summary.waiting_hours == 3.2
    assert summary.is_overdue is False
    assert summary.pay_date is not None
    assert summary.pay_date.utcoffset() == timedelta(hours=8)

    by_sku = {item.sku_id: item for item in summary.items}

    # Verify strict equivalence with supply_service.evaluate_supply
    for sku_id, qty, lock in [
        ("SKU-1001-BLK-L", 20, 3),
        ("SKU-1002-LOW", 5, 2),
        ("SKU-1003-ZERO", 4, 4),
        ("SKU-1004-OVER", 1, 3),
    ]:
        expected = evaluate_supply(qty, lock, runtime.low_stock_threshold)
        actual = by_sku[sku_id]
        assert actual.inventory_qty == expected.qty
        assert actual.inventory_order_lock == expected.order_lock
        assert actual.available == expected.available
        assert actual.in_stock is expected.in_stock
        assert actual.low_stock is expected.low_stock

    # Missing inventory must stay None (never fabricated as 0)
    missing = by_sku["SKU-MISSING-INV"]
    assert missing.inventory_qty is None
    assert missing.inventory_order_lock is None
    assert missing.available is None
    assert missing.in_stock is None
    assert missing.low_stock is None

    # Order containing ONLY missing-inventory SKU must not falsely set has_out_of_stock
    detail_missing_only = OrderService.get_order_detail(
        db_session, app_settings, o_id=1003, now=now
    )
    assert detail_missing_only.items[0].in_stock is None
    assert detail_missing_only.has_out_of_stock is False
    assert detail_missing_only.is_released is True


def test_build_order_summary_missing_pay_date_returns_none_waiting_hours(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    runtime = SettingsService.get_runtime_settings(db_session, app_settings)
    order = OrderCache(
        o_id=9002,
        so_id="SO-NO-PAYDATE",
        status="WaitOuterSent",
        pay_date=None,
        labels_json="[]",
        items_json="[]",
        synced_at=now,
    )
    summary = build_order_summary(order, {}, runtime, now=now)
    assert summary.pay_date is None
    assert summary.waiting_hours is None
    assert summary.is_overdue is False


# ---------------------------------------------------------------------------
# OrderService.list_orders
# ---------------------------------------------------------------------------


def test_list_orders_filters_by_status_keyword_sku_and_hours(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    _seed_orders_and_inventory(db_session, now)

    # Default ordering: pay_date DESC, o_id DESC
    all_orders = OrderService.list_orders(db_session, app_settings, page=1, page_size=20, now=now)
    assert all_orders.total == 9
    assert [o.o_id for o in all_orders.items] == [
        1001,
        1002,
        1005,
        1006,
        1007,
        1004,
        1003,
        1008,
        1009,
    ]

    # Status filter
    wait_confirm = OrderService.list_orders(
        db_session, app_settings, status="WaitConfirm", now=now
    )
    assert [o.o_id for o in wait_confirm.items] == [1001, 1002, 1003]

    # Keyword matching so_id (case-insensitive)
    by_so = OrderService.list_orders(db_session, app_settings, keyword="so-2026-0004", now=now)
    assert [o.o_id for o in by_so.items] == [1004]

    # Keyword matching o_id
    by_oid = OrderService.list_orders(db_session, app_settings, keyword="1008", now=now)
    assert [o.o_id for o in by_oid.items] == [1008]

    # Keyword matching item sku_id (case-insensitive)
    by_sku_kw = OrderService.list_orders(db_session, app_settings, keyword="sku-1002-low", now=now)
    assert [o.o_id for o in by_sku_kw.items] == [1001]

    # Keyword must NOT falsely match product name or JSON keys inside items_json
    no_false_name = OrderService.list_orders(db_session, app_settings, keyword="重磅短袖", now=now)
    assert no_false_name.total == 0
    no_false_key = OrderService.list_orders(db_session, app_settings, keyword="qty", now=now)
    assert no_false_key.total == 0

    # Exact sku_id filter must avoid prefix trap (SKU-1001 != SKU-1001-BLK-L)
    exact_prefix = OrderService.list_orders(db_session, app_settings, sku_id="SKU-1001", now=now)
    assert [o.o_id for o in exact_prefix.items] == [1005]

    exact_full = OrderService.list_orders(
        db_session, app_settings, sku_id="SKU-1003-ZERO", now=now
    )
    assert [o.o_id for o in exact_full.items] == [1002, 1007]

    # hours filter: pay_date >= cutoff OR jst_modified >= cutoff
    # 1001 (pay 2h), 1002 (pay 5h), 1004 (pay 36h, modified 2h -> included!)
    recent_6h = OrderService.list_orders(db_session, app_settings, hours=6, now=now)
    assert [o.o_id for o in recent_6h.items] == [1001, 1002, 1004]


def test_list_orders_only_overdue_only_shortage_and_accurate_pagination(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    _seed_orders_and_inventory(db_session, now)

    # only_overdue=True -> orders 1007 (30.5h), 1008 (52.0h), sorted pay_date DESC -> [1007, 1008]
    overdue_p1 = OrderService.list_orders(
        db_session, app_settings, only_overdue=True, page=1, page_size=1, now=now
    )
    assert overdue_p1.total == 2
    assert overdue_p1.has_more is True
    assert [o.o_id for o in overdue_p1.items] == [1007]
    assert overdue_p1.items[0].is_overdue is True

    overdue_p2 = OrderService.list_orders(
        db_session, app_settings, only_overdue=True, page=2, page_size=1, now=now
    )
    assert overdue_p2.total == 2
    assert overdue_p2.has_more is False
    assert [o.o_id for o in overdue_p2.items] == [1008]

    # only_shortage=True -> 1002 (SKU-1003-ZERO), 1007 (SKU-1003-ZERO), 1004 (SKU-1004-OVER)
    # Ordered by pay_date DESC: [1002, 1007, 1004]
    shortage_p1 = OrderService.list_orders(
        db_session, app_settings, only_shortage=True, page=1, page_size=2, now=now
    )
    assert shortage_p1.total == 3
    assert shortage_p1.has_more is True
    assert [o.o_id for o in shortage_p1.items] == [1002, 1007]
    assert all(o.has_out_of_stock is True for o in shortage_p1.items)

    shortage_p2 = OrderService.list_orders(
        db_session, app_settings, only_shortage=True, page=2, page_size=2, now=now
    )
    assert shortage_p2.total == 3
    assert shortage_p2.has_more is False
    assert [o.o_id for o in shortage_p2.items] == [1004]

    # Combined only_overdue + only_shortage -> only 1007
    both = OrderService.list_orders(
        db_session, app_settings, only_overdue=True, only_shortage=True, now=now
    )
    assert both.total == 1
    assert [o.o_id for o in both.items] == [1007]

    # Unfiltered pagination check
    unfiltered_p2 = OrderService.list_orders(
        db_session, app_settings, page=2, page_size=4, now=now
    )
    assert unfiltered_p2.total == 9
    assert unfiltered_p2.has_more is True
    assert len(unfiltered_p2.items) == 4

    # Validation checks
    with pytest.raises(BadRequestError):
        OrderService.list_orders(db_session, app_settings, page=0)
    with pytest.raises(BadRequestError):
        OrderService.list_orders(db_session, app_settings, page_size=0)
    with pytest.raises(BadRequestError):
        OrderService.list_orders(db_session, app_settings, hours=0)


# ---------------------------------------------------------------------------
# OrderService.list_overdue_supplier_orders
# ---------------------------------------------------------------------------


def test_list_overdue_supplier_orders_sorting_override_and_validation(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    _seed_orders_and_inventory(db_session, now)

    # Default threshold 24h -> 1008 (52.0h) before 1007 (30.5h); 1006 (24.0h) excluded
    default_res = OrderService.list_overdue_supplier_orders(
        db_session, app_settings, limit=50, now=now
    )
    assert default_res["overdue_hours"] == 24
    assert default_res["total"] == 2
    assert [o.o_id for o in default_res["items"]] == [1008, 1007]
    assert [o.waiting_hours for o in default_res["items"]] == [52.0, 30.5]
    assert all(o.is_overdue is True for o in default_res["items"])

    # Limit truncates items while preserving total
    limited_res = OrderService.list_overdue_supplier_orders(
        db_session, app_settings, limit=1, now=now
    )
    assert limited_res["total"] == 2
    assert [o.o_id for o in limited_res["items"]] == [1008]

    # Custom overdue_hours=12 override catches 1008 (52h), 1007 (30.5h), 1006 (24h), 1005 (18h)
    custom_res = OrderService.list_overdue_supplier_orders(
        db_session, app_settings, overdue_hours=12, limit=50, now=now
    )
    assert custom_res["overdue_hours"] == 12
    assert custom_res["total"] == 4
    assert [o.o_id for o in custom_res["items"]] == [1008, 1007, 1006, 1005]
    assert all(o.is_overdue is True for o in custom_res["items"])

    # Runtime settings override applies when overdue_hours is omitted
    SettingsService.update_runtime_settings(db_session, app_settings, supplier_overdue_hours=48)
    runtime_res = OrderService.list_overdue_supplier_orders(db_session, app_settings, now=now)
    assert runtime_res["overdue_hours"] == 48
    assert runtime_res["total"] == 1
    assert [o.o_id for o in runtime_res["items"]] == [1008]

    # Validation guards
    with pytest.raises(BadRequestError):
        OrderService.list_overdue_supplier_orders(db_session, app_settings, limit=0)
    with pytest.raises(BadRequestError):
        OrderService.list_overdue_supplier_orders(db_session, app_settings, limit=101)
    with pytest.raises(BadRequestError):
        OrderService.list_overdue_supplier_orders(db_session, app_settings, overdue_hours=0)


# ---------------------------------------------------------------------------
# OrderService.get_order_detail
# ---------------------------------------------------------------------------


def test_get_order_detail_lookup_and_errors(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    _seed_orders_and_inventory(db_session, now)

    by_oid = OrderService.get_order_detail(db_session, app_settings, o_id=1001, now=now)
    assert by_oid.o_id == 1001
    assert by_oid.so_id == "SO-2026-0001"
    assert len(by_oid.items) == 2
    assert by_oid.items[0].available == 17
    assert by_oid.items[1].low_stock is True

    by_soid = OrderService.get_order_detail(
        db_session, app_settings, so_id="SO-2026-0002", now=now
    )
    assert by_soid.o_id == 1002
    assert by_soid.has_out_of_stock is True

    # Missing both -> BadRequestError
    with pytest.raises(BadRequestError):
        OrderService.get_order_detail(db_session, app_settings)
    with pytest.raises(BadRequestError):
        OrderService.get_order_detail(db_session, app_settings, so_id="   ")

    # Nonexistent -> NotFoundError
    with pytest.raises(NotFoundError):
        OrderService.get_order_detail(db_session, app_settings, o_id=999999)
    with pytest.raises(NotFoundError):
        OrderService.get_order_detail(db_session, app_settings, so_id="SO-NONEXISTENT")

    # Mismatched o_id + so_id -> NotFoundError
    with pytest.raises(NotFoundError):
        OrderService.get_order_detail(db_session, app_settings, o_id=1001, so_id="SO-2026-0002")


# ---------------------------------------------------------------------------
# upsert_raw_order & OrderService.refresh_order
# ---------------------------------------------------------------------------


async def test_refresh_order_upserts_cache_and_returns_fresh_detail(
    db_session: Session,
    app_settings: Settings,
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    _seed_orders_and_inventory(db_session, now)

    # Update existing order 1001 from Jushuitan gateway (with comma-separated labels & "type" key)
    gateway = FakeOrderGateway(
        {
            "orders": [
                {
                    "o_id": 1001,
                    "so_id": "SO-2026-0001",
                    "shop_id": 101,
                    "shop_name": "官方旗舰店",
                    "type": "分销Plus",
                    "order_from": "drp-d",
                    "status": "WaitOuterSent",
                    "pay_date": "2026-12-25 10:00:00",  # +08:00 -> 2026-12-25T02:00:00Z (34h ago)
                    "labels": "APP_PASS,已核对",
                    "buyer_message": "请尽快发货",
                    "remark": "已审核放行",
                    "wms_co_id": 10023,
                    "lc_id": "SF",
                    "logistics_company": "顺丰速运",
                    "l_id": None,
                    "modified": "2026-12-26 19:50:00",
                    "items": [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 2,
                        },
                        {
                            "sku_id": "SKU-1003-ZERO",
                            "name": "水洗牛仔裤",
                            "properties_value": "蓝色;32",
                            "qty": 1,
                        },
                    ],
                }
            ]
        }
    )

    detail = await OrderService.refresh_order(
        db_session, app_settings, 1001, gateway, now=now
    )
    assert gateway.calls == [{"o_ids": [1001]}]
    assert detail.o_id == 1001
    assert detail.status == "WaitOuterSent"
    assert detail.order_type == "分销Plus"
    assert detail.labels == ["APP_PASS", "已核对"]
    assert detail.is_released is True
    assert detail.remark == "已审核放行"
    assert detail.lc_id == "SF"
    assert detail.waiting_hours == 34.0
    assert detail.is_overdue is True
    assert detail.has_out_of_stock is True
    assert [i.sku_id for i in detail.items] == ["SKU-1001-BLK-L", "SKU-1003-ZERO"]
    assert detail.items[0].available == 17
    assert detail.items[1].available == 0
    assert detail.items[1].in_stock is False

    # Verify order_cache row was updated durably
    cached = db_session.get(OrderCache, 1001)
    assert cached is not None
    assert cached.status == "WaitOuterSent"
    assert cached.remark == "已审核放行"
    assert cached.pay_date == datetime(2026, 12, 25, 2, 0, 0, tzinfo=UTC)
    assert cached.jst_modified == datetime(2026, 12, 26, 11, 50, 0, tzinfo=UTC)

    # Empty response from Jushuitan -> NotFoundError
    empty_gw = FakeOrderGateway({"orders": []})
    with pytest.raises(NotFoundError):
        await OrderService.refresh_order(db_session, app_settings, 888888, empty_gw)

    # Missing gateway -> BadRequestError
    with pytest.raises(BadRequestError):
        await OrderService.refresh_order(db_session, app_settings, 1001, None)

    # Corrupt raw order without o_id -> JstApiError
    with pytest.raises(JstApiError):
        upsert_raw_order(db_session, {"so_id": "SO-MISSING-OID"})
