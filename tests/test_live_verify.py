"""Unit tests for Stage 5 live integration verification harness (app/live_verify.py)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
import respx

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.session import create_session_factory
from app.errors import JstApiError
from app.jushuitan.client import JushuitanClient
from app.jushuitan.gateway import JushuitanGateway
from app.jushuitan.rate_limiter import AsyncTokenBucket
from app.jushuitan.signer import verify_signature
from app.jushuitan.token_manager import JstTokenManager
from app.live_verify import (
    CheckResult,
    LiveVerifier,
    format_json_report,
    format_text_report,
    main,
    missing_live_credentials,
)

BASE_URL = "https://openapi.jushuitan.com"
TEST_APP_KEY = "test_app_key_live_verify"
TEST_APP_SECRET = "ultra_secret_jst_app_secret_987654321"
TEST_ACCESS_TOKEN = "ultra_secret_jst_access_token_123456789"
TEST_REFRESH_TOKEN = "ultra_secret_jst_refresh_token_abcdef"
TEST_WEBHOOK_TOKEN = "ultra_secret_webhook_token_xyz"


def _make_settings(
    *,
    jst_app_key: str = TEST_APP_KEY,
    jst_app_secret: str = TEST_APP_SECRET,
    jst_access_token: str = TEST_ACCESS_TOKEN,
    jst_refresh_token: str = TEST_REFRESH_TOKEN,
    jst_webhook_token: str = TEST_WEBHOOK_TOKEN,
    default_release_label: str = "APP_PASS",
    default_low_stock_threshold: int = 5,
) -> Settings:
    return Settings(
        _env_file=None,
        database_url="sqlite:///:memory:",
        jst_base_url=BASE_URL,
        jst_app_key=jst_app_key,
        jst_app_secret=jst_app_secret,
        jst_access_token=jst_access_token,
        jst_refresh_token=jst_refresh_token,
        jst_webhook_token=jst_webhook_token,
        default_release_label=default_release_label,
        default_low_stock_threshold=default_low_stock_threshold,
    )


def _build_gateway_stack(
    settings: Settings,
    http_client: httpx.AsyncClient,
) -> tuple[JushuitanGateway, JushuitanClient, JstTokenManager, Any]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    token_manager = JstTokenManager(
        session_factory=session_factory,
        settings=settings,
        http_client=http_client,
    )
    client = JushuitanClient(
        settings=settings,
        token_manager=token_manager,
        rate_limiter=AsyncTokenBucket(rate_per_second=1000.0, capacity=1000.0),
        http_client=http_client,
        backoff_base=0.0,
    )
    gateway = JushuitanGateway(client=client)
    return gateway, client, token_manager, engine


def _parse_form_request(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.content.decode("utf-8"), keep_blank_values=True))


def test_missing_live_credentials_detection() -> None:
    empty_settings = _make_settings(jst_app_key="", jst_app_secret="  ", jst_access_token="")
    assert missing_live_credentials(empty_settings) == [
        "JST_APP_KEY",
        "JST_APP_SECRET",
        "JST_ACCESS_TOKEN",
    ]

    partial = _make_settings(jst_app_secret="", jst_access_token="   ")
    assert missing_live_credentials(partial) == ["JST_APP_SECRET", "JST_ACCESS_TOKEN"]

    complete = _make_settings()
    assert missing_live_credentials(complete) == []


def test_cli_exits_2_without_network_when_credentials_missing(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Network must never be called when credentials are missing")

    monkeypatch.setattr(httpx.AsyncClient, "post", _forbid_network)

    settings = _make_settings(
        jst_app_key="",
        jst_app_secret="secret-should-not-leak",
        jst_access_token="",
    )

    exit_code_text = main([], settings=settings)
    captured_text = capsys.readouterr()
    assert exit_code_text == 2
    assert "JST_APP_KEY" in captured_text.err
    assert "JST_ACCESS_TOKEN" in captured_text.err
    assert "secret-should-not-leak" not in captured_text.err
    assert "secret-should-not-leak" not in captured_text.out

    exit_code_json = main(["--json"], settings=settings)
    captured_json = capsys.readouterr()
    assert exit_code_json == 2
    parsed = json.loads(captured_json.out)
    assert parsed["ok"] is False
    assert parsed["error"] == "missing_credentials"
    assert parsed["missing_credentials"] == ["JST_APP_KEY", "JST_ACCESS_TOKEN"]
    assert "secret-should-not-leak" not in captured_json.out


@respx.mock
async def test_readonly_run_all_passes_checks_1_to_3_and_skips_write_and_webhook() -> None:
    settings = _make_settings()

    pii_name = "张*敏"
    pii_mobile = "138****5678"
    pii_cipher = "$pdd_cipher_99887766$"

    orders_route = respx.post(f"{BASE_URL}/open/orders/single/query").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "orders": [
                        {
                            "o_id": 1001,
                            "order_from": "淘宝",
                            "status": "WaitConfirm",
                            "receiver_name": pii_name,
                            "receiver_mobile": pii_mobile,
                        },
                        {
                            "o_id": 1002,
                            "order_from": "拼多多",
                            "status": "WaitOuterSent",
                            "receiver_address": pii_cipher,
                            "oaid": "oaid-opaque-token-1234",
                        },
                    ]
                },
            },
        )
    )
    suppliers_route = respx.post(
        f"{BASE_URL}/open/api/drp/inneropen/partner/channel/querymysupplier"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "datas": [
                        {"supplier_id": 1, "name": "上游供销商A"},
                        {"supplier_id": 2, "name": "上游供销商B"},
                    ]
                },
            },
        )
    )
    inventory_route = respx.post(f"{BASE_URL}/open/inventory/query").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "inventorys": [
                        # available = 20 - 4 = 16 (in_stock, not low_stock)
                        {
                            "sku_id": "SKU-OK",
                            "qty": 20,
                            "order_lock": 4,
                            "virtual_qty": 999,
                            "purchase_qty": 500,
                        },
                        # available = 5 - 2 = 3 (in_stock, low_stock <= 5)
                        {"sku_id": "SKU-LOW", "qty": 5, "order_lock": 2},
                        # available = 2 - 5 = -3 (out_of_stock even with virtual_qty=100)
                        {
                            "sku_id": "SKU-OUT",
                            "qty": 2,
                            "order_lock": 5,
                            "virtual_qty": 100,
                        },
                    ]
                },
            },
        )
    )
    remark_route = respx.post(f"{BASE_URL}/open/jushuitan/order/remark/upload").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {}})
    )
    label_route = respx.post(f"{BASE_URL}/open/jushuitan/order/label/upload").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {}})
    )

    async with httpx.AsyncClient() as http_client:
        gateway, client, token_manager, engine = _build_gateway_stack(settings, http_client)
        try:
            verifier = LiveVerifier(gateway=gateway, settings=settings, http_client=http_client)
            results = await verifier.run_all(days=3)
        finally:
            await client.aclose()
            await token_manager.aclose()
            engine.dispose()

    by_name = {item.name: item for item in results}
    assert by_name["orders_query"].status == "passed"
    assert by_name["orders_query"].details["order_count"] == 2
    assert by_name["orders_query"].details["order_froms"] == ["拼多多", "淘宝"]
    assert by_name["orders_query"].details["statuses"] == ["WaitConfirm", "WaitOuterSent"]
    assert by_name["orders_query"].details["has_encrypted_or_masked_fields"] is True
    assert set(by_name["orders_query"].details["encrypted_or_masked_fields"]) == {
        "oaid",
        "receiver_address",
        "receiver_mobile",
        "receiver_name",
    }

    # Verify raw PII values never appear anywhere in JSON or text output
    json_out = format_json_report(results, settings)
    text_out = format_text_report(results, settings)
    for pii_value in (pii_name, pii_mobile, pii_cipher, "oaid-opaque-token-1234"):
        assert pii_value not in json_out
        assert pii_value not in text_out

    assert by_name["suppliers_permission"].status == "passed"
    assert by_name["suppliers_permission"].details["supplier_count"] == 2

    # Verify inventory query omitted wms_co_id and used evaluate_supply (qty - order_lock only)
    assert inventory_route.called
    inv_form = _parse_form_request(inventory_route.calls[0].request)
    inv_biz = json.loads(inv_form["biz"])
    assert "wms_co_id" not in inv_biz

    assert by_name["inventory_query"].status == "passed"
    assert by_name["inventory_query"].details["inventory_count"] == 3
    assert by_name["inventory_query"].details["in_stock_count"] == 2
    assert by_name["inventory_query"].details["low_stock_count"] == 1
    assert by_name["inventory_query"].details["out_of_stock_count"] == 1
    samples_by_sku = {
        s["sku_id"]: s for s in by_name["inventory_query"].details["sample_evaluations"]
    }
    assert samples_by_sku["SKU-OK"]["available"] == 16
    assert samples_by_sku["SKU-LOW"]["low_stock"] is True
    assert samples_by_sku["SKU-OUT"]["available"] == -3
    assert samples_by_sku["SKU-OUT"]["in_stock"] is False

    # Write and webhook checks skipped by default, with zero write calls!
    assert by_name["write_release_and_remark"].status == "skipped"
    assert by_name["webhook_endpoint"].status == "skipped"
    assert orders_route.call_count == 1
    assert suppliers_route.call_count == 1
    assert remark_route.call_count == 0
    assert label_route.call_count == 0


async def test_check_suppliers_permission_returns_warning_on_permission_denied() -> None:
    settings = _make_settings()

    class _PermissionDeniedGateway:
        async def query_suppliers(self, **_kwargs: Any) -> dict[str, Any]:
            raise JstApiError(
                message="接口权限未开通，请联系聚水潭申请供销商查询权限",
                detail={
                    "jst_code": 10004,
                    "path": "/open/api/drp/inneropen/partner/channel/querymysupplier",
                },
            )

    verifier = LiveVerifier(
        gateway=_PermissionDeniedGateway(),  # type: ignore[arg-type]
        settings=settings,
    )
    result = await verifier.check_suppliers_permission()
    assert result.name == "suppliers_permission"
    assert result.status == "warning"
    assert "权限" in result.message
    assert result.details["jst_code"] == 10004


async def test_check_suppliers_permission_returns_failed_on_unexpected_error() -> None:
    settings = _make_settings()

    class _ServerErrorGateway:
        async def query_suppliers(self, **_kwargs: Any) -> dict[str, Any]:
            raise JstApiError(
                message="聚水潭服务暂时不可用（HTTP 503）",
                detail={"http_status": 503},
            )

    verifier = LiveVerifier(
        gateway=_ServerErrorGateway(),  # type: ignore[arg-type]
        settings=settings,
    )
    result = await verifier.check_suppliers_permission()
    assert result.status == "failed"


async def test_double_safety_guard_skips_unless_both_allow_write_and_test_o_id() -> None:
    settings = _make_settings()
    write_calls: list[str] = []

    class _SpyGateway:
        async def update_order_remark(self, **kwargs: Any) -> dict[str, Any]:
            write_calls.append(f"remark:{kwargs}")
            return {}

        async def upload_order_label(self, **kwargs: Any) -> dict[str, Any]:
            write_calls.append(f"label:{kwargs}")
            return {}

        async def query_orders(self, **kwargs: Any) -> dict[str, Any]:
            write_calls.append(f"query:{kwargs}")
            return {"orders": []}

    verifier = LiveVerifier(
        gateway=_SpyGateway(),  # type: ignore[arg-type]
        settings=settings,
    )

    # 1. Neither provided
    res_neither = await verifier.check_write_release_and_remark(
        test_o_id=None,
        allow_write=False,
    )
    assert res_neither.status == "skipped"
    assert res_neither.message == "未同时提供 --allow-write 与 --test-o-id，跳过写接口验证"

    # 2. allow_write=True alone
    res_allow_only = await verifier.check_write_release_and_remark(
        test_o_id=None,
        allow_write=True,
    )
    assert res_allow_only.status == "skipped"
    assert res_allow_only.message == "未同时提供 --allow-write 与 --test-o-id，跳过写接口验证"

    # 3. test_o_id alone
    res_oid_only = await verifier.check_write_release_and_remark(
        test_o_id=888001,
        allow_write=False,
    )
    assert res_oid_only.status == "skipped"
    assert res_oid_only.message == "未同时提供 --allow-write 与 --test-o-id，跳过写接口验证"

    assert write_calls == []


async def test_write_check_executes_remark_then_label_then_poll_to_wait_outer_sent() -> None:
    settings = _make_settings(default_release_label="APP_PASS")
    call_sequence: list[tuple[str, dict[str, Any]]] = []
    poll_statuses = iter(["WaitConfirm", "WaitOuterSent"])

    class _WriteFlowGateway:
        async def update_order_remark(self, *, o_id: int, remark: str) -> dict[str, Any]:
            call_sequence.append(("remark", {"o_id": o_id, "remark": remark}))
            return {"code": 0}

        async def upload_order_label(self, *, o_id: int, labels: list[str]) -> dict[str, Any]:
            call_sequence.append(("label", {"o_id": o_id, "labels": labels}))
            return {"code": 0}

        async def query_orders(self, *, o_ids: list[int]) -> dict[str, Any]:
            status = next(poll_statuses)
            call_sequence.append(("poll", {"o_ids": o_ids, "status": status}))
            return {"orders": [{"o_id": o_ids[0], "status": status}]}

    verifier = LiveVerifier(
        gateway=_WriteFlowGateway(),  # type: ignore[arg-type]
        settings=settings,
    )
    result = await verifier.check_write_release_and_remark(
        test_o_id=900123,
        allow_write=True,
        poll_attempts=3,
        poll_interval_sec=0.0,
    )

    assert result.status == "passed"
    assert [step for step, _ in call_sequence] == ["remark", "label", "poll", "poll"]
    assert call_sequence[0][1] == {"o_id": 900123, "remark": "[live_verify] 测试备注"}
    assert call_sequence[1][1] == {"o_id": 900123, "labels": ["APP_PASS"]}
    assert result.details["o_id"] == 900123
    assert result.details["final_status"] == "WaitOuterSent"
    assert result.details["transitioned_to_wait_outer_sent"] is True
    assert result.details["poll_attempts_used"] == 2
    assert isinstance(result.details["elapsed_seconds"], float)
    assert result.details["elapsed_seconds"] >= 0.0


async def test_write_check_aborts_label_if_remark_fails() -> None:
    settings = _make_settings()
    label_called = False

    class _RemarkFailGateway:
        async def update_order_remark(self, **_kwargs: Any) -> dict[str, Any]:
            raise JstApiError("备注接口写入被拒绝")

        async def upload_order_label(self, **_kwargs: Any) -> dict[str, Any]:
            nonlocal label_called
            label_called = True
            return {}

    verifier = LiveVerifier(
        gateway=_RemarkFailGateway(),  # type: ignore[arg-type]
        settings=settings,
    )
    result = await verifier.check_write_release_and_remark(
        test_o_id=900124,
        allow_write=True,
        poll_interval_sec=0.0,
    )
    assert result.status == "failed"
    assert result.details["step"] == "remark"
    assert label_called is False


@respx.mock
async def test_check_webhook_endpoint_signed_request_and_response_validation() -> None:
    settings = _make_settings()
    webhook_url = "https://assistant.example.com/webhooks/jushuitan/inventory"

    captured_requests: list[httpx.Request] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json={"code": "0", "msg": "执行成功"})

    respx.post(webhook_url).mock(side_effect=_ok_handler)

    async with httpx.AsyncClient() as http_client:
        gateway, client, token_manager, engine = _build_gateway_stack(settings, http_client)
        try:
            verifier = LiveVerifier(gateway=gateway, settings=settings, http_client=http_client)
            passed = await verifier.check_webhook_endpoint(webhook_url=webhook_url)
        finally:
            await client.aclose()
            await token_manager.aclose()
            engine.dispose()

    assert passed.status == "passed"
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.headers["X-Webhook-Token"] == TEST_WEBHOOK_TOKEN
    form_params = _parse_form_request(req)
    assert form_params["app_key"] == TEST_APP_KEY
    assert "sign" in form_params
    assert "access_token" not in form_params
    assert verify_signature(form_params, TEST_APP_SECRET, form_params["sign"]) is True
    biz = json.loads(form_params["biz"])
    assert isinstance(biz, list) and len(biz) == 1
    assert "sku_id" in biz[0] and "qty" in biz[0] and "order_lock" in biz[0]

    # Non-zero code must fail
    fail_url = "https://assistant.example.com/webhooks/jushuitan/inventory-fail"
    respx.post(fail_url).mock(
        return_value=httpx.Response(200, json={"code": "1", "msg": "签名校验失败"})
    )
    async with httpx.AsyncClient() as http_client:
        gateway, client, token_manager, engine = _build_gateway_stack(settings, http_client)
        try:
            verifier = LiveVerifier(gateway=gateway, settings=settings, http_client=http_client)
            failed = await verifier.check_webhook_endpoint(webhook_url=fail_url)
        finally:
            await client.aclose()
            await token_manager.aclose()
            engine.dispose()

    assert failed.status == "failed"
    assert failed.details["response_body"]["code"] == "1"


async def test_no_secret_values_ever_appear_in_json_or_text_reports() -> None:
    settings = _make_settings()

    class _LeakyErrorGateway:
        async def query_orders(self, **_kwargs: Any) -> dict[str, Any]:
            raise JstApiError(
                f"upstream echoed secret={TEST_APP_SECRET} token={TEST_ACCESS_TOKEN} "
                f"refresh={TEST_REFRESH_TOKEN} webhook={TEST_WEBHOOK_TOKEN}"
            )

        async def query_suppliers(self, **_kwargs: Any) -> dict[str, Any]:
            raise JstApiError(
                f"无权限访问 secret={TEST_APP_SECRET} token={TEST_ACCESS_TOKEN}",
                detail={"jst_code": 403},
            )

        async def query_inventory(self, **_kwargs: Any) -> dict[str, Any]:
            return {"inventorys": [{"sku_id": "SKU-1", "qty": 10, "order_lock": 1}]}

    verifier = LiveVerifier(
        gateway=_LeakyErrorGateway(),  # type: ignore[arg-type]
        settings=settings,
    )
    results = await verifier.run_all(days=3)

    json_report = format_json_report(results, settings)
    text_report = format_text_report(results, settings)

    for secret in (
        TEST_APP_SECRET,
        TEST_ACCESS_TOKEN,
        TEST_REFRESH_TOKEN,
        TEST_WEBHOOK_TOKEN,
    ):
        assert secret not in json_report
        assert secret not in text_report

    assert "[REDACTED]" in json_report
    assert "[REDACTED]" in text_report


def test_cli_exit_codes_and_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    settings = _make_settings()

    class _WarningOnlyVerifier(LiveVerifier):
        async def run_all(self, **_kwargs: Any) -> list[CheckResult]:
            return [
                CheckResult(name="orders_query", status="passed", message="ok"),
                CheckResult(name="suppliers_permission", status="warning", message="no perm"),
                CheckResult(name="inventory_query", status="passed", message="ok"),
                CheckResult(name="write_release_and_remark", status="skipped", message="skipped"),
                CheckResult(name="webhook_endpoint", status="skipped", message="skipped"),
            ]

    class _FailingVerifier(LiveVerifier):
        async def run_all(self, **_kwargs: Any) -> list[CheckResult]:
            return [
                CheckResult(name="orders_query", status="failed", message="boom"),
            ]

    dummy_gateway = object()
    ok_code = main(
        ["--days", "5", "--json"],
        settings=settings,
        verifier=_WarningOnlyVerifier(gateway=dummy_gateway, settings=settings),  # type: ignore[arg-type]
    )
    ok_out = capsys.readouterr().out
    assert ok_code == 0
    ok_payload = json.loads(ok_out)
    assert ok_payload["ok"] is True
    assert ok_payload["summary"] == {"passed": 2, "failed": 0, "warning": 1, "skipped": 2}

    fail_code = main(
        ["--days", "3"],
        settings=settings,
        verifier=_FailingVerifier(gateway=dummy_gateway, settings=settings),  # type: ignore[arg-type]
    )
    fail_out = capsys.readouterr().out
    assert fail_code == 1
    assert "[FAILED] orders_query: boom" in fail_out

    with pytest.raises(SystemExit) as exc_info:
        main(["--days", "8"], settings=settings)
    assert exc_info.value.code == 2
