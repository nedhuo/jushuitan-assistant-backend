"""End-to-end API and service tests for S3-T3 & S3-T5 audited order write operations."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import AuditLog, InventoryCache, OrderCache, SkuCache, User, utc_now
from app.db.session import create_session_factory
from app.errors import JstApiError
from app.main import create_app
from app.services.audit_service import parse_payload
from app.services.auth_service import hash_password
from app.services.order_service import OrderService


@dataclass
class RecordingOrderGateway:
    """Fake Jushuitan gateway recording every call in order and returning mutable order state."""

    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    fail_on: dict[str, Exception] = field(default_factory=dict)
    remote_orders: dict[int, dict[str, Any]] = field(default_factory=dict)

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail_on:
            raise self.fail_on[method]

    async def query_orders(
        self, *, o_ids: list[int] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self.calls.append(("query_orders", {"o_ids": o_ids, **kwargs}))
        self._maybe_fail("query_orders")
        orders = [
            dict(self.remote_orders[o_id])
            for o_id in (o_ids or [])
            if o_id in self.remote_orders
        ]
        return {"has_next": False, "orders": orders}

    async def upload_order_label(
        self, *, o_id: int, labels: list[str], action_type: int = 1
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "upload_order_label",
                {"o_id": o_id, "labels": list(labels), "action_type": action_type},
            )
        )
        self._maybe_fail("upload_order_label")
        if o_id in self.remote_orders:
            existing = list(self.remote_orders[o_id].get("labels", []))
            for label in labels:
                if label not in existing:
                    existing.append(label)
            self.remote_orders[o_id]["labels"] = existing
            self.remote_orders[o_id]["status"] = "WaitOuterSent"
        return {"code": 0, "msg": "执行成功"}

    async def mark_order_exception(
        self,
        *,
        o_id: int,
        question_type: str = "手工转异常",
        question_desc: str = "",
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "mark_order_exception",
                {
                    "o_id": o_id,
                    "question_type": question_type,
                    "question_desc": question_desc,
                },
            )
        )
        self._maybe_fail("mark_order_exception")
        if o_id in self.remote_orders:
            self.remote_orders[o_id]["status"] = "Question"
        return {"code": 0, "msg": "执行成功"}

    async def update_order_remark(
        self, *, o_id: int, remark: str, is_append: bool = True
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "update_order_remark",
                {"o_id": o_id, "remark": remark, "is_append": is_append},
            )
        )
        self._maybe_fail("update_order_remark")
        if o_id in self.remote_orders:
            self.remote_orders[o_id]["remark"] = remark
        return {"code": 0, "msg": "执行成功"}

    async def modify_order_warehouse(self, *, o_id: int, wms_co_id: int) -> dict[str, Any]:
        self.calls.append(
            ("modify_order_warehouse", {"o_id": o_id, "wms_co_id": wms_co_id})
        )
        self._maybe_fail("modify_order_warehouse")
        if o_id in self.remote_orders:
            self.remote_orders[o_id]["wms_co_id"] = wms_co_id
        return {"code": 0, "msg": "执行成功"}

    async def modify_order_logistics(self, *, o_id: int, lc_id: str) -> dict[str, Any]:
        self.calls.append(("modify_order_logistics", {"o_id": o_id, "lc_id": lc_id}))
        self._maybe_fail("modify_order_logistics")
        if o_id in self.remote_orders:
            self.remote_orders[o_id]["lc_id"] = lc_id
            self.remote_orders[o_id]["logistics_company"] = f"物流-{lc_id}"
        return {"code": 0, "msg": "执行成功"}

    async def cancel_order(
        self, *, o_id: int, cancel_type: str = "买家取消", remark: str = ""
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "cancel_order",
                {"o_id": o_id, "cancel_type": cancel_type, "remark": remark},
            )
        )
        self._maybe_fail("cancel_order")
        if o_id in self.remote_orders:
            self.remote_orders[o_id]["status"] = "Cancelled"
            self.remote_orders[o_id]["remark"] = remark
        return {"code": 0, "msg": "执行成功"}


def _seed_order(
    db: Session,
    gateway: RecordingOrderGateway,
    *,
    o_id: int,
    status: str = "WaitConfirm",
    labels: list[str] | None = None,
    sku_id: str = "SKU-IN-STOCK",
    remark: str = "",
    wms_co_id: int = 10023,
    lc_id: str = "YTO",
) -> OrderCache:
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    label_list = list(labels or [])
    items = [
        {
            "sku_id": sku_id,
            "name": f"测试商品-{sku_id}",
            "properties_value": "黑色;L",
            "qty": 2,
        }
    ]
    order = OrderCache(
        o_id=o_id,
        so_id=f"SO-{o_id}",
        shop_id=101,
        shop_name="官方旗舰店",
        order_type="分销Plus",
        order_from="drp-d",
        status=status,
        pay_date=now,
        labels_json=json.dumps(label_list, ensure_ascii=False),
        buyer_message="请尽快发货",
        remark=remark,
        wms_co_id=wms_co_id,
        lc_id=lc_id,
        logistics_company="圆通速递",
        l_id=None,
        items_json=json.dumps(items, ensure_ascii=False),
        jst_modified=now,
        synced_at=now,
    )
    db.add(order)
    gateway.remote_orders[o_id] = {
        "o_id": o_id,
        "so_id": f"SO-{o_id}",
        "shop_id": 101,
        "shop_name": "官方旗舰店",
        "order_type": "分销Plus",
        "order_from": "drp-d",
        "status": status,
        "pay_date": "2026-12-26 18:00:00",
        "labels": list(label_list),
        "buyer_message": "请尽快发货",
        "remark": remark,
        "wms_co_id": wms_co_id,
        "lc_id": lc_id,
        "logistics_company": "圆通速递",
        "l_id": None,
        "items": items,
        "modified": "2026-12-26 18:05:00",
    }
    return order


def _build_test_env() -> tuple[Any, sessionmaker[Session], RecordingOrderGateway, Settings]:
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
    gateway = RecordingOrderGateway()

    now = utc_now()
    with session_factory() as db:
        db.add_all(
            [
                User(
                    username="viewer1",
                    password_hash=hash_password("ViewerPass123!"),
                    role="viewer",
                    is_active=True,
                    created_at=now,
                ),
                User(
                    username="operator1",
                    password_hash=hash_password("OperatorPass123!"),
                    role="operator",
                    is_active=True,
                    created_at=now,
                ),
                User(
                    username="admin1",
                    password_hash=hash_password("AdminPass123!"),
                    role="admin",
                    is_active=True,
                    created_at=now,
                ),
                SkuCache(
                    sku_id="SKU-IN-STOCK",
                    i_id="STYLE-1",
                    name="有货商品",
                    properties_value="黑色;L",
                    barcode="6900001",
                    enabled=True,
                    synced_at=now,
                ),
                InventoryCache(
                    sku_id="SKU-IN-STOCK",
                    qty=20,
                    order_lock=3,
                    available=17,
                    synced_at=now,
                ),
                SkuCache(
                    sku_id="SKU-SHORTAGE",
                    i_id="STYLE-2",
                    name="缺货商品",
                    properties_value="白色;M",
                    barcode="6900002",
                    enabled=True,
                    synced_at=now,
                ),
                InventoryCache(
                    sku_id="SKU-SHORTAGE",
                    qty=2,
                    order_lock=2,
                    available=0,
                    synced_at=now,
                ),
            ]
        )
        _seed_order(db, gateway, o_id=1001, status="WaitConfirm", sku_id="SKU-IN-STOCK")
        _seed_order(db, gateway, o_id=1002, status="WaitConfirm", sku_id="SKU-SHORTAGE")
        _seed_order(
            db,
            gateway,
            o_id=1003,
            status="WaitConfirm",
            labels=["APP_PASS"],
            sku_id="SKU-IN-STOCK",
        )
        _seed_order(db, gateway, o_id=1004, status="Question", sku_id="SKU-IN-STOCK")
        _seed_order(db, gateway, o_id=1005, status="WaitOuterSent", sku_id="SKU-IN-STOCK")
        _seed_order(db, gateway, o_id=1006, status="Delivering", sku_id="SKU-IN-STOCK")
        _seed_order(db, gateway, o_id=1007, status="Sent", sku_id="SKU-IN-STOCK")
        _seed_order(db, gateway, o_id=1008, status="Cancelled", sku_id="SKU-IN-STOCK")
        _seed_order(db, gateway, o_id=1009, status="WaitPay", sku_id="SKU-IN-STOCK")
        db.commit()

    app = create_app(
        settings=settings,
        session_factory=session_factory,
        gateway=gateway,
        start_scheduler=False,
    )
    return app, session_factory, gateway, settings


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _fetch_audits(session_factory: sessionmaker[Session]) -> list[AuditLog]:
    with session_factory() as db:
        return list(db.scalars(select(AuditLog).order_by(AuditLog.id.asc())).all())


def test_viewer_forbidden_on_all_six_write_endpoints_with_zero_gateway_calls() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    write_cases = [
        ("/api/v1/orders/1001/release", {"remark": "放行", "confirm_shortage": False}),
        ("/api/v1/orders/1001/exception", {"reason": "缺货拦截"}),
        ("/api/v1/orders/1001/remark", {"remark": "客服备注"}),
        ("/api/v1/orders/1001/warehouse", {"wms_co_id": 20001}),
        ("/api/v1/orders/1001/logistics", {"lc_id": "SF"}),
        ("/api/v1/orders/1001/cancel", {"reason": "买家取消"}),
    ]

    with TestClient(app) as client:
        # Unauthenticated rejected with 401
        for path, body in write_cases:
            unauth = client.post(path, json=body)
            assert unauth.status_code == 401
            assert unauth.json()["code"] == "UNAUTHORIZED"

        viewer_headers = _login(client, "viewer1", "ViewerPass123!")
        for path, body in write_cases:
            resp = client.post(path, json=body, headers=viewer_headers)
            assert resp.status_code == 403
            assert resp.json()["code"] == "FORBIDDEN"

    assert gateway.calls == []
    assert _fetch_audits(session_factory) == []


def test_release_happy_path_without_remark() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")
        resp = client.post(
            "/api/v1/orders/1001/release",
            json={"remark": None, "confirm_shortage": False},
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["o_id"] == 1001
        assert body["is_released"] is True
        assert "APP_PASS" in body["labels"]
        assert body["status"] == "WaitOuterSent"

    assert [name for name, _ in gateway.calls] == ["upload_order_label", "query_orders"]
    assert gateway.calls[0][1]["o_id"] == 1001
    assert gateway.calls[0][1]["labels"] == ["APP_PASS"]
    assert gateway.calls[1][1]["o_ids"] == [1001]

    audits = _fetch_audits(session_factory)
    assert len(audits) == 1
    assert audits[0].action == "order.release"
    assert audits[0].target_id == "1001"
    assert audits[0].username == "operator1"
    assert audits[0].result_status == "success"
    assert audits[0].error_message is None
    assert parse_payload(audits[0].request_payload)["confirm_shortage"] is False


def test_release_happy_path_with_remark_executes_remark_before_label() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "admin1", "AdminPass123!")
        resp = client.post(
            "/api/v1/orders/1001/release",
            json={"remark": "  加急审核放行  ", "confirm_shortage": False},
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["is_released"] is True
        assert body["remark"] == "加急审核放行"
        assert body["status"] == "WaitOuterSent"

    assert [name for name, _ in gateway.calls] == [
        "update_order_remark",
        "upload_order_label",
        "query_orders",
    ]
    assert gateway.calls[0][1]["remark"] == "加急审核放行"
    assert gateway.calls[1][1]["labels"] == ["APP_PASS"]

    audits = _fetch_audits(session_factory)
    assert len(audits) == 1
    assert audits[0].action == "order.release"
    assert audits[0].username == "admin1"
    assert audits[0].result_status == "success"
    assert parse_payload(audits[0].request_payload)["remark"] == "加急审核放行"


def test_release_idempotency_returns_409_noop_without_calling_gateway() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")
        resp = client.post(
            "/api/v1/orders/1003/release",
            json={"remark": "重复放行", "confirm_shortage": False},
            headers=headers,
        )
        assert resp.status_code == 409
        payload = resp.json()
        assert payload["code"] == "ORDER_ALREADY_RELEASED"
        assert "无需重复操作" in payload["message"]

    assert gateway.calls == []
    audits = _fetch_audits(session_factory)
    assert len(audits) == 1
    assert audits[0].action == "order.release"
    assert audits[0].target_id == "1003"
    assert audits[0].result_status == "noop"
    assert audits[0].error_message == "该订单已打上放行标签，无需重复操作"


def test_release_shortage_guard_blocks_without_confirm_and_allows_with_confirm() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        # Rejected when confirm_shortage=False
        blocked = client.post(
            "/api/v1/orders/1002/release",
            json={"remark": "尝试放行", "confirm_shortage": False},
            headers=headers,
        )
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "SHORTAGE_CONFIRM_REQUIRED"
        assert gateway.calls == []

        # Allowed when confirm_shortage=True
        allowed = client.post(
            "/api/v1/orders/1002/release",
            json={"remark": "已确认缺货仍放行", "confirm_shortage": True},
            headers=headers,
        )
        assert allowed.status_code == 200
        assert allowed.json()["is_released"] is True

    assert [name for name, _ in gateway.calls] == [
        "update_order_remark",
        "upload_order_label",
        "query_orders",
    ]
    audits = _fetch_audits(session_factory)
    assert len(audits) == 2
    assert audits[0].result_status == "failed"
    assert "confirm_shortage=true" in (audits[0].error_message or "")
    assert audits[1].result_status == "success"
    assert parse_payload(audits[1].request_payload)["confirm_shortage"] is True


def test_release_remark_failure_aborts_before_upload_label_and_audits_failed() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    gateway.fail_on["update_order_remark"] = JstApiError("聚水潭备注接口拒绝写入")

    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")
        resp = client.post(
            "/api/v1/orders/1001/release",
            json={"remark": "先写备注", "confirm_shortage": False},
            headers=headers,
        )
        assert resp.status_code == 502
        assert resp.json()["code"] == "JST_API_ERROR"
        assert "聚水潭备注接口拒绝写入" in resp.json()["message"]

    # upload_order_label MUST NEVER be called when remark write fails
    assert [name for name, _ in gateway.calls] == ["update_order_remark"]

    audits = _fetch_audits(session_factory)
    assert len(audits) == 1
    assert audits[0].action == "order.release"
    assert audits[0].target_id == "1001"
    assert audits[0].result_status == "failed"
    assert "聚水潭备注接口拒绝写入" in (audits[0].error_message or "")


def test_release_invalid_status_and_post_write_refresh_transient_failure() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        # Question status cannot be released -> 409 INVALID_STATE + failed audit
        bad_status = client.post(
            "/api/v1/orders/1004/release",
            json={},
            headers=headers,
        )
        assert bad_status.status_code == 409
        assert bad_status.json()["code"] == "INVALID_STATE"
        assert gateway.calls == []

        # Upstream label succeeds, but post-write query_orders fails transiently:
        # write MUST still succeed with committed success audit and cached OrderDetail.
        gateway.fail_on["query_orders"] = JstApiError("临时回源超时")
        resp = client.post("/api/v1/orders/1001/release", json={}, headers=headers)
        assert resp.status_code == 200
        assert resp.json()["o_id"] == 1001

    assert [name for name, _ in gateway.calls] == ["upload_order_label", "query_orders"]
    audits = _fetch_audits(session_factory)
    assert len(audits) == 2
    assert audits[0].result_status == "failed"
    assert audits[1].result_status == "success"


@pytest.mark.parametrize("allowed_oid", [1001, 1005, 1006])
def test_mark_exception_happy_path_for_allowed_statuses(allowed_oid: int) -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")
        resp = client.post(
            f"/api/v1/orders/{allowed_oid}/exception",
            json={"reason": "缺货暂缓发货"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "Question"

    assert [name for name, _ in gateway.calls] == ["mark_order_exception", "query_orders"]
    assert gateway.calls[0][1]["question_desc"] == "缺货暂缓发货"

    audits = _fetch_audits(session_factory)
    assert len(audits) == 1
    assert audits[0].action == "order.exception"
    assert audits[0].target_id == str(allowed_oid)
    assert audits[0].result_status == "success"


def test_mark_exception_rejects_invalid_statuses_and_audits_upstream_failure() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        for bad_oid in (1004, 1007, 1008):  # Question, Sent, Cancelled
            resp = client.post(
                f"/api/v1/orders/{bad_oid}/exception",
                json={"reason": "测试异常"},
                headers=headers,
            )
            assert resp.status_code == 409
            assert resp.json()["code"] == "INVALID_STATE"

        assert gateway.calls == []

        gateway.fail_on["mark_order_exception"] = JstApiError("聚水潭转异常失败")
        err_resp = client.post(
            "/api/v1/orders/1001/exception",
            json={"reason": "测试异常"},
            headers=headers,
        )
        assert err_resp.status_code == 502
        assert err_resp.json()["code"] == "JST_API_ERROR"

    audits = _fetch_audits(session_factory)
    assert len(audits) == 4
    assert all(entry.action == "order.exception" for entry in audits)
    assert all(entry.result_status == "failed" for entry in audits)
    assert "聚水潭转异常失败" in (audits[-1].error_message or "")


def test_update_remark_happy_path_cancelled_rejection_and_upstream_failure() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        ok = client.post(
            "/api/v1/orders/1007/remark",
            json={"remark": "已发件补记售后单号"},
            headers=headers,
        )
        assert ok.status_code == 200
        assert ok.json()["remark"] == "已发件补记售后单号"
        assert [name for name, _ in gateway.calls] == ["update_order_remark", "query_orders"]

        gateway.calls.clear()
        cancelled = client.post(
            "/api/v1/orders/1008/remark",
            json={"remark": "已取消订单不应改备注"},
            headers=headers,
        )
        assert cancelled.status_code == 409
        assert cancelled.json()["code"] == "INVALID_STATE"
        assert gateway.calls == []

        gateway.fail_on["update_order_remark"] = JstApiError("聚水潭备注接口异常")
        upstream_err = client.post(
            "/api/v1/orders/1001/remark",
            json={"remark": "失败备注"},
            headers=headers,
        )
        assert upstream_err.status_code == 502
        assert upstream_err.json()["code"] == "JST_API_ERROR"

    audits = _fetch_audits(session_factory)
    assert [a.result_status for a in audits] == ["success", "failed", "failed"]
    assert all(a.action == "order.remark" for a in audits)


def test_modify_warehouse_happy_path_invalid_statuses_and_upstream_failure() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        for allowed_oid in (1001, 1004):  # WaitConfirm, Question
            resp = client.post(
                f"/api/v1/orders/{allowed_oid}/warehouse",
                json={"wms_co_id": 20088},
                headers=headers,
            )
            assert resp.status_code == 200
            assert resp.json()["wms_co_id"] == 20088

        gateway.calls.clear()
        for bad_oid in (1005, 1006, 1007, 1008):  # WaitOuterSent, Delivering, Sent, Cancelled
            resp = client.post(
                f"/api/v1/orders/{bad_oid}/warehouse",
                json={"wms_co_id": 20088},
                headers=headers,
            )
            assert resp.status_code == 409
            assert resp.json()["code"] == "INVALID_STATE"
        assert gateway.calls == []

        gateway.fail_on["modify_order_warehouse"] = JstApiError("目标分仓不存在")
        err = client.post(
            "/api/v1/orders/1001/warehouse",
            json={"wms_co_id": 99999},
            headers=headers,
        )
        assert err.status_code == 502
        assert err.json()["code"] == "JST_API_ERROR"

    audits = _fetch_audits(session_factory)
    assert len(audits) == 7
    assert [a.result_status for a in audits[:2]] == ["success", "success"]
    assert all(a.result_status == "failed" for a in audits[2:])
    assert all(a.action == "order.warehouse" for a in audits)


def test_modify_logistics_happy_path_invalid_statuses_and_upstream_failure() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        for allowed_oid in (1001, 1004):  # WaitConfirm, Question
            resp = client.post(
                f"/api/v1/orders/{allowed_oid}/logistics",
                json={"lc_id": "SF"},
                headers=headers,
            )
            assert resp.status_code == 200
            assert resp.json()["lc_id"] == "SF"

        gateway.calls.clear()
        for bad_oid in (1005, 1006, 1007, 1008):
            resp = client.post(
                f"/api/v1/orders/{bad_oid}/logistics",
                json={"lc_id": "SF"},
                headers=headers,
            )
            assert resp.status_code == 409
            assert resp.json()["code"] == "INVALID_STATE"
        assert gateway.calls == []

        gateway.fail_on["modify_order_logistics"] = JstApiError("不支持该物流编码")
        err = client.post(
            "/api/v1/orders/1001/logistics",
            json={"lc_id": "BAD_LC"},
            headers=headers,
        )
        assert err.status_code == 502
        assert err.json()["code"] == "JST_API_ERROR"

    audits = _fetch_audits(session_factory)
    assert len(audits) == 7
    assert [a.result_status for a in audits[:2]] == ["success", "success"]
    assert all(a.result_status == "failed" for a in audits[2:])
    assert all(a.action == "order.logistics" for a in audits)


def test_cancel_order_happy_path_strict_status_guard_and_upstream_failure() -> None:
    app, session_factory, gateway, _ = _build_test_env()
    with TestClient(app) as client:
        headers = _login(client, "operator1", "OperatorPass123!")

        for allowed_oid in (1009, 1001, 1004):  # WaitPay, WaitConfirm, Question
            resp = client.post(
                f"/api/v1/orders/{allowed_oid}/cancel",
                json={"reason": "客户申请取消"},
                headers=headers,
            )
            assert resp.status_code == 200
            assert resp.json()["status"] == "Cancelled"

        gateway.calls.clear()
        # STRICTLY forbid cancelling WaitOuterSent, Delivering, Sent, Cancelled
        for forbidden_oid in (1005, 1006, 1007, 1008):
            resp = client.post(
                f"/api/v1/orders/{forbidden_oid}/cancel",
                json={"reason": "尝试取消已推单或已发货订单"},
                headers=headers,
            )
            assert resp.status_code == 409
            assert resp.json()["code"] == "INVALID_STATE"
        assert gateway.calls == []

        # Seed a fresh WaitConfirm order to test upstream failure audit
        with session_factory() as db:
            _seed_order(db, gateway, o_id=1010, status="WaitConfirm", sku_id="SKU-IN-STOCK")
            db.commit()

        gateway.fail_on["cancel_order"] = JstApiError("聚水潭取消接口拒绝")
        err = client.post(
            "/api/v1/orders/1010/cancel",
            json={"reason": "测试失败"},
            headers=headers,
        )
        assert err.status_code == 502
        assert err.json()["code"] == "JST_API_ERROR"

    audits = _fetch_audits(session_factory)
    assert len(audits) == 8
    assert [a.result_status for a in audits[:3]] == ["success", "success", "success"]
    assert all(a.result_status == "failed" for a in audits[3:])
    assert all(a.action == "order.cancel" for a in audits)
    assert "聚水潭取消接口拒绝" in (audits[-1].error_message or "")


@pytest.mark.asyncio
async def test_service_missing_order_returns_not_found_and_writes_failed_audit() -> None:
    _app, session_factory, gateway, settings = _build_test_env()
    service = OrderService()

    with session_factory() as db:
        operator = db.scalar(select(User).where(User.username == "operator1"))
        assert operator is not None

        with pytest.raises(Exception) as exc_info:
            await service.release_order(
                db,
                settings,
                o_id=999999,
                user=operator,
                gateway=gateway,
                remark="不存在订单",
            )
        assert exc_info.value.__class__.__name__ == "NotFoundError"

    assert gateway.calls == []
    audits = _fetch_audits(session_factory)
    assert len(audits) == 1
    assert audits[0].action == "order.release"
    assert audits[0].target_id == "999999"
    assert audits[0].result_status == "failed"
