"""Tests for JstTokenManager, JushuitanClient, and read-only JushuitanGateway."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import JstTokenState, utc_now
from app.db.session import create_session_factory, session_scope
from app.errors import JstApiError, JstRateLimitedError
from app.jushuitan import (
    AsyncTokenBucket,
    JstTokenManager,
    JushuitanClient,
    JushuitanGateway,
    verify_signature,
)

BASE_URL = "https://openapi.jushuitan.com"
APP_KEY = "test_app_key_001"
APP_SECRET = "SUPER_SECRET_APP_SECRET_999"
INIT_ACCESS_TOKEN = "SUPER_SECRET_ACCESS_TOKEN_111"
INIT_REFRESH_TOKEN = "SUPER_SECRET_REFRESH_TOKEN_222"
NEW_ACCESS_TOKEN = "SUPER_SECRET_NEW_ACCESS_TOKEN_333"
NEW_REFRESH_TOKEN = "SUPER_SECRET_NEW_REFRESH_TOKEN_444"


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "jst_base_url": BASE_URL,
        "jst_app_key": APP_KEY,
        "jst_app_secret": APP_SECRET,
        "jst_access_token": INIT_ACCESS_TOKEN,
        "jst_refresh_token": INIT_REFRESH_TOKEN,
        "jst_rate_limit_qps": 100.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


def _make_session_factory() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _parse_form_body(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


async def test_token_bootstrap_and_unconfigured_error() -> None:
    session_factory = _make_session_factory()
    empty_settings = _make_settings(jst_access_token="", jst_refresh_token="")
    empty_manager = JstTokenManager(session_factory, empty_settings)

    assert empty_manager.get_token_info() is None
    with pytest.raises(JstApiError, match="未配置"):
        await empty_manager.get_access_token()

    configured_settings = _make_settings()
    manager = JstTokenManager(session_factory, configured_settings)

    info = manager.get_token_info()
    assert info is not None
    assert info.access_token == INIT_ACCESS_TOKEN
    assert info.refresh_token == INIT_REFRESH_TOKEN
    assert info.remaining_days >= 29

    # Fresh 30-day token should not trigger refresh_if_needed.
    assert await manager.refresh_if_needed(threshold_days=3) is None
    assert await manager.get_access_token() == INIT_ACCESS_TOKEN


async def test_concurrent_refresh_triggers_single_upstream_call_and_updates_db() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()

    # Seed an expiring token (< 3 days left).
    with session_scope(session_factory) as session:
        now = utc_now()
        session.add(
            JstTokenState(
                id=1,
                access_token=INIT_ACCESS_TOKEN,
                refresh_token=INIT_REFRESH_TOKEN,
                expires_at=now + timedelta(hours=12),
                updated_at=now - timedelta(days=29),
            )
        )

    captured_requests: list[dict[str, str]] = []
    captured_content_types: list[str] = []

    async def refresh_handler(request: httpx.Request) -> httpx.Response:
        # Yield briefly so concurrent coroutines pile up on the refresh lock.
        await asyncio.sleep(0.05)
        form = _parse_form_body(request)
        captured_requests.append(form)
        captured_content_types.append(request.headers.get("content-type", ""))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "执行成功",
                "data": {
                    "access_token": NEW_ACCESS_TOKEN,
                    "refresh_token": NEW_REFRESH_TOKEN,
                    "expires_in": 2592000,
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        route = router.post(f"{BASE_URL}/openWeb/auth/refreshToken").mock(
            side_effect=refresh_handler
        )
        async with httpx.AsyncClient() as http_client:
            manager = JstTokenManager(session_factory, settings, http_client=http_client)
            results = await asyncio.gather(
                manager.refresh_token(force=False),
                manager.refresh_token(force=False),
                manager.refresh_token(force=False),
                manager.get_access_token(),
                manager.refresh_if_needed(threshold_days=3),
            )

    assert route.call_count == 1
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert captured_content_types[0] == "application/x-www-form-urlencoded;charset=UTF-8"
    assert req["app_key"] == APP_KEY
    assert req["charset"] == "utf-8"
    assert req["grant_type"] == "refresh_token"
    assert req["refresh_token"] == INIT_REFRESH_TOKEN
    assert req["scope"] == "all"
    assert verify_signature(req, APP_SECRET, req["sign"]) is True

    # All concurrent callers observe the newly refreshed token.
    assert results[0].access_token == NEW_ACCESS_TOKEN
    assert results[1].access_token == NEW_ACCESS_TOKEN
    assert results[2].access_token == NEW_ACCESS_TOKEN
    assert results[3] == NEW_ACCESS_TOKEN
    assert results[4] is not None
    assert results[4].access_token == NEW_ACCESS_TOKEN

    # Verify DB row id=1 was atomically updated.
    with session_scope(session_factory) as session:
        row = session.get(JstTokenState, 1)
        assert row is not None
        assert row.access_token == NEW_ACCESS_TOKEN
        assert row.refresh_token == NEW_REFRESH_TOKEN
        assert (row.expires_at - utc_now()) > timedelta(days=29)


async def test_gateway_read_methods_and_inventory_omits_wms_co_id() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()
    seen_biz: dict[str, dict[str, object]] = {}

    def make_responder(path: str, response_data: object):
        def _respond(request: httpx.Request) -> httpx.Response:
            assert (
                request.headers.get("content-type")
                == "application/x-www-form-urlencoded;charset=UTF-8"
            )
            form = _parse_form_body(request)
            assert form["app_key"] == APP_KEY
            assert form["access_token"] == INIT_ACCESS_TOKEN
            assert form["version"] == "2"
            assert form["charset"] == "utf-8"
            assert verify_signature(form, APP_SECRET, form["sign"]) is True
            seen_biz[path] = json.loads(form["biz"])
            return httpx.Response(200, json={"code": 0, "msg": "执行成功", "data": response_data})

        return _respond

    with respx.mock(assert_all_called=True) as router:
        router.post(f"{BASE_URL}/open/inventory/query").mock(
            side_effect=make_responder(
                "/open/inventory/query",
                {
                    "has_next": False,
                    "inventorys": [{"sku_id": "SKU-1", "qty": 10, "order_lock": 2}],
                },
            )
        )
        router.post(f"{BASE_URL}/open/orders/single/query").mock(
            side_effect=make_responder(
                "/open/orders/single/query",
                {"has_next": False, "orders": [{"o_id": 1001, "status": "WaitConfirm"}]},
            )
        )
        router.post(f"{BASE_URL}/open/sku/query").mock(
            side_effect=make_responder(
                "/open/sku/query",
                {"has_next": False, "datas": [{"sku_id": "SKU-1", "name": "纯棉短袖"}]},
            )
        )
        router.post(f"{BASE_URL}/open/api/drp/inneropen/partner/channel/querymysupplier").mock(
            side_effect=make_responder(
                "/open/api/drp/inneropen/partner/channel/querymysupplier",
                [{"supplier_co_id": 9001, "supplier_name": "测试供销商"}],
            )
        )
        router.post(f"{BASE_URL}/open/shops/query").mock(
            side_effect=make_responder("/open/shops/query", {"datas": [{"shop_id": 1}]})
        )
        router.post(f"{BASE_URL}/open/wms/partner/query").mock(
            side_effect=make_responder("/open/wms/partner/query", {"datas": [{"wms_co_id": 2}]})
        )
        router.post(f"{BASE_URL}/open/logisticscompany/query").mock(
            side_effect=make_responder("/open/logisticscompany/query", {"datas": [{"lc_id": "SF"}]})
        )

        async with httpx.AsyncClient() as http_client:
            token_manager = JstTokenManager(session_factory, settings, http_client=http_client)
            client = JushuitanClient(
                settings=settings,
                token_manager=token_manager,
                rate_limiter=AsyncTokenBucket(rate_per_second=100.0),
                http_client=http_client,
                backoff_base=0.0,
            )
            gateway = JushuitanGateway(client)

            inv = await gateway.query_inventory(
                sku_ids=["SKU-1", "SKU-2"],
                modified_begin="2026-12-20 00:00:00",
                modified_end="2026-12-26 00:00:00",
                page_index=1,
                page_size=50,
            )
            orders = await gateway.query_orders(
                modified_begin="2026-12-25 00:00:00",
                modified_end="2026-12-26 00:00:00",
                status="WaitConfirm",
                o_ids=[1001, 1002],
                so_ids=["SO-1"],
            )
            skus = await gateway.query_skus(
                modified_begin="2026-12-20 00:00:00",
                modified_end="2026-12-26 00:00:00",
                sku_ids=["SKU-1", "SKU-2"],
            )
            suppliers = await gateway.query_suppliers(page_index=2, page_size=20)
            shops = await gateway.query_shops()
            warehouses = await gateway.query_warehouses()
            logistics = await gateway.query_logistics_companies()

    # Aggregated inventory query MUST omit wms_co_id.
    assert "wms_co_id" not in seen_biz["/open/inventory/query"]
    assert seen_biz["/open/inventory/query"] == {
        "page_index": 1,
        "page_size": 50,
        "sku_ids": "SKU-1,SKU-2",
        "modified_begin": "2026-12-20 00:00:00",
        "modified_end": "2026-12-26 00:00:00",
    }
    assert inv["inventorys"][0]["sku_id"] == "SKU-1"

    assert seen_biz["/open/orders/single/query"] == {
        "page_index": 1,
        "page_size": 100,
        "modified_begin": "2026-12-25 00:00:00",
        "modified_end": "2026-12-26 00:00:00",
        "status": "WaitConfirm",
        "o_ids": [1001, 1002],
        "so_ids": ["SO-1"],
    }
    assert orders["orders"][0]["o_id"] == 1001

    assert seen_biz["/open/sku/query"]["sku_ids"] == "SKU-1,SKU-2"
    assert skus["datas"][0]["name"] == "纯棉短袖"

    assert seen_biz["/open/api/drp/inneropen/partner/channel/querymysupplier"] == {
        "page_index": 2,
        "page_size": 20,
    }
    # Non-dict data payload is wrapped in {"data": ...} so callers always receive a dict.
    assert suppliers == {"data": [{"supplier_co_id": 9001, "supplier_name": "测试供销商"}]}
    assert shops["datas"][0]["shop_id"] == 1
    assert warehouses["datas"][0]["wms_co_id"] == 2
    assert logistics["datas"][0]["lc_id"] == "SF"


async def test_retry_policy_retries_when_retryable_and_never_retries_when_false() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()

    with respx.mock(assert_all_called=True) as router:
        # 1) retryable=True: HTTP 500 x2 then 200 -> 3 attempts total.
        route_500 = router.post(f"{BASE_URL}/open/retry/500").mock(
            side_effect=[
                httpx.Response(500, text="internal error"),
                httpx.Response(503, text="service unavailable"),
                httpx.Response(200, json={"code": 0, "data": {"ok": True}}),
            ]
        )
        # 2) retryable=True: Timeout x2 then 200 -> 3 attempts total.
        route_timeout = router.post(f"{BASE_URL}/open/retry/timeout").mock(
            side_effect=[
                httpx.ReadTimeout("timed out"),
                httpx.ConnectTimeout("connect timed out"),
                httpx.Response(200, json={"code": 0, "data": {"recovered": True}}),
            ]
        )
        # 3) retryable=True: Jushuitan rate-limit code exhausts retries -> JstRateLimitedError.
        route_rate_limit = router.post(f"{BASE_URL}/open/retry/ratelimit").mock(
            return_value=httpx.Response(200, json={"code": 101, "msg": "接口调用频率超限(QPS)"})
        )
        # 4) retryable=False: timeout MUST NOT retry (call_count == 1).
        route_write_timeout = router.post(f"{BASE_URL}/open/write/timeout").mock(
            side_effect=httpx.ReadTimeout("write timed out")
        )
        # 5) retryable=False: HTTP 500 MUST NOT retry (call_count == 1).
        route_write_500 = router.post(f"{BASE_URL}/open/write/500").mock(
            return_value=httpx.Response(500, text="server boom")
        )
        # 6) retryable=False: rate-limit MUST NOT retry (call_count == 1).
        route_write_ratelimit = router.post(f"{BASE_URL}/open/write/ratelimit").mock(
            return_value=httpx.Response(429, text="too many requests")
        )

        async with httpx.AsyncClient() as http_client:
            token_manager = JstTokenManager(session_factory, settings, http_client=http_client)
            client = JushuitanClient(
                settings=settings,
                token_manager=token_manager,
                rate_limiter=AsyncTokenBucket(rate_per_second=100.0),
                http_client=http_client,
                backoff_base=0.0,
            )

            assert await client.post("/open/retry/500", {}, retryable=True) == {"ok": True}
            assert route_500.call_count == 3

            assert await client.post("/open/retry/timeout", {}, retryable=True) == {
                "recovered": True
            }
            assert route_timeout.call_count == 3

            with pytest.raises(JstRateLimitedError, match="频率超限"):
                await client.post("/open/retry/ratelimit", {}, retryable=True, max_retries=2)
            assert route_rate_limit.call_count == 3

            with pytest.raises(JstApiError, match="超时"):
                await client.post("/open/write/timeout", {}, retryable=False, max_retries=2)
            assert route_write_timeout.call_count == 1

            with pytest.raises(JstApiError, match="HTTP 500"):
                await client.post("/open/write/500", {}, retryable=False, max_retries=2)
            assert route_write_500.call_count == 1

            with pytest.raises(JstRateLimitedError):
                await client.post("/open/write/ratelimit", {}, retryable=False, max_retries=2)
            assert route_write_ratelimit.call_count == 1


async def test_business_error_code_propagates_without_retrying() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()

    with respx.mock(assert_all_called=True) as router:
        route = router.post(f"{BASE_URL}/open/orders/single/query").mock(
            return_value=httpx.Response(
                200,
                json={"code": 20001, "msg": "订单已发货，不允许取消"},
            )
        )
        async with httpx.AsyncClient() as http_client:
            token_manager = JstTokenManager(session_factory, settings, http_client=http_client)
            client = JushuitanClient(
                settings=settings,
                token_manager=token_manager,
                rate_limiter=AsyncTokenBucket(rate_per_second=100.0),
                http_client=http_client,
                backoff_base=0.0,
            )
            with pytest.raises(JstApiError) as exc_info:
                await client.post("/open/orders/single/query", {}, retryable=True)

    assert route.call_count == 1
    assert exc_info.value.code == "JST_API_ERROR"
    assert exc_info.value.status_code == 502
    assert exc_info.value.message == "订单已发货，不允许取消"
    assert exc_info.value.detail == {
        "jst_code": 20001,
        "path": "/open/orders/single/query",
    }


async def test_logs_never_expose_secrets_even_on_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()

    # Seed token that will trigger refresh error as well.
    with session_scope(session_factory) as session:
        now = utc_now()
        session.add(
            JstTokenState(
                id=1,
                access_token=INIT_ACCESS_TOKEN,
                refresh_token=INIT_REFRESH_TOKEN,
                expires_at=now + timedelta(days=20),
                updated_at=now,
            )
        )

    observed_signs: list[str] = []

    def capture_sign_and_fail(request: httpx.Request) -> httpx.Response:
        form = _parse_form_body(request)
        if "sign" in form:
            observed_signs.append(form["sign"])
        # Intentionally echo secrets inside upstream msg to verify redaction.
        return httpx.Response(
            200,
            json={
                "code": 40001,
                "msg": (
                    f"invalid credential: {APP_SECRET} "
                    f"{INIT_ACCESS_TOKEN} {INIT_REFRESH_TOKEN}"
                ),
            },
        )

    with caplog.at_level(logging.DEBUG):
        with respx.mock(assert_all_called=True) as router:
            router.post(f"{BASE_URL}/open/inventory/query").mock(
                side_effect=capture_sign_and_fail
            )
            router.post(f"{BASE_URL}/open/timeout/test").mock(
                side_effect=httpx.ReadTimeout("network timeout")
            )
            router.post(f"{BASE_URL}/openWeb/auth/refreshToken").mock(
                side_effect=capture_sign_and_fail
            )

            async with httpx.AsyncClient() as http_client:
                token_manager = JstTokenManager(
                    session_factory,
                    settings,
                    http_client=http_client,
                )
                client = JushuitanClient(
                    settings=settings,
                    token_manager=token_manager,
                    rate_limiter=AsyncTokenBucket(rate_per_second=100.0),
                    http_client=http_client,
                    backoff_base=0.0,
                )

                with pytest.raises(JstApiError):
                    await client.post("/open/inventory/query", {"page_index": 1}, retryable=False)

                with pytest.raises(JstApiError):
                    await client.post("/open/timeout/test", {}, retryable=False)

                with pytest.raises(JstApiError):
                    await token_manager.refresh_token(force=True)

    assert len(observed_signs) >= 2
    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert APP_SECRET not in combined_logs
    assert INIT_ACCESS_TOKEN not in combined_logs
    assert INIT_REFRESH_TOKEN not in combined_logs
    for sign in observed_signs:
        assert sign not in combined_logs
    assert "[REDACTED]" in combined_logs
