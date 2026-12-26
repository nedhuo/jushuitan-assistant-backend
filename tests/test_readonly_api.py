"""Contract tests for Stage 2 read-only REST APIs (dashboard, supply, orders, archives)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import User, utc_now
from app.db.session import create_session_factory
from app.dev_seed import seed_dev_data
from app.main import create_app
from app.services.auth_service import hash_password


class FakeRefreshGateway:
    """Stub gateway for single-SKU and single-order realtime refresh routes."""

    async def query_inventory(
        self, *, sku_ids: list[str] | None = None, **_: Any
    ) -> dict[str, Any]:
        return {
            "has_next": False,
            "inventorys": [
                {
                    "sku_id": (sku_ids or ["SKU-1001-BLK-L"])[0],
                    "qty": 99,
                    "order_lock": 4,
                    "modified": "2026-12-26 19:00:00",
                }
            ],
        }

    async def query_orders(self, *, o_ids: list[int] | None = None, **_: Any) -> dict[str, Any]:
        o_id = (o_ids or [987654321])[0]
        return {
            "has_next": False,
            "orders": [
                {
                    "o_id": o_id,
                    "so_id": "202612260001001",
                    "shop_id": 101,
                    "shop_name": "官方旗舰店",
                    "type": "分销Plus",
                    "order_from": "drp-d",
                    "status": "WaitOuterSent",
                    "pay_date": "2026-12-26 15:10:00",
                    "labels": ["APP_PASS"],
                    "buyer_message": "加急",
                    "remark": "已刷新",
                    "wms_co_id": 10023,
                    "lc_id": "SF",
                    "logistics_company": "顺丰速运",
                    "l_id": None,
                    "items": [
                        {
                            "sku_id": "SKU-1001-BLK-L",
                            "name": "纯棉重磅短袖",
                            "properties_value": "黑色;L",
                            "qty": 2,
                        }
                    ],
                    "modified": "2026-12-26 19:05:00",
                }
            ],
        }


def _build_client_and_headers():
    settings = Settings(
        app_env="dev",
        database_url="sqlite:///:memory:",
        jwt_secret_key="test-jwt-secret-key-at-least-32-bytes-long",
        scheduler_enabled=False,
        dev_mock_mode=False,
    )
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        seed_dev_data(db, settings)
        db.add(
            User(
                username="viewer1",
                password_hash=hash_password("ViewerPass123!"),
                role="viewer",
                is_active=True,
                created_at=utc_now(),
            )
        )
        db.commit()
    app = create_app(
        settings=settings,
        session_factory=session_factory,
        gateway=FakeRefreshGateway(),
        start_scheduler=False,
    )
    return app


def test_readonly_endpoints_require_auth() -> None:
    app = _build_client_and_headers()
    with TestClient(app) as client:
        for path in (
            "/api/v1/dashboard",
            "/api/v1/supply/skus",
            "/api/v1/orders",
            "/api/v1/archives/warehouses",
            "/api/v1/archives/logistics",
            "/api/v1/archives/suppliers",
        ):
            assert client.get(path).status_code == 401


def test_viewer_can_read_dashboard_supply_orders_and_archives() -> None:
    app = _build_client_and_headers()
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "viewer1", "password": "ViewerPass123!"},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        # 1. Dashboard
        dash = client.get("/api/v1/dashboard", headers=headers)
        assert dash.status_code == 200
        d = dash.json()
        assert d["wait_confirm_count"] >= 2
        assert d["question_count"] >= 1
        assert d["overdue_supplier_count"] >= 1
        assert d["out_of_stock_sku_count"] >= 2
        assert d["wait_confirm_with_shortage_count"] >= 1
        assert d["release_label"] == "APP_PASS"
        assert d["supplier_overdue_hours"] == 24
        assert d["jst_token_remaining_days"] is not None

        # 2. Supply list + detail + realtime refresh
        skus = client.get(
            "/api/v1/supply/skus",
            params={"keyword": "纯棉", "stock_status": "in_stock"},
            headers=headers,
        )
        assert skus.status_code == 200
        sku_items = skus.json()["items"]
        assert len(sku_items) >= 1
        target_sku = sku_items[0]["sku_id"]

        detail = client.get(f"/api/v1/supply/skus/{target_sku}", headers=headers)
        assert detail.status_code == 200
        assert "related_orders" in detail.json()

        refreshed = client.post(f"/api/v1/supply/skus/{target_sku}/refresh", headers=headers)
        assert refreshed.status_code == 200
        assert refreshed.json()["qty"] == 99
        assert refreshed.json()["order_lock"] == 4
        assert refreshed.json()["available"] == 95

        # 3. Orders list + detail + realtime refresh
        orders = client.get(
            "/api/v1/orders",
            params={"status": "WaitConfirm", "only_shortage": "true"},
            headers=headers,
        )
        assert orders.status_code == 200
        assert orders.json()["total"] >= 1
        assert all(o["has_out_of_stock"] is True for o in orders.json()["items"])

        first_oid = orders.json()["items"][0]["o_id"]
        odetail = client.get(f"/api/v1/orders/{first_oid}", headers=headers)
        assert odetail.status_code == 200
        assert odetail.json()["o_id"] == first_oid

        oref = client.post(f"/api/v1/orders/{first_oid}/refresh", headers=headers)
        assert oref.status_code == 200
        assert oref.json()["status"] == "WaitOuterSent"
        assert oref.json()["is_released"] is True

        # 4. Archives
        for kind in ("warehouses", "logistics", "suppliers"):
            r = client.get(f"/api/v1/archives/{kind}", headers=headers)
            assert r.status_code == 200
            assert len(r.json()["items"]) >= 1
            assert r.json()["synced_at"] is not None
