"""Development-only local seed data module for APP_ENV=dev.

Populates realistic Chinese e-commerce distributor fixtures into the local cache tables
so MCP tools and REST endpoints can be exercised before live Jushuitan credentials exist.
Strictly prohibited outside APP_ENV=dev.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from typing import Any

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
    utc_now,
)
from app.db.session import create_session_factory, session_scope
from app.errors import ForbiddenError

__all__ = ["main", "seed_dev_data"]

_DEV_TOKEN_PLACEHOLDER_ACCESS = "dev-placeholder-jst-access-token"
_DEV_TOKEN_PLACEHOLDER_REFRESH = "dev-placeholder-jst-refresh-token"


def _dump_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _build_archives(synced_at: datetime) -> list[BaseArchiveCache]:
    archive_payloads: dict[str, list[dict[str, Any]]] = {
        "shops": [
            {
                "shop_id": 101,
                "shop_name": "官方旗舰店",
                "shop_site": "天猫",
                "enabled": True,
            },
            {
                "shop_id": 102,
                "shop_name": "拼多多专营店",
                "shop_site": "拼多多",
                "enabled": True,
            },
            {
                "shop_id": 103,
                "shop_name": "抖音服饰优选店",
                "shop_site": "抖音",
                "enabled": True,
            },
        ],
        "warehouses": [
            {
                "wms_co_id": 10023,
                "name": "杭州供销主仓",
                "status": "生效",
                "is_main": True,
            },
            {
                "wms_co_id": 10024,
                "name": "广州分销仓",
                "status": "生效",
                "is_main": False,
            },
            {
                "wms_co_id": 10025,
                "name": "义乌备货仓",
                "status": "生效",
                "is_main": False,
            },
        ],
        "logistics": [
            {"lc_id": "YTO", "name": "圆通速递", "enabled": True},
            {"lc_id": "SF", "name": "顺丰速运", "enabled": True},
            {"lc_id": "ZTO", "name": "中通快递", "enabled": True},
        ],
        "suppliers": [
            {
                "supplier_co_id": 20001,
                "supplier_name": "上游服装供销商A",
                "name": "上游服装供销商A",
                "wms_co_id": 10023,
                "status": "合作中",
            },
            {
                "supplier_co_id": 20002,
                "supplier_name": "上游服装供销商B",
                "name": "上游服装供销商B",
                "wms_co_id": 10024,
                "status": "合作中",
            },
            {
                "supplier_co_id": 20003,
                "supplier_name": "上游鞋服供销商C",
                "name": "上游鞋服供销商C",
                "wms_co_id": 10025,
                "status": "合作中",
            },
        ],
    }

    return [
        BaseArchiveCache(
            archive_type=archive_type,
            payload_json=_dump_json(records),
            synced_at=synced_at,
        )
        for archive_type, records in archive_payloads.items()
    ]


def _build_skus(now: datetime) -> list[SkuCache]:
    modified = now - timedelta(hours=1)
    sku_specs = [
        ("SKU-1001-BLK-L", "STYLE-1001", "纯棉重磅短袖", "黑色;L", "6901234567890"),
        ("SKU-1001-WHT-M", "STYLE-1001", "纯棉重磅短袖", "白色;M", "6901234567891"),
        ("SKU-1002-NVY-XL", "STYLE-1002", "美式复古连帽卫衣", "藏青色;XL", "6901234567892"),
        ("SKU-1002-GRY-L", "STYLE-1002", "美式复古连帽卫衣", "花灰色;L", "6901234567893"),
        ("SKU-1003-BLU-32", "STYLE-1003", "直筒水洗牛仔裤", "复古蓝;32", "6901234567894"),
        ("SKU-1004-KHK-M", "STYLE-1004", "工装防风夹克", "卡其色;M", "6901234567895"),
        # Intentionally omitted from inventory_cache to verify strict missing-inventory contract.
        ("SKU-1005-WHT-42", "STYLE-1005", "轻量透气跑鞋", "月岩白;42", "6901234567896"),
    ]

    return [
        SkuCache(
            sku_id=sku_id,
            i_id=i_id,
            name=name,
            properties_value=properties_value,
            barcode=barcode,
            enabled=True,
            pic_url=None,
            jst_modified=modified,
            synced_at=now,
        )
        for sku_id, i_id, name, properties_value, barcode in sku_specs
    ]


def _build_inventories(now: datetime) -> list[InventoryCache]:
    modified = now - timedelta(minutes=15)
    # (sku_id, qty, order_lock) -> available = qty - order_lock
    # Covers: normal in_stock, low_stock, zero stock, oversold.
    # SKU-1005-WHT-42 is intentionally excluded to test strict missing-inventory handling.
    inventory_specs = [
        ("SKU-1001-BLK-L", 20, 3),  # available=17 (in_stock)
        ("SKU-1001-WHT-M", 35, 5),  # available=30 (in_stock)
        ("SKU-1002-NVY-XL", 5, 2),  # available=3 (low_stock)
        ("SKU-1002-GRY-L", 8, 3),  # available=5 (low_stock boundary)
        ("SKU-1003-BLU-32", 4, 4),  # available=0 (out_of_stock)
        ("SKU-1004-KHK-M", 1, 3),  # available=-2 (oversold / out_of_stock)
    ]

    return [
        InventoryCache(
            sku_id=sku_id,
            qty=qty,
            order_lock=order_lock,
            available=qty - order_lock,
            jst_modified=modified,
            synced_at=now,
        )
        for sku_id, qty, order_lock in inventory_specs
    ]


def _build_orders(now: datetime, release_label: str) -> list[OrderCache]:
    return [
        # 1. WaitConfirm — all items in stock
        OrderCache(
            o_id=987654321,
            so_id="202612260001001",
            shop_id=101,
            shop_name="官方旗舰店",
            order_type="分销Plus",
            order_from="drp-d",
            status="WaitConfirm",
            pay_date=now - timedelta(hours=4),
            labels_json=_dump_json([]),
            buyer_message="麻烦尽快发",
            remark="",
            wms_co_id=10023,
            lc_id="YTO",
            logistics_company="圆通速递",
            l_id=None,
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1001-BLK-L",
                        "name": "纯棉重磅短袖",
                        "properties_value": "黑色;L",
                        "qty": 2,
                    },
                    {
                        "sku_id": "SKU-1002-NVY-XL",
                        "name": "美式复古连帽卫衣",
                        "properties_value": "藏青色;XL",
                        "qty": 1,
                    },
                ]
            ),
            jst_modified=now - timedelta(minutes=20),
            synced_at=now,
        ),
        # 2. WaitConfirm — contains shortage SKU (available=0)
        OrderCache(
            o_id=987654322,
            so_id="202612260001002",
            shop_id=102,
            shop_name="拼多多专营店",
            order_type="分销Plus",
            order_from="drp-d",
            status="WaitConfirm",
            pay_date=now - timedelta(hours=3),
            labels_json=_dump_json([]),
            buyer_message="周六前需要收到",
            remark="牛仔裤待确认上游补货",
            wms_co_id=10024,
            lc_id="ZTO",
            logistics_company="中通快递",
            l_id=None,
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1001-WHT-M",
                        "name": "纯棉重磅短袖",
                        "properties_value": "白色;M",
                        "qty": 1,
                    },
                    {
                        "sku_id": "SKU-1003-BLU-32",
                        "name": "直筒水洗牛仔裤",
                        "properties_value": "复古蓝;32",
                        "qty": 1,
                    },
                ]
            ),
            jst_modified=now - timedelta(minutes=18),
            synced_at=now,
        ),
        # 3. WaitConfirm — already carries APP_PASS release label
        OrderCache(
            o_id=987654323,
            so_id="202612260001003",
            shop_id=101,
            shop_name="官方旗舰店",
            order_type="分销Plus",
            order_from="drp-d",
            status="WaitConfirm",
            pay_date=now - timedelta(hours=2),
            labels_json=_dump_json([release_label]),
            buyer_message="",
            remark="已打放行标签，等待ERP自动审单",
            wms_co_id=10023,
            lc_id="SF",
            logistics_company="顺丰速运",
            l_id=None,
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1001-BLK-L",
                        "name": "纯棉重磅短袖",
                        "properties_value": "黑色;L",
                        "qty": 1,
                    }
                ]
            ),
            jst_modified=now - timedelta(minutes=10),
            synced_at=now,
        ),
        # 4. Question — exception order with oversold SKU
        OrderCache(
            o_id=987654324,
            so_id="202612260001004",
            shop_id=103,
            shop_name="抖音服饰优选店",
            order_type="分销Plus",
            order_from="drp-d",
            status="Question",
            pay_date=now - timedelta(hours=6),
            labels_json=_dump_json(["超卖拦截"]),
            buyer_message="请发顺丰",
            remark="夹克超卖缺货，已转异常待联系买家",
            wms_co_id=10024,
            lc_id="SF",
            logistics_company="顺丰速运",
            l_id=None,
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1004-KHK-M",
                        "name": "工装防风夹克",
                        "properties_value": "卡其色;M",
                        "qty": 2,
                    }
                ]
            ),
            jst_modified=now - timedelta(minutes=25),
            synced_at=now,
        ),
        # 5. WaitOuterSent — overdue > 30 hours
        OrderCache(
            o_id=987654325,
            so_id="202612260001005",
            shop_id=101,
            shop_name="官方旗舰店",
            order_type="分销Plus",
            order_from="drp-d",
            status="WaitOuterSent",
            pay_date=now - timedelta(hours=36),
            labels_json=_dump_json([release_label]),
            buyer_message="请尽快安排发货",
            remark="已推上游服装供销商A，超时未回传单号",
            wms_co_id=10023,
            lc_id="YTO",
            logistics_company="圆通速递",
            l_id=None,
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1002-GRY-L",
                        "name": "美式复古连帽卫衣",
                        "properties_value": "花灰色;L",
                        "qty": 1,
                    }
                ]
            ),
            jst_modified=now - timedelta(hours=1),
            synced_at=now,
        ),
        # 6. WaitOuterSent — within 2 hours (not overdue)
        OrderCache(
            o_id=987654326,
            so_id="202612260001006",
            shop_id=102,
            shop_name="拼多多专营店",
            order_type="分销Plus",
            order_from="drp-d",
            status="WaitOuterSent",
            pay_date=now - timedelta(hours=1, minutes=30),
            labels_json=_dump_json([release_label]),
            buyer_message="",
            remark="",
            wms_co_id=10023,
            lc_id="ZTO",
            logistics_company="中通快递",
            l_id=None,
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1001-WHT-M",
                        "name": "纯棉重磅短袖",
                        "properties_value": "白色;M",
                        "qty": 3,
                    }
                ]
            ),
            jst_modified=now - timedelta(minutes=12),
            synced_at=now,
        ),
        # 7. Sent — shipped order with tracking number l_id
        OrderCache(
            o_id=987654327,
            so_id="202612260001007",
            shop_id=103,
            shop_name="抖音服饰优选店",
            order_type="分销Plus",
            order_from="drp-d",
            status="Sent",
            pay_date=now - timedelta(hours=50),
            labels_json=_dump_json([release_label]),
            buyer_message="发圆通即可",
            remark="供销商已回传物流单号",
            wms_co_id=10023,
            lc_id="YTO",
            logistics_company="圆通速递",
            l_id="YT8839201948271",
            items_json=_dump_json(
                [
                    {
                        "sku_id": "SKU-1001-BLK-L",
                        "name": "纯棉重磅短袖",
                        "properties_value": "黑色;L",
                        "qty": 1,
                    }
                ]
            ),
            jst_modified=now - timedelta(hours=12),
            synced_at=now,
        ),
    ]


def seed_dev_data(
    db: Session,
    settings: Settings,
    *,
    force: bool = False,
) -> dict[str, int]:
    """Populate dev-only sample fixtures into local cache tables.

    Raises ForbiddenError if settings.app_env is not 'dev'.
    Idempotent by default: skips seeding when sku_cache already contains rows unless force=True.
    """
    if settings.app_env.lower() != "dev":
        raise ForbiddenError("Dev seed is strictly prohibited outside APP_ENV=dev")

    existing_sku_count = db.scalar(select(func.count()).select_from(SkuCache)) or 0
    if existing_sku_count > 0 and not force:
        return {
            "skipped": 1,
            "skus": 0,
            "inventories": 0,
            "orders": 0,
            "archives": 0,
        }

    now = utc_now()
    archives = _build_archives(now)
    skus = _build_skus(now)
    inventories = _build_inventories(now)
    orders = _build_orders(now, settings.default_release_label)

    for record in (*archives, *skus, *inventories, *orders):
        db.merge(record)

    if db.get(JstTokenState, 1) is None:
        db.add(
            JstTokenState(
                id=1,
                access_token=_DEV_TOKEN_PLACEHOLDER_ACCESS,
                refresh_token=_DEV_TOKEN_PLACEHOLDER_REFRESH,
                expires_at=now + timedelta(days=20),
                updated_at=now,
            )
        )

    db.commit()

    return {
        "skipped": 0,
        "skus": len(skus),
        "inventories": len(inventories),
        "orders": len(orders),
        "archives": len(archives),
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed local development fixtures (strictly restricted to APP_ENV=dev).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-upsert seed records even if sku_cache already contains data.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m app.cli.dev_seed`` and ``python -m app.dev_seed``."""
    args = _parse_args(argv)
    settings = get_settings()
    if settings.app_env.lower() != "dev":
        print(
            "ERROR: Dev seed is strictly prohibited outside APP_ENV=dev "
            f"(current APP_ENV={settings.app_env!r}).",
            file=sys.stderr,
        )
        return 1

    engine = create_db_engine(settings.database_url)
    try:
        Base.metadata.create_all(bind=engine)
        session_factory = create_session_factory(engine)
        with session_scope(session_factory) as db:
            summary = seed_dev_data(db, settings, force=args.force)
    finally:
        engine.dispose()

    print(f"Dev seed completed: {json.dumps(summary, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
