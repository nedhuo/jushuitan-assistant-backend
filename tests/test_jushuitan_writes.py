"""Tests for JushuitanGateway order write methods and strict zero-retry policy."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.session import create_session_factory
from app.errors import JstApiError
from app.jushuitan import (
    AsyncTokenBucket,
    JstTokenManager,
    JushuitanClient,
    JushuitanGateway,
    verify_signature,
)

BASE_URL = "https://openapi.jushuitan.com"
APP_KEY = "test_write_app_key"
APP_SECRET = "test_write_app_secret"
ACCESS_TOKEN = "test_write_access_token"
REFRESH_TOKEN = "test_write_refresh_token"


def _make_settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        jst_base_url=BASE_URL,
        jst_app_key=APP_KEY,
        jst_app_secret=APP_SECRET,
        jst_access_token=ACCESS_TOKEN,
        jst_refresh_token=REFRESH_TOKEN,
        jst_rate_limit_qps=100.0,
    )


def _make_session_factory() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _parse_form_body(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _build_gateway(
    session_factory: sessionmaker[Session],
    settings: Settings,
    http_client: httpx.AsyncClient,
) -> JushuitanGateway:
    token_manager = JstTokenManager(session_factory, settings, http_client=http_client)
    client = JushuitanClient(
        settings=settings,
        token_manager=token_manager,
        rate_limiter=AsyncTokenBucket(rate_per_second=100.0),
        http_client=http_client,
        backoff_base=0.0,
    )
    return JushuitanGateway(client)


WriteCase = tuple[str, str, Callable[[JushuitanGateway], Awaitable[dict[str, Any]]], dict[str, Any]]


WRITE_METHOD_CASES: list[WriteCase] = [
    (
        "upload_order_label",
        "/open/jushuitan/order/label/upload",
        lambda gw: gw.upload_order_label(o_id=10001, labels=["APP_PASS", "URGENT"], action_type=1),
        {"o_id": 10001, "labels": ["APP_PASS", "URGENT"], "action_type": 1},
    ),
    (
        "mark_order_exception",
        "/open/webapi/orderapi/questionorder/questions",
        lambda gw: gw.mark_order_exception(
            o_id=10002,
            question_type="手工转异常",
            question_desc="收货地址不完整",
        ),
        {
            "o_ids": [10002],
            "question_type": "手工转异常",
            "question_desc": "收货地址不完整",
        },
    ),
    (
        "update_order_remark",
        "/open/jushuitan/order/remark/upload",
        lambda gw: gw.update_order_remark(o_id=10003, remark="客户要求发顺丰", is_append=False),
        {"o_id": 10003, "remark": "客户要求发顺丰", "is_append": False},
    ),
    (
        "modify_order_warehouse",
        "/open/orders/modifywms/upload",
        lambda gw: gw.modify_order_warehouse(o_id=10004, wms_co_id=8801),
        {"o_ids": [10004], "wms_co_id": 8801},
    ),
    (
        "modify_order_logistics",
        "/open/webapi/orderapi/modifyorder/modifyorderlc",
        lambda gw: gw.modify_order_logistics(o_id=10005, lc_id="SF"),
        {"o_ids": [10005], "lc_id": "SF"},
    ),
    (
        "cancel_order",
        "/open/jushuitan/orderbyoid/cancel",
        lambda gw: gw.cancel_order(o_id=10006, cancel_type="买家取消", remark="重复下单"),
        {"o_ids": [10006], "cancel_type": "买家取消", "remark": "重复下单"},
    ),
]


async def test_all_six_write_methods_paths_signatures_and_biz_payloads() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()
    captured_biz: dict[str, dict[str, Any]] = {}

    def make_responder(path: str) -> Callable[[httpx.Request], httpx.Response]:
        def _respond(request: httpx.Request) -> httpx.Response:
            assert (
                request.headers.get("content-type")
                == "application/x-www-form-urlencoded;charset=UTF-8"
            )
            form = _parse_form_body(request)
            assert form["app_key"] == APP_KEY
            assert form["access_token"] == ACCESS_TOKEN
            assert form["version"] == "2"
            assert form["charset"] == "utf-8"
            assert verify_signature(form, APP_SECRET, form["sign"]) is True
            captured_biz[path] = json.loads(form["biz"])
            return httpx.Response(
                200,
                json={"code": 0, "msg": "执行成功", "data": {"path": path, "success": True}},
            )

        return _respond

    with respx.mock(assert_all_called=True) as router:
        routes = {
            path: router.post(f"{BASE_URL}{path}").mock(side_effect=make_responder(path))
            for _, path, _, _ in WRITE_METHOD_CASES
        }

        async with httpx.AsyncClient() as http_client:
            gateway = _build_gateway(session_factory, settings, http_client)
            for _, path, invoke, expected_biz in WRITE_METHOD_CASES:
                result = await invoke(gateway)
                assert result == {"path": path, "success": True}
                assert captured_biz[path] == expected_biz
                assert routes[path].call_count == 1


async def test_write_methods_default_arguments() -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()
    captured_biz: dict[str, dict[str, Any]] = {}

    def make_responder(path: str) -> Callable[[httpx.Request], httpx.Response]:
        def _respond(request: httpx.Request) -> httpx.Response:
            form = _parse_form_body(request)
            assert verify_signature(form, APP_SECRET, form["sign"]) is True
            captured_biz[path] = json.loads(form["biz"])
            return httpx.Response(200, json={"code": 0, "msg": "执行成功", "data": {"ok": True}})

        return _respond

    with respx.mock(assert_all_called=True) as router:
        router.post(f"{BASE_URL}/open/jushuitan/order/label/upload").mock(
            side_effect=make_responder("/open/jushuitan/order/label/upload")
        )
        router.post(f"{BASE_URL}/open/webapi/orderapi/questionorder/questions").mock(
            side_effect=make_responder("/open/webapi/orderapi/questionorder/questions")
        )
        router.post(f"{BASE_URL}/open/jushuitan/order/remark/upload").mock(
            side_effect=make_responder("/open/jushuitan/order/remark/upload")
        )
        router.post(f"{BASE_URL}/open/jushuitan/orderbyoid/cancel").mock(
            side_effect=make_responder("/open/jushuitan/orderbyoid/cancel")
        )

        async with httpx.AsyncClient() as http_client:
            gateway = _build_gateway(session_factory, settings, http_client)
            await gateway.upload_order_label(o_id=20001, labels=["APP_PASS"])
            await gateway.mark_order_exception(o_id=20002)
            await gateway.update_order_remark(o_id=20003, remark="补发备注")
            await gateway.cancel_order(o_id=20004)

    assert captured_biz["/open/jushuitan/order/label/upload"] == {
        "o_id": 20001,
        "labels": ["APP_PASS"],
        "action_type": 1,
    }
    assert captured_biz["/open/webapi/orderapi/questionorder/questions"] == {
        "o_ids": [20002],
        "question_type": "手工转异常",
        "question_desc": "",
    }
    assert captured_biz["/open/jushuitan/order/remark/upload"] == {
        "o_id": 20003,
        "remark": "补发备注",
        "is_append": True,
    }
    assert captured_biz["/open/jushuitan/orderbyoid/cancel"] == {
        "o_ids": [20004],
        "cancel_type": "买家取消",
        "remark": "",
    }


@pytest.mark.parametrize(
    ("method_name", "path", "invoke", "_expected_biz"),
    WRITE_METHOD_CASES,
    ids=[case[0] for case in WRITE_METHOD_CASES],
)
async def test_write_method_never_retries_on_read_timeout(
    method_name: str,
    path: str,
    invoke: Callable[[JushuitanGateway], Awaitable[dict[str, Any]]],
    _expected_biz: dict[str, Any],
) -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()

    with respx.mock(assert_all_called=True) as router:
        route = router.post(f"{BASE_URL}{path}").mock(
            side_effect=httpx.ReadTimeout(f"{method_name} timed out")
        )
        async with httpx.AsyncClient() as http_client:
            gateway = _build_gateway(session_factory, settings, http_client)
            with pytest.raises(JstApiError) as exc_info:
                await invoke(gateway)

    assert route.call_count == 1
    assert exc_info.value.code == "JST_API_ERROR"
    assert exc_info.value.detail == {"path": path, "error_type": "ReadTimeout"}


@pytest.mark.parametrize(
    ("method_name", "path", "invoke", "_expected_biz"),
    WRITE_METHOD_CASES,
    ids=[case[0] for case in WRITE_METHOD_CASES],
)
async def test_write_method_never_retries_on_http_500(
    method_name: str,
    path: str,
    invoke: Callable[[JushuitanGateway], Awaitable[dict[str, Any]]],
    _expected_biz: dict[str, Any],
) -> None:
    session_factory = _make_session_factory()
    settings = _make_settings()

    with respx.mock(assert_all_called=True) as router:
        route = router.post(f"{BASE_URL}{path}").mock(
            return_value=httpx.Response(500, text=f"{method_name} upstream error")
        )
        async with httpx.AsyncClient() as http_client:
            gateway = _build_gateway(session_factory, settings, http_client)
            with pytest.raises(JstApiError) as exc_info:
                await invoke(gateway)

    assert route.call_count == 1
    assert exc_info.value.code == "JST_API_ERROR"
    assert exc_info.value.detail == {"path": path, "http_status": 500}
