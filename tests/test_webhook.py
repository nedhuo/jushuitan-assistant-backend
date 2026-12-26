"""Unit tests for Jushuitan inventory webhook endpoint (/webhooks/jushuitan/inventory)."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.api.webhook import router as webhook_router
from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import InventoryCache
from app.db.session import create_session_factory, get_db
from app.jushuitan.signer import sign_params


def _build_test_app(
    *,
    jst_app_secret: str = "test-app-secret-0123456789abcdef",
    jst_webhook_token: str = "",
) -> tuple[FastAPI, sessionmaker[Session]]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    app = FastAPI()
    app.state.session_factory = session_factory
    app.state.settings = Settings(
        _env_file=None,
        database_url="sqlite:///:memory:",
        jst_app_secret=jst_app_secret,
        jst_webhook_token=jst_webhook_token,
    )
    app.include_router(webhook_router)
    return app, session_factory


def test_form_business_sku_syn_with_valid_sign_upserts_inventory() -> None:
    secret = "e9c5ca33fecb404b8e6cdbd0ef4a6d25"
    app, session_factory = _build_test_app(jst_app_secret=secret)

    # Pre-seed an existing SKU to verify update + insert atomicity in a single webhook push.
    with session_factory() as db:
        db.add(
            InventoryCache(
                sku_id="SKU-EXIST",
                qty=10,
                order_lock=2,
                available=8,
                synced_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
            )
        )
        db.commit()

    biz_payload = [
        {
            "sku_id": "SKU-EXIST",
            "qty": 30,
            "order_lock": 5,
            "virtual_qty": 999,
            "purchase_qty": 888,
            "modified": "2026-03-10 14:30:00",
            "name": "测试中文商品名",
        },
        {
            "sku_id": "SKU-OVERSOLD",
            "qty": 3,
            "order_lock": 7,
            "modified": "2026-03-10 14:35:00",
        },
    ]
    form_params: dict[str, str] = {
        "app_key": "5b53060f23d84ddf9703056e84fa5a2d",
        "access_token": "d7b01bf0842a4742a9450e21ffd95f60",
        "timestamp": "1741588500",
        "version": "2",
        "charset": "utf-8",
        "biz": json.dumps(biz_payload, ensure_ascii=False, separators=(",", ":")),
    }
    form_params["sign"] = sign_params(form_params, secret)

    with TestClient(app) as client:
        response = client.post("/webhooks/jushuitan/inventory", data=form_params)

    assert response.status_code == 200
    assert response.json() == {"code": "0", "msg": "执行成功"}

    with session_factory() as db:
        existing = db.get(InventoryCache, "SKU-EXIST")
        oversold = db.get(InventoryCache, "SKU-OVERSOLD")

        assert existing is not None
        assert existing.qty == 30
        assert existing.order_lock == 5
        # Strictly qty - order_lock (never virtual_qty / purchase_qty)
        assert existing.available == 25
        # 2026-03-10 14:30:00+08:00 -> 2026-03-10 06:30:00 UTC
        assert existing.jst_modified == datetime(2026, 3, 10, 6, 30, tzinfo=UTC)
        assert existing.synced_at > datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

        assert oversold is not None
        assert oversold.qty == 3
        assert oversold.order_lock == 7
        assert oversold.available == -4
        assert oversold.jst_modified == datetime(2026, 3, 10, 6, 35, tzinfo=UTC)


def test_json_payloads_with_webhook_token_header_and_query_param() -> None:
    token = "super-secret-webhook-token"
    app, session_factory = _build_test_app(jst_webhook_token=token)

    with TestClient(app) as client:
        # 1. Header token + single dict
        res1 = client.post(
            "/webhooks/jushuitan/inventory",
            headers={"X-Webhook-Token": token},
            json={"sku_id": "SKU-HEADER", "qty": 15, "order_lock": 4},
        )
        assert res1.status_code == 200
        assert res1.json() == {"code": "0", "msg": "执行成功"}

        # 2. Query param token + list of items
        res2 = client.post(
            f"/webhooks/jushuitan/inventory?token={token}",
            json=[
                {"sku_id": "SKU-QUERY-1", "qty": 10, "order_lock": 10},
                {"sku_id": "SKU-QUERY-2", "qty": 8},
            ],
        )
        assert res2.status_code == 200
        assert res2.json() == {"code": "0", "msg": "执行成功"}

        # 3. Wrapped inventorys / datas / biz shapes
        res3 = client.post(
            "/webhooks/jushuitan/inventory",
            headers={"X-Webhook-Token": token},
            json={"inventorys": [{"sku_id": "SKU-INV-WRAP", "qty": 20, "order_lock": 3}]},
        )
        assert res3.status_code == 200
        assert res3.json() == {"code": "0", "msg": "执行成功"}

        res4 = client.post(
            "/webhooks/jushuitan/inventory",
            headers={"X-Webhook-Token": token},
            json={"datas": [{"sku_id": "SKU-DATAS-WRAP", "qty": 12, "order_lock": 1}]},
        )
        assert res4.status_code == 200
        assert res4.json() == {"code": "0", "msg": "执行成功"}

        res5 = client.post(
            "/webhooks/jushuitan/inventory",
            headers={"X-Webhook-Token": token},
            json={"biz": json.dumps({"sku_id": "SKU-BIZ-WRAP", "qty": 6, "order_lock": 2})},
        )
        assert res5.status_code == 200
        assert res5.json() == {"code": "0", "msg": "执行成功"}

        # 4. Duplicate SKU in the same batch settles on the latest item atomically
        res6 = client.post(
            "/webhooks/jushuitan/inventory",
            headers={"X-Webhook-Token": token},
            json=[
                {"sku_id": "SKU-DUP", "qty": 10, "order_lock": 2},
                {"sku_id": "SKU-DUP", "qty": 25, "order_lock": 5},
            ],
        )
        assert res6.status_code == 200
        assert res6.json() == {"code": "0", "msg": "执行成功"}

    with session_factory() as db:
        assert db.get(InventoryCache, "SKU-HEADER").available == 11  # type: ignore[union-attr]
        assert db.get(InventoryCache, "SKU-QUERY-1").available == 0  # type: ignore[union-attr]
        assert db.get(InventoryCache, "SKU-QUERY-2").available == 8  # type: ignore[union-attr]
        assert db.get(InventoryCache, "SKU-INV-WRAP").available == 17  # type: ignore[union-attr]
        assert db.get(InventoryCache, "SKU-DATAS-WRAP").available == 11  # type: ignore[union-attr]
        assert db.get(InventoryCache, "SKU-BIZ-WRAP").available == 4  # type: ignore[union-attr]
        dup = db.get(InventoryCache, "SKU-DUP")
        assert dup is not None
        assert dup.qty == 25
        assert dup.order_lock == 5
        assert dup.available == 20


def test_json_payload_with_valid_sign_succeeds() -> None:
    secret = "json-sign-secret-123"
    app, session_factory = _build_test_app(jst_app_secret=secret)

    payload: dict[str, str] = {
        "app_key": "json-app-key",
        "timestamp": "1741588500",
        "biz": json.dumps({"sku_id": "SKU-JSON-SIGNED", "qty": 9, "order_lock": 3}),
    }
    payload["sign"] = sign_params(payload, secret)

    with TestClient(app) as client:
        response = client.post("/webhooks/jushuitan/inventory", json=payload)

    assert response.status_code == 200
    assert response.json() == {"code": "0", "msg": "执行成功"}
    with session_factory() as db:
        row = db.get(InventoryCache, "SKU-JSON-SIGNED")
        assert row is not None
        assert row.available == 6


def test_invalid_sign_rejected_without_db_mutation() -> None:
    app, session_factory = _build_test_app(jst_app_secret="correct-secret")

    form_params = {
        "app_key": "app-k",
        "timestamp": "1741588500",
        "biz": json.dumps([{"sku_id": "SKU-BAD-SIGN", "qty": 100, "order_lock": 0}]),
        "sign": "00000000000000000000000000000000",
    }

    with TestClient(app) as client:
        res_form = client.post("/webhooks/jushuitan/inventory", data=form_params)
        res_json = client.post(
            "/webhooks/jushuitan/inventory",
            json={
                "app_key": "app-k",
                "biz": '{"sku_id":"SKU-BAD-JSON-SIGN","qty":10,"order_lock":1}',
                "sign": "deadbeef",
            },
        )

    assert res_form.status_code == 401
    assert res_form.json()["code"] != "0"
    assert res_form.json() == {"code": "1", "msg": "签名校验失败"}

    assert res_json.status_code == 401
    assert res_json.json()["code"] != "0"
    assert res_json.json() == {"code": "1", "msg": "签名校验失败"}

    with session_factory() as db:
        assert db.get(InventoryCache, "SKU-BAD-SIGN") is None
        assert db.get(InventoryCache, "SKU-BAD-JSON-SIGN") is None


def test_sign_present_when_server_secret_empty_rejected_with_401() -> None:
    app, session_factory = _build_test_app(jst_app_secret="")

    form_params = {
        "app_key": "app-k",
        "biz": json.dumps([{"sku_id": "SKU-NO-SECRET", "qty": 5, "order_lock": 0}]),
        "sign": "abcdef1234567890abcdef1234567890",
    }

    with TestClient(app) as client:
        response = client.post("/webhooks/jushuitan/inventory", data=form_params)

    assert response.status_code == 401
    assert response.json() == {"code": "1", "msg": "服务端未配置签名密钥"}

    with session_factory() as db:
        assert db.get(InventoryCache, "SKU-NO-SECRET") is None


def test_invalid_or_missing_webhook_token_rejected_with_401() -> None:
    app, session_factory = _build_test_app(jst_webhook_token="expected-secret-token")

    payload = {"sku_id": "SKU-UNAUTH", "qty": 10, "order_lock": 1}

    with TestClient(app) as client:
        res_missing = client.post("/webhooks/jushuitan/inventory", json=payload)
        res_bad_header = client.post(
            "/webhooks/jushuitan/inventory",
            headers={"X-Webhook-Token": "wrong-token"},
            json=payload,
        )
        res_bad_query = client.post(
            "/webhooks/jushuitan/inventory?token=wrong-token",
            json=payload,
        )

    for res in (res_missing, res_bad_header, res_bad_query):
        assert res.status_code == 401
        assert res.json() == {"code": "1", "msg": "Webhook token 无效"}

    with session_factory() as db:
        assert db.get(InventoryCache, "SKU-UNAUTH") is None


@pytest.mark.parametrize(
    ("content", "content_type"),
    [
        (b"", "application/json"),
        (b"{not valid json", "application/json"),
        (json.dumps({}).encode("utf-8"), "application/json"),
        (json.dumps({"sku_id": "SKU-NO-QTY"}).encode("utf-8"), "application/json"),
        (json.dumps({"sku_id": "SKU-BAD-QTY", "qty": "abc"}).encode("utf-8"), "application/json"),
        (json.dumps({"sku_id": "SKU-BOOL-QTY", "qty": True}).encode("utf-8"), "application/json"),
        (b"biz=%7Bbroken-json", "application/x-www-form-urlencoded"),
        (b"just-garbage-without-equals", "application/x-www-form-urlencoded"),
    ],
)
def test_malformed_payload_returns_400_and_non_zero_code(
    content: bytes,
    content_type: str,
) -> None:
    app, session_factory = _build_test_app()

    with TestClient(app) as client:
        response = client.post(
            "/webhooks/jushuitan/inventory",
            content=content,
            headers={"Content-Type": content_type},
        )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] != "0"
    assert isinstance(body["msg"], str) and body["msg"]

    with session_factory() as db:
        assert db.query(InventoryCache).count() == 0


def test_db_commit_failure_returns_500_rolls_back_and_redacts_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "ultra-secret-app-key-999"
    token = "ultra-secret-webhook-token-888"
    app, session_factory = _build_test_app(
        jst_app_secret=secret,
        jst_webhook_token=token,
    )

    rollback_called = False

    class _FailingCommitSession:
        def __init__(self, inner: Session) -> None:
            self._inner = inner

        def get(self, *args: Any, **kwargs: Any) -> Any:
            return self._inner.get(*args, **kwargs)

        def add(self, instance: Any) -> None:
            self._inner.add(instance)

        def commit(self) -> None:
            raise OperationalError(
                "COMMIT",
                {},
                RuntimeError(f"database is locked secret={secret} token={token}"),
            )

        def rollback(self) -> None:
            nonlocal rollback_called
            rollback_called = True
            self._inner.rollback()

        def close(self) -> None:
            self._inner.close()

    def _override_get_db() -> Iterator[Any]:
        session = _FailingCommitSession(session_factory())
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db

    with caplog.at_level(logging.ERROR, logger="app.api.webhook"):
        with TestClient(app) as client:
            response = client.post(
                "/webhooks/jushuitan/inventory",
                headers={"X-Webhook-Token": token},
                json={"sku_id": "SKU-DB-FAIL", "qty": 10, "order_lock": 2},
            )

    assert response.status_code == 500
    assert response.json()["code"] != "0"
    assert rollback_called is True

    # Ensure logs recorded the failure with secrets redacted.
    assert any("Inventory webhook DB upsert failed" in rec.message for rec in caplog.records)
    full_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret not in full_logs
    assert token not in full_logs
    assert "[REDACTED]" in full_logs

    with session_factory() as db:
        assert db.get(InventoryCache, "SKU-DB-FAIL") is None
