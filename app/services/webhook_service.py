"""Jushuitan inventory webhook verification, payload parsing, and atomic cache upsert service."""

from __future__ import annotations

import hmac
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl

from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import InventoryCache, utc_now
from app.jushuitan.signer import verify_signature
from app.schemas.common import SHANGHAI_TZ
from app.services.supply_service import evaluate_supply

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WebhookProcessResult:
    """Normalized outcome of handling an incoming Jushuitan webhook request."""

    http_status: int
    code: str
    msg: str

    def to_response_body(self) -> dict[str, str]:
        """Return the Jushuitan webhook response payload dict."""
        return {"code": self.code, "msg": self.msg}


WEBHOOK_SUCCESS_RESULT = WebhookProcessResult(http_status=200, code="0", msg="执行成功")


class _WebhookParseError(ValueError):
    """Raised when an incoming webhook payload cannot be parsed or validated."""


@dataclass(frozen=True, slots=True)
class _ParsedPayload:
    """Normalized outer request payload together with optional signing metadata."""

    data: Any
    sign_params: Mapping[str, Any] | None
    has_sign: bool
    sign_value: Any


@dataclass(frozen=True, slots=True)
class _InventoryRecord:
    """Validated inventory record extracted from a Jushuitan webhook push."""

    sku_id: str
    qty: int
    order_lock: int
    jst_modified: datetime | None


def _error_result(http_status: int, msg: str) -> WebhookProcessResult:
    return WebhookProcessResult(http_status=http_status, code="1", msg=msg)


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _collect_secrets(settings: Settings) -> tuple[str, ...]:
    return tuple(
        secret
        for secret in (
            settings.jst_app_secret,
            settings.jst_access_token,
            settings.jst_refresh_token,
            settings.jst_webhook_token,
            settings.mcp_api_key,
            settings.jwt_secret_key,
        )
        if secret
    )


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _verify_webhook_token(
    *,
    query_token: str | None,
    header_token: str | None,
    expected: str,
) -> WebhookProcessResult | None:
    if not expected:
        return None

    provided = query_token or header_token
    if not provided or not hmac.compare_digest(provided, expected):
        return _error_result(401, "Webhook token 无效")
    return None


def _parse_form_body(body_text: str) -> _ParsedPayload:
    try:
        pairs = parse_qsl(body_text, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise _WebhookParseError("表单载荷格式无效") from exc

    form_params = dict(pairs)
    if not form_params:
        raise _WebhookParseError("表单载荷不能为空")

    return _ParsedPayload(
        data=form_params,
        sign_params=form_params,
        has_sign="sign" in form_params,
        sign_value=form_params.get("sign"),
    )


def _parse_json_body(body_text: str) -> _ParsedPayload:
    try:
        parsed = json.loads(body_text)
    except json.JSONDecodeError as exc:
        raise _WebhookParseError("JSON 载荷格式无效") from exc

    if isinstance(parsed, dict):
        return _ParsedPayload(
            data=parsed,
            sign_params=parsed,
            has_sign="sign" in parsed,
            sign_value=parsed.get("sign"),
        )
    return _ParsedPayload(data=parsed, sign_params=None, has_sign=False, sign_value=None)


def _parse_request_body(media_type: str, raw_body: bytes) -> _ParsedPayload:
    if not raw_body or not raw_body.strip():
        raise _WebhookParseError("请求体不能为空")

    try:
        body_text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _WebhookParseError("请求体编码不是有效的 UTF-8") from exc

    if media_type == "application/x-www-form-urlencoded":
        return _parse_form_body(body_text)
    if media_type == "application/json" or media_type.endswith("+json"):
        return _parse_json_body(body_text)

    stripped = body_text.lstrip()
    if stripped.startswith(("{", "[")):
        return _parse_json_body(body_text)
    if "=" in body_text:
        return _parse_form_body(body_text)
    raise _WebhookParseError("不支持的载荷格式")


def _verify_payload_signature(
    parsed: _ParsedPayload,
    settings: Settings,
) -> WebhookProcessResult | None:
    if not parsed.has_sign:
        return None

    if not settings.jst_app_secret:
        return _error_result(401, "服务端未配置签名密钥")

    if (
        not isinstance(parsed.sign_value, str)
        or not parsed.sign_value
        or parsed.sign_params is None
    ):
        return _error_result(401, "签名校验失败")

    signable_params = {k: v for k, v in parsed.sign_params.items() if k != "sign"}
    if not verify_signature(signable_params, settings.jst_app_secret, parsed.sign_value):
        return _error_result(401, "签名校验失败")
    return None


def _parse_int(
    value: Any,
    *,
    field: str,
    required: bool,
    default: int = 0,
) -> int:
    if value is None or value == "":
        if required:
            raise _WebhookParseError(f"库存明细缺少必填字段 {field}")
        return default
    if isinstance(value, bool):
        raise _WebhookParseError(f"库存明细字段 {field} 不是合法整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError as exc:
            raise _WebhookParseError(f"库存明细字段 {field} 不是合法整数") from exc
    raise _WebhookParseError(f"库存明细字段 {field} 不是合法整数")


def _parse_jst_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=SHANGHAI_TZ)
        return dt.astimezone(UTC)
    if not isinstance(raw, str):
        logger.warning("Ignoring non-string webhook modified timestamp")
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        logger.warning("Ignoring unparseable webhook modified timestamp: %r", text)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(UTC)


def _unwrap_inventory_rows(payload: Any) -> list[Any]:
    node = payload
    if isinstance(node, dict) and "biz" in node:
        raw_biz = node["biz"]
        if isinstance(raw_biz, str):
            try:
                node = json.loads(raw_biz)
            except json.JSONDecodeError as exc:
                raise _WebhookParseError("biz 字段不是合法的 JSON") from exc
        else:
            node = raw_biz

    if (
        isinstance(node, dict)
        and "data" in node
        and not any(key in node for key in ("sku_id", "inventorys", "datas"))
    ):
        node = node["data"]

    if isinstance(node, list):
        return node
    if not isinstance(node, dict):
        raise _WebhookParseError("库存载荷格式无效")

    for list_key in ("inventorys", "datas"):
        if list_key in node:
            rows = node[list_key]
            if not isinstance(rows, list):
                raise _WebhookParseError(f"{list_key} 字段必须是数组")
            return rows

    if "sku_id" in node:
        return [node]

    raise _WebhookParseError("缺少有效的库存数据字段")


def _extract_inventory_records(payload: Any) -> list[_InventoryRecord]:
    rows = _unwrap_inventory_rows(payload)
    if not rows:
        raise _WebhookParseError("库存数据不能为空")

    records: list[_InventoryRecord] = []
    for item in rows:
        if not isinstance(item, dict):
            raise _WebhookParseError("库存明细项必须为对象")

        raw_sku_id = item.get("sku_id")
        if raw_sku_id is None or isinstance(raw_sku_id, bool) or not str(raw_sku_id).strip():
            raise _WebhookParseError("库存明细缺少有效的 sku_id")

        sku_id = str(raw_sku_id).strip()
        qty = _parse_int(item.get("qty"), field="qty", required=True)
        order_lock = _parse_int(item.get("order_lock"), field="order_lock", required=False)
        jst_modified = _parse_jst_datetime(item.get("modified") or item.get("jst_modified"))
        records.append(
            _InventoryRecord(
                sku_id=sku_id,
                qty=qty,
                order_lock=order_lock,
                jst_modified=jst_modified,
            )
        )

    return records


def _upsert_inventory_records(
    db: Session,
    records: list[_InventoryRecord],
    now: datetime,
) -> None:
    staged: dict[str, InventoryCache] = {}
    for record in records:
        evaluation = evaluate_supply(record.qty, record.order_lock, low_stock_threshold=0)
        existing = staged.get(record.sku_id) or db.get(InventoryCache, record.sku_id)
        if existing is None:
            existing = InventoryCache(
                sku_id=record.sku_id,
                qty=evaluation.qty,
                order_lock=evaluation.order_lock,
                available=evaluation.available,
                jst_modified=record.jst_modified,
                synced_at=now,
            )
            db.add(existing)
        else:
            existing.qty = evaluation.qty
            existing.order_lock = evaluation.order_lock
            existing.available = evaluation.available
            if record.jst_modified is not None:
                existing.jst_modified = record.jst_modified
            existing.synced_at = now
        staged[record.sku_id] = existing

    db.commit()


class WebhookService:
    """Domain service handling Jushuitan inventory push verification and cache persistence."""

    @staticmethod
    def process_inventory_webhook(
        db: Session,
        settings: Settings,
        *,
        raw_body: bytes,
        content_type: str = "",
        query_token: str | None = None,
        header_token: str | None = None,
        now: datetime | None = None,
    ) -> WebhookProcessResult:
        """Verify token/signature, parse inventory push payload, and atomically upsert cache."""
        secrets = _collect_secrets(settings)

        token_error = _verify_webhook_token(
            query_token=query_token,
            header_token=header_token,
            expected=settings.jst_webhook_token,
        )
        if token_error is not None:
            return token_error

        media_type = content_type.split(";", 1)[0].strip().lower()

        try:
            parsed = _parse_request_body(media_type, raw_body)
        except _WebhookParseError as exc:
            db.rollback()
            logger.warning(
                "Inventory webhook body parse failed: %s",
                _redact_text(str(exc), secrets),
            )
            return _error_result(400, str(exc))

        sign_error = _verify_payload_signature(parsed, settings)
        if sign_error is not None:
            return sign_error

        try:
            records = _extract_inventory_records(parsed.data)
        except _WebhookParseError as exc:
            db.rollback()
            logger.warning(
                "Inventory webhook payload validation failed: %s",
                _redact_text(str(exc), secrets),
            )
            return _error_result(400, str(exc))

        effective_now = _normalize_utc(now) if now is not None else utc_now()
        try:
            _upsert_inventory_records(db, records, effective_now)
        except Exception as exc:
            db.rollback()
            logger.error(
                "Inventory webhook DB upsert failed (%s): %s",
                type(exc).__name__,
                _redact_text(str(exc), secrets),
            )
            return _error_result(500, "库存写入失败，请重试")

        return WEBHOOK_SUCCESS_RESULT
