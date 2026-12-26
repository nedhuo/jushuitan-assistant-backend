"""Tests for SyncService (time window slicing, backfill, incremental sync) and APScheduler setup."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import BaseArchiveCache, InventoryCache, OrderCache, SkuCache
from app.db.session import create_session_factory, session_scope
from app.errors import BadRequestError, JstApiError
from app.jushuitan.token_manager import JstTokenManager, TokenInfo
from app.scheduler import (
    JOB_REFRESH_JST_TOKEN,
    JOB_SYNC_ARCHIVES,
    JOB_SYNC_INVENTORY,
    JOB_SYNC_ORDERS,
    JOB_SYNC_SKUS,
    build_scheduler,
)
from app.services.settings_service import SettingsService
from app.services.sync_service import (
    SyncService,
    format_jst_time,
    parse_jst_time,
    slice_time_windows,
)


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "sync_initial_order_days": 14,
        "sync_initial_sku_days": 30,
        "scheduler_enabled": True,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


def _make_session_factory() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


class FakeGateway:
    """In-memory stub for JushuitanGateway recording all calls and returning scripted pages."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.shops_pages: dict[int, dict[str, Any]] = {}
        self.warehouses_pages: dict[int, dict[str, Any]] = {}
        self.logistics_pages: dict[int, dict[str, Any]] = {}
        self.suppliers_pages: dict[int, dict[str, Any]] = {}
        self.suppliers_error: Exception | None = None
        self.sku_handler: Any = None
        self.inventory_handler: Any = None
        self.order_handler: Any = None

    async def query_shops(self, *, page_index: int = 1, page_size: int = 100) -> dict[str, Any]:
        self.calls.append(("query_shops", {"page_index": page_index, "page_size": page_size}))
        return self.shops_pages.get(page_index, {"datas": [], "has_next": False})

    async def query_warehouses(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        self.calls.append(("query_warehouses", {"page_index": page_index, "page_size": page_size}))
        return self.warehouses_pages.get(page_index, {"datas": [], "has_next": False})

    async def query_logistics_companies(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        self.calls.append(
            ("query_logistics_companies", {"page_index": page_index, "page_size": page_size})
        )
        return self.logistics_pages.get(page_index, {"datas": [], "has_next": False})

    async def query_suppliers(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        self.calls.append(("query_suppliers", {"page_index": page_index, "page_size": page_size}))
        if self.suppliers_error is not None:
            raise self.suppliers_error
        return self.suppliers_pages.get(page_index, {"datas": [], "has_next": False})

    async def query_skus(
        self,
        *,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        sku_ids: list[str] | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        params = {
            "modified_begin": modified_begin,
            "modified_end": modified_end,
            "sku_ids": sku_ids,
            "page_index": page_index,
            "page_size": page_size,
        }
        self.calls.append(("query_skus", params))
        if self.sku_handler is not None:
            result = self.sku_handler(params)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return {"datas": [], "has_next": False}

    async def query_inventory(
        self,
        *,
        sku_ids: list[str] | None = None,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        params = {
            "sku_ids": sku_ids,
            "modified_begin": modified_begin,
            "modified_end": modified_end,
            "page_index": page_index,
            "page_size": page_size,
        }
        self.calls.append(("query_inventory", params))
        if self.inventory_handler is not None:
            result = self.inventory_handler(params)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return {"inventorys": [], "has_next": False}

    async def query_orders(
        self,
        *,
        modified_begin: str | None = None,
        modified_end: str | None = None,
        status: str | None = None,
        o_ids: list[int] | None = None,
        so_ids: list[str] | None = None,
        page_index: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        params = {
            "modified_begin": modified_begin,
            "modified_end": modified_end,
            "status": status,
            "o_ids": o_ids,
            "so_ids": so_ids,
            "page_index": page_index,
            "page_size": page_size,
        }
        self.calls.append(("query_orders", params))
        if self.order_handler is not None:
            result = self.order_handler(params)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return {"orders": [], "has_next": False}


def test_slice_time_windows_14_30_and_less_than_7_days() -> None:
    base = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)

    # 14 days -> 2 exact 7-day contiguous windows
    w14 = slice_time_windows(base, base + timedelta(days=14), max_days=7)
    assert len(w14) == 2
    assert w14[0] == (base, base + timedelta(days=7))
    assert w14[1] == (base + timedelta(days=7), base + timedelta(days=14))
    assert all((end - start) <= timedelta(days=7) for start, end in w14)

    # 30 days -> 5 contiguous windows (7, 7, 7, 7, 2)
    w30 = slice_time_windows(base, base + timedelta(days=30), max_days=7)
    assert len(w30) == 5
    assert w30[0][0] == base
    assert w30[-1][1] == base + timedelta(days=30)
    assert [end - start for start, end in w30] == [
        timedelta(days=7),
        timedelta(days=7),
        timedelta(days=7),
        timedelta(days=7),
        timedelta(days=2),
    ]
    for prev, curr in zip(w30, w30[1:], strict=False):
        assert prev[1] == curr[0]

    # < 7 days -> 1 window
    w3 = slice_time_windows(base, base + timedelta(days=3, hours=5), max_days=7)
    assert w3 == [(base, base + timedelta(days=3, hours=5))]

    # Equal start and end -> 1 zero-length window
    assert slice_time_windows(base, base, max_days=7) == [(base, base)]

    # Invalid inputs
    with pytest.raises(ValueError):
        slice_time_windows(base + timedelta(days=1), base)
    with pytest.raises(ValueError):
        slice_time_windows(base, base + timedelta(days=1), max_days=0)


def test_jst_time_format_and_parse() -> None:
    utc_dt = datetime(2026, 12, 26, 7, 10, 30, tzinfo=UTC)
    assert format_jst_time(utc_dt) == "2026-12-26 15:10:30"

    parsed_jst = parse_jst_time("2026-12-26 15:10:30")
    assert parsed_jst == utc_dt

    parsed_iso_offset = parse_jst_time("2026-12-26T15:10:30+08:00")
    assert parsed_iso_offset == utc_dt

    parsed_iso_z = parse_jst_time("2026-12-26T07:10:30Z")
    assert parsed_iso_z == utc_dt

    assert parse_jst_time(None) is None
    assert parse_jst_time("   ") is None


async def test_cold_start_sku_backfill_cursor_and_incremental_overlap_upsert() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings(sync_initial_sku_days=30)
    gateway = FakeGateway()

    t0 = datetime(2026, 12, 26, 4, 0, 0, tzinfo=UTC)  # 2026-12-26 12:00:00 +08:00
    current_time = [t0]
    phase = ["cold"]

    def sku_handler(params: dict[str, Any]) -> dict[str, Any]:
        # Cold-start returns SKU-1 on the final window; incremental updates SKU-1 and adds SKU-2.
        if phase[0] == "cold":
            if params["modified_end"] != format_jst_time(t0):
                return {"datas": [], "has_next": False}
            return {
                "datas": [
                    {
                        "sku_id": "SKU-1001",
                        "i_id": "STYLE-1001",
                        "name": "纯棉短袖（旧名）",
                        "properties_value": "黑色;L",
                        "sku_code": "6900001",
                        "enabled": 1,
                        "pic": "https://img.example.com/1.jpg",
                        "modified": "2026-12-26 11:55:00",
                    }
                ],
                "has_next": False,
            }
        return {
            "datas": [
                {
                    "sku_id": "SKU-1001",
                    "i_id": "STYLE-1001",
                    "name": "纯棉短袖（新名）",
                    "properties_value": "黑色;L",
                    "barcode": "6900001-NEW",
                    "enabled": True,
                    "pic_url": "https://img.example.com/1-new.jpg",
                    "modified": "2026-12-26 12:02:00",
                },
                {
                    "sku_id": "SKU-1002",
                    "i_id": "STYLE-1002",
                    "name": "连帽卫衣",
                    "properties_value": "灰色;M",
                    "barcode": "6900002",
                    "enabled": 0,
                    "modified": "2026-12-26 12:04:00",
                },
            ],
            "has_next": False,
        }

    gateway.sku_handler = sku_handler
    service = SyncService(session_factory, settings, gateway, now_fn=lambda: current_time[0])

    # Cold start: 30 days -> 5 sliced windows (<= 7 days each)
    cold_count = await service.sync_skus()
    assert cold_count == 1
    cold_calls = [params for name, params in gateway.calls if name == "query_skus"]
    assert len(cold_calls) == 5
    assert cold_calls[0]["modified_begin"] == format_jst_time(t0 - timedelta(days=30))
    assert cold_calls[-1]["modified_end"] == format_jst_time(t0)

    with session_scope(session_factory) as session:
        cursor = SettingsService.get_sync_cursor(session, "skus")
        assert cursor == t0
        sku1 = session.get(SkuCache, "SKU-1001")
        assert sku1 is not None
        assert sku1.name == "纯棉短袖（旧名）"
        assert sku1.barcode == "6900001"
        assert sku1.pic_url == "https://img.example.com/1.jpg"
        assert sku1.enabled is True

    # Incremental sync 5 minutes later -> 1 window with 60-second overlap
    gateway.calls.clear()
    phase[0] = "incremental"
    t1 = t0 + timedelta(minutes=5)
    current_time[0] = t1

    inc_count = await service.sync_skus()
    assert inc_count == 2
    inc_calls = [params for name, params in gateway.calls if name == "query_skus"]
    assert len(inc_calls) == 1
    assert inc_calls[0]["modified_begin"] == format_jst_time(t0 - timedelta(seconds=60))
    assert inc_calls[0]["modified_end"] == format_jst_time(t1)

    with session_scope(session_factory) as session:
        assert SettingsService.get_sync_cursor(session, "skus") == t1
        rows = session.scalars(select(SkuCache).order_by(SkuCache.sku_id.asc())).all()
        assert [row.sku_id for row in rows] == ["SKU-1001", "SKU-1002"]
        assert rows[0].name == "纯棉短袖（新名）"
        assert rows[0].barcode == "6900001-NEW"
        assert rows[0].pic_url == "https://img.example.com/1-new.jpg"
        assert rows[1].enabled is False


async def test_sync_inventory_computes_available_and_paginates() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings(sync_initial_sku_days=5)
    gateway = FakeGateway()
    now = datetime(2026, 12, 26, 8, 0, 0, tzinfo=UTC)

    def inventory_handler(params: dict[str, Any]) -> dict[str, Any]:
        assert "wms_co_id" not in params
        if params["page_index"] == 1:
            return {
                "inventorys": [
                    {
                        "sku_id": "SKU-IN-STOCK",
                        "qty": 20,
                        "order_lock": 3,
                        "virtual_qty": 999,  # Must be ignored
                        "purchase_qty": 500,  # Must be ignored
                        "modified": "2026-12-26 15:50:00",
                    },
                    {
                        "sku_id": "SKU-ZERO",
                        "qty": 4,
                        "order_lock": 4,
                        "modified": "2026-12-26 15:51:00",
                    },
                ],
                "has_next": True,
            }
        return {
            "inventorys": [
                {
                    "sku_id": "SKU-OVERSOLD",
                    "qty": 1,
                    "order_lock": 3,
                    "modified": "2026-12-26 15:52:00",
                }
            ],
            "has_next": False,
        }

    gateway.inventory_handler = inventory_handler
    service = SyncService(session_factory, settings, gateway, now_fn=lambda: now)

    count = await service.sync_inventory()
    assert count == 3

    inv_calls = [params for name, params in gateway.calls if name == "query_inventory"]
    assert [call["page_index"] for call in inv_calls] == [1, 2]
    assert all(call["page_size"] == 100 for call in inv_calls)

    with session_scope(session_factory) as session:
        assert SettingsService.get_sync_cursor(session, "inventory") == now
        in_stock = session.get(InventoryCache, "SKU-IN-STOCK")
        zero = session.get(InventoryCache, "SKU-ZERO")
        oversold = session.get(InventoryCache, "SKU-OVERSOLD")
        assert in_stock is not None
        assert (in_stock.qty, in_stock.order_lock, in_stock.available) == (20, 3, 17)
        assert zero is not None
        assert (zero.qty, zero.order_lock, zero.available) == (4, 4, 0)
        assert oversold is not None
        assert (oversold.qty, oversold.order_lock, oversold.available) == (1, 3, -2)


async def test_sync_archives_degrades_gracefully_on_suppliers_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()
    gateway = FakeGateway()
    now = datetime(2026, 12, 26, 9, 0, 0, tzinfo=UTC)

    gateway.shops_pages = {
        1: {"datas": [{"shop_id": 101, "shop_name": "旗舰店"}], "has_next": True},
        2: {"datas": [{"shop_id": 102, "shop_name": "拼多多店"}], "has_next": False},
    }
    gateway.warehouses_pages = {
        1: {"datas": [{"wms_co_id": 10023, "name": "杭州供销仓"}], "has_next": False},
    }
    gateway.logistics_pages = {
        1: {"datas": [{"lc_id": "SF", "name": "顺丰速运"}], "has_next": False},
    }
    gateway.suppliers_error = JstApiError(
        message="无权访问供销商接口",
        detail={
            "jst_code": 40301,
            "path": "/open/api/drp/inneropen/partner/channel/querymysupplier",
        },
    )

    service = SyncService(session_factory, settings, gateway, now_fn=lambda: now)

    with caplog.at_level(logging.WARNING):
        counts = await service.sync_archives()

    assert counts == {"shops": 2, "warehouses": 1, "logistics": 1, "suppliers": 0}
    assert any("Suppliers archive sync failed" in rec.getMessage() for rec in caplog.records)

    with session_scope(session_factory) as session:
        shops_row = session.get(BaseArchiveCache, "shops")
        wh_row = session.get(BaseArchiveCache, "warehouses")
        lc_row = session.get(BaseArchiveCache, "logistics")
        sup_row = session.get(BaseArchiveCache, "suppliers")

        assert shops_row is not None
        assert len(json.loads(shops_row.payload_json)) == 2
        assert wh_row is not None
        assert json.loads(wh_row.payload_json)[0]["wms_co_id"] == 10023
        assert lc_row is not None
        assert json.loads(lc_row.payload_json)[0]["lc_id"] == "SF"
        assert sup_row is None


async def test_sync_orders_parses_labels_items_dates_and_upserts() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings(sync_initial_order_days=14)
    gateway = FakeGateway()
    t0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    current_time = [t0]

    call_phase = ["first"]

    def order_handler(params: dict[str, Any]) -> dict[str, Any]:
        if call_phase[0] == "first":
            if params["modified_end"] != format_jst_time(t0):
                return {"orders": [], "has_next": False}
            return {
                "orders": [
                    {
                        "o_id": 987654321,
                        "so_id": "202612260001999",
                        "shop_id": 101,
                        "shop_name": "官方旗舰店",
                        "type": "分销Plus",
                        "order_from": "drp-d",
                        "status": "WaitConfirm",
                        "pay_date": "2026-12-26 15:10:00",
                        "labels": "加急, 首单",
                        "buyer_message": "麻烦尽快发",
                        "remark": "待审",
                        "wms_co_id": 10023,
                        "lc_id": "YTO",
                        "logistics_company": "圆通速递",
                        "l_id": None,
                        "modified": "2026-12-26 17:55:00",
                        "items": [
                            {
                                "sku_id": "SKU-1001-BLK-L",
                                "name": "纯棉重磅短袖",
                                "properties_value": "黑色;L",
                                "qty": 2,
                                "oi_id": 55501,
                            }
                        ],
                    }
                ],
                "has_next": False,
            }

        return {
            "orders": [
                {
                    "o_id": 987654321,
                    "so_id": "202612260001999",
                    "shop_id": 101,
                    "shop_name": "官方旗舰店",
                    "order_type": "分销Plus",
                    "order_from": "drp-d",
                    "status": "WaitOuterSent",
                    "pay_date": "2026-12-26 15:10:00",
                    "labels": ["加急", "APP_PASS"],
                    "buyer_message": "麻烦尽快发",
                    "remark": "已放行推单",
                    "wms_co_id": 10023,
                    "lc_id": "SF",
                    "logistics_company": "顺丰速运",
                    "l_id": "SF1234567890",
                    "modified": "2026-12-26 18:02:00",
                    "items": [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 2,
                        }
                    ],
                }
            ],
            "has_next": False,
        }

    gateway.order_handler = order_handler
    service = SyncService(session_factory, settings, gateway, now_fn=lambda: current_time[0])

    # Cold start: 14 days -> 2 windows
    assert await service.sync_orders() == 1
    order_calls = [params for name, params in gateway.calls if name == "query_orders"]
    assert len(order_calls) == 2

    with session_scope(session_factory) as session:
        order = session.get(OrderCache, 987654321)
        assert order is not None
        assert order.so_id == "202612260001999"
        assert order.order_type == "分销Plus"
        assert order.status == "WaitConfirm"
        assert order.pay_date == datetime(2026, 12, 26, 7, 10, 0, tzinfo=UTC)
        assert order.jst_modified == datetime(2026, 12, 26, 9, 55, 0, tzinfo=UTC)
        assert json.loads(order.labels_json) == ["加急", "首单"]
        items = json.loads(order.items_json)
        assert len(items) == 1
        assert items[0]["sku_id"] == "SKU-1001-BLK-L"
        assert items[0]["qty"] == 2

    # Incremental update -> clean upsert without duplicates
    call_phase[0] = "second"
    current_time[0] = t0 + timedelta(minutes=2)
    assert await service.sync_orders() == 1

    with session_scope(session_factory) as session:
        all_orders = session.scalars(select(OrderCache)).all()
        assert len(all_orders) == 1
        updated = all_orders[0]
        assert updated.status == "WaitOuterSent"
        assert json.loads(updated.labels_json) == ["加急", "APP_PASS"]
        assert updated.lc_id == "SF"
        assert updated.logistics_company == "顺丰速运"
        assert updated.l_id == "SF1234567890"
        assert updated.remark == "已放行推单"


async def test_backfill_validation_sync_scope_and_domain_lock() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings(sync_initial_order_days=3, sync_initial_sku_days=3)
    gateway = FakeGateway()
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)

    active_inventory_runs = 0
    max_concurrent_inventory_runs = 0

    async def slow_inventory_handler(_params: dict[str, Any]) -> dict[str, Any]:
        nonlocal active_inventory_runs, max_concurrent_inventory_runs
        active_inventory_runs += 1
        max_concurrent_inventory_runs = max(max_concurrent_inventory_runs, active_inventory_runs)
        await asyncio.sleep(0.03)
        active_inventory_runs -= 1
        return {"inventorys": [], "has_next": False}

    gateway.inventory_handler = slow_inventory_handler
    service = SyncService(session_factory, settings, gateway, now_fn=lambda: now)

    with pytest.raises(BadRequestError):
        await service.backfill_history("orders", 0)
    with pytest.raises(BadRequestError):
        await service.backfill_history("orders", 366)
    with pytest.raises(BadRequestError):
        await service.backfill_history("orders", True)  # type: ignore[arg-type]

    # Concurrent calls on same domain serialize via per-domain asyncio.Lock
    await asyncio.gather(service.sync_inventory(), service.sync_inventory())
    assert max_concurrent_inventory_runs == 1

    # sync_scope("all") covers all four domains
    summary = await service.sync_scope("all")
    assert set(summary.keys()) == {"archives", "skus", "inventory", "orders"}
    assert summary["archives"] == {"shops": 0, "warehouses": 0, "logistics": 0, "suppliers": 0}


async def test_build_scheduler_registers_all_five_jobs_and_isolates_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()
    gateway = FakeGateway()
    sync_service = SyncService(session_factory, settings, gateway)
    token_manager = JstTokenManager(session_factory, settings)

    scheduler = build_scheduler(sync_service, token_manager, settings)
    jobs = {job.id: job for job in scheduler.get_jobs()}

    expected_intervals = {
        JOB_SYNC_ARCHIVES: timedelta(hours=6),
        JOB_SYNC_SKUS: timedelta(minutes=10),
        JOB_SYNC_INVENTORY: timedelta(minutes=3),
        JOB_SYNC_ORDERS: timedelta(minutes=2),
        JOB_REFRESH_JST_TOKEN: timedelta(hours=12),
    }

    assert set(jobs.keys()) == set(expected_intervals.keys())
    for job_id, expected_interval in expected_intervals.items():
        job = jobs[job_id]
        assert job.coalesce is True
        assert job.max_instances == 1
        assert isinstance(job.trigger, IntervalTrigger)
        assert job.trigger.interval == expected_interval

    # Verify job wrappers catch exceptions without crashing and never leak tokens in logs
    async def failing_sync_orders() -> int:
        raise JstApiError("上游超时", detail={"path": "/open/orders/single/query"})

    secret_token = "SUPER_SECRET_TOKEN_SHOULD_NOT_APPEAR"

    async def fake_refresh_if_needed() -> TokenInfo:
        return TokenInfo(
            access_token=secret_token,
            refresh_token="SUPER_SECRET_REFRESH",
            expires_at=datetime(2027, 1, 20, tzinfo=UTC),
            updated_at=datetime(2026, 12, 26, tzinfo=UTC),
        )

    sync_service.sync_orders = failing_sync_orders  # type: ignore[method-assign]
    token_manager.refresh_if_needed = fake_refresh_if_needed  # type: ignore[method-assign]

    with caplog.at_level(logging.DEBUG):
        await jobs[JOB_SYNC_ORDERS].func()
        await jobs[JOB_REFRESH_JST_TOKEN].func()

    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "Scheduled job sync_orders failed" in combined_logs
    assert secret_token not in combined_logs
    assert "SUPER_SECRET_REFRESH" not in combined_logs
