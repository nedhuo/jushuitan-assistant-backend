"""Live integration verification harness for Jushuitan Open Platform (PRD §5.1 / DEV_PLAN §5)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal

import httpx

from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.models import utc_now
from app.db.session import create_session_factory
from app.errors import AppError, JstApiError, JstRateLimitedError
from app.jushuitan.client import JushuitanClient
from app.jushuitan.gateway import JushuitanGateway
from app.jushuitan.signer import sign_params
from app.jushuitan.token_manager import FORM_CONTENT_TYPE, JstTokenManager
from app.services.supply_service import evaluate_supply
from app.services.sync_service import format_jst_time

logger = logging.getLogger(__name__)

CheckStatus = Literal["passed", "failed", "skipped", "warning"]

MAX_LIVE_VERIFY_DAYS = 7
DEFAULT_LIVE_VERIFY_DAYS = 3
DEFAULT_REMARK = "[live_verify] 测试备注"
WEBHOOK_EXPECTED_BODY: dict[str, str] = {"code": "0", "msg": "执行成功"}

REQUIRED_LIVE_CREDENTIALS: tuple[tuple[str, str], ...] = (
    ("jst_app_key", "JST_APP_KEY"),
    ("jst_app_secret", "JST_APP_SECRET"),
    ("jst_access_token", "JST_ACCESS_TOKEN"),
)

_PERMISSION_DENIED_KEYWORDS: tuple[str, ...] = (
    "权限",
    "无权",
    "未开通",
    "未授权",
    "未开启",
    "permission",
    "forbidden",
    "unauthorized",
    "access denied",
    "no auth",
)
_PERMISSION_DENIED_CODES: frozenset[Any] = frozenset(
    {401, 403, "401", "403", 10004, "10004", 10005, "10005"}
)

_PII_CANDIDATE_FIELDS: frozenset[str] = frozenset(
    {
        "receiver_name",
        "receiver_mobile",
        "receiver_phone",
        "receiver_address",
        "receiver_state",
        "receiver_city",
        "receiver_district",
        "shop_buyer_id",
        "buyer_id",
        "buyer_nick",
        "open_id",
        "oaid",
    }
)
_PII_FIELD_SUFFIXES: tuple[str, ...] = (
    "_mobile",
    "_phone",
    "_address",
    "_oaid",
    "_cipher",
    "_encrypt",
)


@dataclass
class CheckResult:
    """Structured outcome for a single live integration verification check."""

    name: str
    status: CheckStatus
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the check result to a JSON-compatible dictionary."""
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "details": self.details,
        }


def missing_live_credentials(settings: Settings) -> list[str]:
    """Return environment variable names of required Jushuitan credentials that are missing.

    Checks ``JST_APP_KEY``, ``JST_APP_SECRET``, and ``JST_ACCESS_TOKEN`` without ever
    exposing or logging credential values.
    """
    missing: list[str] = []
    for attr_name, env_name in REQUIRED_LIVE_CREDENTIALS:
        raw_value = getattr(settings, attr_name, "")
        if not isinstance(raw_value, str) or not raw_value.strip():
            missing.append(env_name)
    return missing


def _collect_secrets(settings: Settings) -> tuple[str, ...]:
    candidates = (
        settings.jst_app_secret,
        settings.jst_access_token,
        settings.jst_refresh_token,
        settings.jst_webhook_token,
        settings.jwt_secret_key,
        settings.mcp_api_key,
    )
    return tuple(value for value in candidates if isinstance(value, str) and value.strip())


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _redact_value(value: Any, secrets: tuple[str, ...]) -> Any:
    if not secrets:
        return value
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    return value


def _extract_rows(payload: Any, candidate_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []

    container = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    for key in candidate_keys:
        rows = container.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]

    raw_data = payload.get("data")
    if isinstance(raw_data, list):
        return [row for row in raw_data if isinstance(row, dict)]
    return []


def _is_pii_candidate_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _PII_CANDIDATE_FIELDS or lowered.endswith(_PII_FIELD_SUFFIXES)


def _looks_encrypted_or_masked(key: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if key.lower() == "oaid":
        return True
    if "*" in text:
        return True
    if (
        (text.startswith("$") and text.endswith("$"))
        or (text.startswith("~") and text.endswith("~"))
        or (text.startswith("#") and text.endswith("#"))
    ):
        return True
    if "$" in text and len(text) >= 8:
        return True
    return text.endswith("==") and len(text) >= 16


def _detect_encrypted_or_masked_fields(orders: list[dict[str, Any]]) -> list[str]:
    """Return sorted field names that contain masked/encrypted values (never returns values)."""
    detected: set[str] = set()
    for order in orders:
        for key, value in order.items():
            if _is_pii_candidate_key(key) and _looks_encrypted_or_masked(key, value):
                detected.add(key)
    return sorted(detected)


def _is_permission_denied_error(exc: JstApiError) -> bool:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    if detail.get("http_status") in (401, 403):
        return True
    if detail.get("jst_code") in _PERMISSION_DENIED_CODES:
        return True
    lowered = exc.message.lower()
    return any(keyword in lowered for keyword in _PERMISSION_DENIED_KEYWORDS)


def _validate_days(days: int) -> None:
    if isinstance(days, bool) or days < 1 or days > MAX_LIVE_VERIFY_DAYS:
        raise ValueError(f"days 必须在 1 到 {MAX_LIVE_VERIFY_DAYS} 之间")


class LiveVerifier:
    """Executes staged live integration verification checks against Jushuitan Open Platform."""

    def __init__(
        self,
        gateway: JushuitanGateway,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._gateway = gateway
        self._settings = settings
        self._http_client = http_client

    def _secrets(self) -> tuple[str, ...]:
        return _collect_secrets(self._settings)

    def _safe_message(self, message: str) -> str:
        return _redact_text(message, self._secrets())

    def _safe_details(self, details: dict[str, Any]) -> dict[str, Any]:
        return _redact_value(details, self._secrets())

    async def check_orders_query(self, *, days: int = DEFAULT_LIVE_VERIFY_DAYS) -> CheckResult:
        """PRD §5.1 #1: Verify /open/orders/single/query channels, statuses, and masked fields."""
        _validate_days(days)
        end_dt = utc_now()
        start_dt = end_dt - timedelta(days=days)
        modified_begin = format_jst_time(start_dt)
        modified_end = format_jst_time(end_dt)

        try:
            payload = await self._gateway.query_orders(
                modified_begin=modified_begin,
                modified_end=modified_end,
                page_index=1,
                page_size=100,
            )
        except (JstApiError, JstRateLimitedError, AppError, Exception) as exc:
            return CheckResult(
                name="orders_query",
                status="failed",
                message=self._safe_message(f"订单查询接口验证失败: {exc}"),
                details=self._safe_details(
                    {
                        "days": days,
                        "modified_begin": modified_begin,
                        "modified_end": modified_end,
                        "error_type": type(exc).__name__,
                    }
                ),
            )

        orders = _extract_rows(payload, ("orders", "datas", "data"))
        order_froms = sorted(
            {
                str(order["order_from"]).strip()
                for order in orders
                if order.get("order_from") is not None and str(order["order_from"]).strip()
            }
        )
        statuses = sorted(
            {
                str(order["status"]).strip()
                for order in orders
                if order.get("status") is not None and str(order["status"]).strip()
            }
        )
        encrypted_fields = _detect_encrypted_or_masked_fields(orders)

        return CheckResult(
            name="orders_query",
            status="passed",
            message=(
                f"订单查询成功（近 {days} 天）：共 {len(orders)} 笔，"
                f"渠道 {len(order_froms)} 个，状态 {len(statuses)} 种"
            ),
            details=self._safe_details(
                {
                    "days": days,
                    "modified_begin": modified_begin,
                    "modified_end": modified_end,
                    "order_count": len(orders),
                    "order_froms": order_froms,
                    "statuses": statuses,
                    "has_encrypted_or_masked_fields": bool(encrypted_fields),
                    "encrypted_or_masked_fields": encrypted_fields,
                }
            ),
        )

    async def check_suppliers_permission(self) -> CheckResult:
        """PRD §5.1 #3: Verify /open/api/drp/inneropen/partner/channel/querymysupplier access."""
        try:
            payload = await self._gateway.query_suppliers(page_index=1, page_size=100)
        except JstApiError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if _is_permission_denied_error(exc):
                return CheckResult(
                    name="suppliers_permission",
                    status="warning",
                    message=(
                        "供销商查询接口权限未开通或被拒绝，请向聚水潭开放平台申请 "
                        "/open/api/drp/inneropen/partner/channel/querymysupplier 权限"
                        "（未开通期间系统可降级运行）"
                    ),
                    details=self._safe_details(
                        {
                            "jst_code": detail.get("jst_code"),
                            "http_status": detail.get("http_status"),
                            "upstream_message": exc.message,
                        }
                    ),
                )
            return CheckResult(
                name="suppliers_permission",
                status="failed",
                message=self._safe_message(f"供销商查询接口调用失败: {exc.message}"),
                details=self._safe_details(
                    {
                        "jst_code": detail.get("jst_code"),
                        "http_status": detail.get("http_status"),
                        "error_type": type(exc).__name__,
                    }
                ),
            )
        except (JstRateLimitedError, AppError, Exception) as exc:
            return CheckResult(
                name="suppliers_permission",
                status="failed",
                message=self._safe_message(f"供销商查询接口调用异常: {exc}"),
                details=self._safe_details({"error_type": type(exc).__name__}),
            )

        suppliers = _extract_rows(payload, ("datas", "suppliers", "list", "data"))
        return CheckResult(
            name="suppliers_permission",
            status="passed",
            message=f"供销商查询接口权限已开通，共返回 {len(suppliers)} 条供销商记录",
            details={"supplier_count": len(suppliers)},
        )

    async def check_inventory_query(self, *, days: int = DEFAULT_LIVE_VERIFY_DAYS) -> CheckResult:
        """Verify aggregated /open/inventory/query without wms_co_id using evaluate_supply."""
        _validate_days(days)
        end_dt = utc_now()
        start_dt = end_dt - timedelta(days=days)
        modified_begin = format_jst_time(start_dt)
        modified_end = format_jst_time(end_dt)

        try:
            payload = await self._gateway.query_inventory(
                modified_begin=modified_begin,
                modified_end=modified_end,
                page_index=1,
                page_size=100,
            )
        except (JstApiError, JstRateLimitedError, AppError, Exception) as exc:
            return CheckResult(
                name="inventory_query",
                status="failed",
                message=self._safe_message(f"汇总库存查询接口验证失败: {exc}"),
                details=self._safe_details(
                    {
                        "days": days,
                        "modified_begin": modified_begin,
                        "modified_end": modified_end,
                        "error_type": type(exc).__name__,
                    }
                ),
            )

        rows = _extract_rows(payload, ("inventorys", "datas", "data"))
        threshold = self._settings.default_low_stock_threshold
        in_stock_count = 0
        low_stock_count = 0
        out_of_stock_count = 0
        samples: list[dict[str, Any]] = []

        for item in rows:
            raw_sku_id = item.get("sku_id")
            sku_id = str(raw_sku_id).strip() if raw_sku_id is not None else ""
            if "qty" not in item or item["qty"] is None:
                return CheckResult(
                    name="inventory_query",
                    status="failed",
                    message=f"汇总库存返回记录缺少 qty 字段（sku_id={sku_id or '<empty>'}）",
                    details={"sku_id": sku_id, "inventory_count": len(rows)},
                )
            try:
                qty = int(item["qty"])
                raw_lock = item.get("order_lock", 0)
                order_lock = int(raw_lock) if raw_lock is not None else 0
            except (TypeError, ValueError):
                return CheckResult(
                    name="inventory_query",
                    status="failed",
                    message=f"汇总库存数值字段解析失败（sku_id={sku_id or '<empty>'}）",
                    details={"sku_id": sku_id, "inventory_count": len(rows)},
                )

            evaluation = evaluate_supply(qty, order_lock, low_stock_threshold=threshold)
            if evaluation.in_stock:
                in_stock_count += 1
            else:
                out_of_stock_count += 1
            if evaluation.low_stock:
                low_stock_count += 1

            if len(samples) < 5:
                samples.append(
                    {
                        "sku_id": sku_id,
                        "qty": evaluation.qty,
                        "order_lock": evaluation.order_lock,
                        "available": evaluation.available,
                        "in_stock": evaluation.in_stock,
                        "low_stock": evaluation.low_stock,
                    }
                )

        return CheckResult(
            name="inventory_query",
            status="passed",
            message=(
                f"汇总库存查询成功（近 {days} 天，不传 wms_co_id）：共 {len(rows)} 条，"
                f"有货 {in_stock_count} / 低库存 {low_stock_count} / 缺货 {out_of_stock_count}"
            ),
            details=self._safe_details(
                {
                    "days": days,
                    "modified_begin": modified_begin,
                    "modified_end": modified_end,
                    "inventory_count": len(rows),
                    "in_stock_count": in_stock_count,
                    "low_stock_count": low_stock_count,
                    "out_of_stock_count": out_of_stock_count,
                    "low_stock_threshold": threshold,
                    "sample_evaluations": samples,
                }
            ),
        )

    async def check_write_release_and_remark(
        self,
        *,
        test_o_id: int | None,
        allow_write: bool,
        release_label: str | None = None,
        remark: str = DEFAULT_REMARK,
        poll_attempts: int = 3,
        poll_interval_sec: float = 2.0,
    ) -> CheckResult:
        """PRD §5.1 #2 & DEV_PLAN §5 #4: Verify remark + release label + WaitOuterSent latency."""
        # Double safety guard: require BOTH allow_write=True and explicit test_o_id.
        if not allow_write or test_o_id is None:
            return CheckResult(
                name="write_release_and_remark",
                status="skipped",
                message="未同时提供 --allow-write 与 --test-o-id，跳过写接口验证",
                details={
                    "allow_write": bool(allow_write),
                    "test_o_id_provided": test_o_id is not None,
                },
            )

        effective_label = (
            release_label if release_label is not None else self._settings.default_release_label
        ).strip()
        if not effective_label:
            return CheckResult(
                name="write_release_and_remark",
                status="failed",
                message="放行标签不能为空，无法执行写接口验证",
                details={"o_id": test_o_id},
            )

        try:
            await self._gateway.update_order_remark(o_id=test_o_id, remark=remark)
        except (JstApiError, JstRateLimitedError, AppError, Exception) as exc:
            return CheckResult(
                name="write_release_and_remark",
                status="failed",
                message=self._safe_message(f"写入测试备注失败（未执行打标）: {exc}"),
                details=self._safe_details(
                    {"o_id": test_o_id, "step": "remark", "error_type": type(exc).__name__}
                ),
            )

        try:
            await self._gateway.upload_order_label(o_id=test_o_id, labels=[effective_label])
        except (JstApiError, JstRateLimitedError, AppError, Exception) as exc:
            return CheckResult(
                name="write_release_and_remark",
                status="failed",
                message=self._safe_message(f"写入放行标签失败: {exc}"),
                details=self._safe_details(
                    {
                        "o_id": test_o_id,
                        "release_label": effective_label,
                        "step": "label",
                        "error_type": type(exc).__name__,
                    }
                ),
            )

        attempts_limit = max(1, poll_attempts)
        start_mono = time.monotonic()
        final_status: str | None = None
        transitioned = False
        attempts_used = 0

        for attempt in range(1, attempts_limit + 1):
            attempts_used = attempt
            try:
                poll_payload = await self._gateway.query_orders(o_ids=[test_o_id])
            except (JstApiError, JstRateLimitedError, AppError, Exception) as exc:
                elapsed = round(time.monotonic() - start_mono, 3)
                return CheckResult(
                    name="write_release_and_remark",
                    status="failed",
                    message=self._safe_message(f"打标后轮询订单状态失败: {exc}"),
                    details=self._safe_details(
                        {
                            "o_id": test_o_id,
                            "release_label": effective_label,
                            "step": "poll",
                            "poll_attempts_used": attempts_used,
                            "elapsed_seconds": elapsed,
                            "error_type": type(exc).__name__,
                        }
                    ),
                )

            rows = _extract_rows(poll_payload, ("orders", "datas", "data"))
            matched = next(
                (row for row in rows if str(row.get("o_id")) == str(test_o_id)),
                rows[0] if rows else None,
            )
            if matched is not None and matched.get("status") is not None:
                final_status = str(matched["status"]).strip()
            if final_status == "WaitOuterSent":
                transitioned = True
                break
            if attempt < attempts_limit and poll_interval_sec > 0:
                await asyncio.sleep(poll_interval_sec)

        elapsed_seconds = round(time.monotonic() - start_mono, 3)
        details = self._safe_details(
            {
                "o_id": test_o_id,
                "release_label": effective_label,
                "final_status": final_status,
                "transitioned_to_wait_outer_sent": transitioned,
                "poll_attempts_used": attempts_used,
                "elapsed_seconds": elapsed_seconds,
            }
        )

        if transitioned:
            return CheckResult(
                name="write_release_and_remark",
                status="passed",
                message=(
                    f"写接口验证通过：订单 {test_o_id} 备注与打标（{effective_label}）成功，"
                    f"流转至 WaitOuterSent 耗时 {elapsed_seconds:.3f}s"
                ),
                details=details,
            )

        return CheckResult(
            name="write_release_and_remark",
            status="warning",
            message=(
                f"订单 {test_o_id} 备注与打标（{effective_label}）成功，但轮询 {attempts_used} 次"
                f"（{elapsed_seconds:.3f}s）后状态仍为 {final_status or '未知'}，"
                "请核对 ERP 自动审单策略"
            ),
            details=details,
        )

    async def check_webhook_endpoint(self, *, webhook_url: str | None) -> CheckResult:
        """DEV_PLAN §5 #5: Probe webhook endpoint with signed business_sku_syn payload."""
        if webhook_url is None or not webhook_url.strip():
            return CheckResult(
                name="webhook_endpoint",
                status="skipped",
                message="未提供 --webhook-url，跳过库存 Webhook 回调验证",
                details={},
            )

        target_url = webhook_url.strip()
        biz_payload = [
            {
                "sku_id": "LIVE-VERIFY-TEST-SKU",
                "qty": 10,
                "order_lock": 2,
                "modified": format_jst_time(utc_now()),
            }
        ]
        form_params: dict[str, str] = {
            "app_key": self._settings.jst_app_key,
            "timestamp": str(int(time.time())),
            "version": "2",
            "charset": "utf-8",
            "biz": json.dumps(biz_payload, ensure_ascii=False, separators=(",", ":")),
        }
        form_params["sign"] = sign_params(form_params, self._settings.jst_app_secret)

        headers: dict[str, str] = {"Content-Type": FORM_CONTENT_TYPE}
        if self._settings.jst_webhook_token.strip():
            headers["X-Webhook-Token"] = self._settings.jst_webhook_token.strip()

        try:
            if self._http_client is not None:
                response = await self._http_client.post(
                    target_url,
                    data=form_params,
                    headers=headers,
                )
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    response = await client.post(
                        target_url,
                        data=form_params,
                        headers=headers,
                    )
        except httpx.HTTPError as exc:
            return CheckResult(
                name="webhook_endpoint",
                status="failed",
                message=self._safe_message(f"库存 Webhook 请求失败: {exc}"),
                details=self._safe_details(
                    {"webhook_url": target_url, "error_type": type(exc).__name__}
                ),
            )

        try:
            body = response.json()
        except ValueError:
            return CheckResult(
                name="webhook_endpoint",
                status="failed",
                message=f"库存 Webhook 返回非 JSON 响应（HTTP {response.status_code}）",
                details=self._safe_details(
                    {"webhook_url": target_url, "http_status": response.status_code}
                ),
            )

        if response.status_code != 200 or body != WEBHOOK_EXPECTED_BODY:
            return CheckResult(
                name="webhook_endpoint",
                status="failed",
                message=(
                    f"库存 Webhook 响应不符合预期（HTTP {response.status_code}，"
                    f"code={body.get('code') if isinstance(body, dict) else None}）"
                ),
                details=self._safe_details(
                    {
                        "webhook_url": target_url,
                        "http_status": response.status_code,
                        "response_body": body,
                    }
                ),
            )

        return CheckResult(
            name="webhook_endpoint",
            status="passed",
            message="库存 Webhook 签名回调验证通过（HTTP 200 且返回 code=0 执行成功）",
            details=self._safe_details(
                {
                    "webhook_url": target_url,
                    "http_status": response.status_code,
                    "response_code": body["code"],
                }
            ),
        )

    async def run_all(
        self,
        *,
        days: int = DEFAULT_LIVE_VERIFY_DAYS,
        test_o_id: int | None = None,
        allow_write: bool = False,
        webhook_url: str | None = None,
        poll_attempts: int = 3,
        poll_interval_sec: float = 2.0,
    ) -> list[CheckResult]:
        """Run all live integration verification checks in order."""
        return [
            await self.check_orders_query(days=days),
            await self.check_suppliers_permission(),
            await self.check_inventory_query(days=days),
            await self.check_write_release_and_remark(
                test_o_id=test_o_id,
                allow_write=allow_write,
                poll_attempts=poll_attempts,
                poll_interval_sec=poll_interval_sec,
            ),
            await self.check_webhook_endpoint(webhook_url=webhook_url),
        ]


def build_report_payload(results: Sequence[CheckResult], settings: Settings) -> dict[str, Any]:
    """Build a sanitized, machine-readable verification report dictionary."""
    secrets = _collect_secrets(settings)
    counts = {
        "passed": sum(1 for item in results if item.status == "passed"),
        "failed": sum(1 for item in results if item.status == "failed"),
        "warning": sum(1 for item in results if item.status == "warning"),
        "skipped": sum(1 for item in results if item.status == "skipped"),
    }
    payload = {
        "ok": counts["failed"] == 0,
        "summary": counts,
        "results": [item.to_dict() for item in results],
    }
    return _redact_value(payload, secrets)


def format_json_report(results: Sequence[CheckResult], settings: Settings) -> str:
    """Format verification results as sanitized JSON."""
    payload = build_report_payload(results, settings)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    return _redact_text(rendered, _collect_secrets(settings))


def format_text_report(results: Sequence[CheckResult], settings: Settings) -> str:
    """Format verification results as a human-readable sanitized text report."""
    payload = build_report_payload(results, settings)
    lines = ["=== 聚水潭真实接口联调门禁报告 ==="]
    for item in payload["results"]:
        tag = item["status"].upper()
        lines.append(f"[{tag}] {item['name']}: {item['message']}")
    summary = payload["summary"]
    lines.append(
        "汇总: "
        f"passed={summary['passed']} "
        f"warning={summary['warning']} "
        f"skipped={summary['skipped']} "
        f"failed={summary['failed']}"
    )
    rendered = "\n".join(lines)
    return _redact_text(rendered, _collect_secrets(settings))


def _days_arg_type(raw_value: str) -> int:
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("days 必须为整数") from exc
    if value < 1 or value > MAX_LIVE_VERIFY_DAYS:
        raise argparse.ArgumentTypeError(f"days 必须在 1 到 {MAX_LIVE_VERIFY_DAYS} 之间")
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for ``python -m app.live_verify``."""
    parser = argparse.ArgumentParser(
        prog="python -m app.live_verify",
        description="聚水潭开放平台真实接口联调门禁验证工具（PRD §5.1 / DEV_PLAN §5）",
    )
    parser.add_argument(
        "--days",
        type=_days_arg_type,
        default=DEFAULT_LIVE_VERIFY_DAYS,
        help="订单与库存查询回溯天数（1..7，默认 3）",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        help="显式允许执行写接口验证（必须同时提供 --test-o-id 才会执行）",
    )
    parser.add_argument(
        "--test-o-id",
        type=int,
        default=None,
        help="指定用于写接口验证的测试订单内部单号 o_id（必须同时提供 --allow-write）",
    )
    parser.add_argument(
        "--webhook-url",
        type=str,
        default=None,
        help="待探测的库存 Webhook 回调 URL（如 https://example.com/webhooks/jushuitan/inventory）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="以机器可读 JSON 格式输出验证报告",
    )
    return parser


async def _run_with_default_verifier(
    settings: Settings,
    *,
    days: int,
    test_o_id: int | None,
    allow_write: bool,
    webhook_url: str | None,
) -> list[CheckResult]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    token_manager = JstTokenManager(session_factory=session_factory, settings=settings)
    client = JushuitanClient(settings=settings, token_manager=token_manager)
    gateway = JushuitanGateway(client=client)
    verifier = LiveVerifier(gateway=gateway, settings=settings)
    try:
        return await verifier.run_all(
            days=days,
            test_o_id=test_o_id,
            allow_write=allow_write,
            webhook_url=webhook_url,
        )
    finally:
        await client.aclose()
        await token_manager.aclose()
        engine.dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    verifier: LiveVerifier | None = None,
) -> int:
    """CLI entrypoint returning exit code 0 (pass), 1 (check failed), or 2 (missing creds)."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    active_settings = settings or Settings()
    missing = missing_live_credentials(active_settings)
    if missing:
        message = (
            f"缺少必需的聚水潭开放平台凭证环境变量: {', '.join(missing)}。"
            "请通过环境变量或 Secrets 注入后再运行（严禁写入代码仓库）。"
        )
        if args.output_json:
            payload = {
                "ok": False,
                "error": "missing_credentials",
                "missing_credentials": missing,
                "message": message,
                "results": [],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(message, file=sys.stderr)
        return 2

    if verifier is not None:
        results = asyncio.run(
            verifier.run_all(
                days=args.days,
                test_o_id=args.test_o_id,
                allow_write=args.allow_write,
                webhook_url=args.webhook_url,
            )
        )
    else:
        results = asyncio.run(
            _run_with_default_verifier(
                active_settings,
                days=args.days,
                test_o_id=args.test_o_id,
                allow_write=args.allow_write,
                webhook_url=args.webhook_url,
            )
        )

    if args.output_json:
        print(format_json_report(results, active_settings))
    else:
        print(format_text_report(results, active_settings))

    has_failure = any(result.status == "failed" for result in results)
    return 1 if has_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
