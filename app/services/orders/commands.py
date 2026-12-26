"""Write-side CQRS order command service with state guards, audit logging, and cache refresh."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NoReturn

from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import User
from app.errors import (
    BadRequestError,
    InvalidStateError,
    OrderAlreadyReleasedError,
    ShortageConfirmRequiredError,
)
from app.schemas.order import OrderDetail
from app.services.audit_service import AuditResultStatus, AuditService
from app.services.orders.query import OrderQueryService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

_EXCEPTION_ALLOWED_STATUSES: frozenset[str] = frozenset(
    {"WaitConfirm", "WaitOuterSent", "Delivering"}
)
_WAREHOUSE_ALLOWED_STATUSES: frozenset[str] = frozenset({"WaitConfirm", "Question"})
_LOGISTICS_ALLOWED_STATUSES: frozenset[str] = frozenset({"WaitConfirm", "Question"})
_CANCEL_ALLOWED_STATUSES: frozenset[str] = frozenset({"WaitPay", "WaitConfirm", "Question"})
_REMARK_DISALLOWED_STATUSES: frozenset[str] = frozenset({"Cancelled"})


class OrderCommandService:
    """Write-side service executing audited Jushuitan order mutations with strict guards."""

    def __init__(
        self,
        query_service: OrderQueryService | None = None,
        settings_service: SettingsService | None = None,
        audit_service: AuditService | None = None,
    ) -> None:
        self._query = query_service or OrderQueryService()
        self._settings = settings_service or SettingsService()
        self._audit = audit_service or AuditService()

    def _record_audit(
        self,
        db: Session,
        *,
        user: User,
        action: str,
        o_id: int,
        request_payload: Mapping[str, Any],
        result_status: AuditResultStatus,
        error_message: str | None = None,
    ) -> None:
        self._audit.record(
            db,
            user=user,
            action=action,
            target_id=str(o_id),
            request_payload=request_payload,
            result_status=result_status,
            error_message=error_message,
        )

    def _fail_audited(
        self,
        db: Session,
        *,
        user: User,
        action: str,
        o_id: int,
        request_payload: Mapping[str, Any],
        exc: Exception,
        result_status: AuditResultStatus = "failed",
    ) -> NoReturn:
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status=result_status,
            error_message=str(exc),
        )
        raise exc

    def _load_order_for_write(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        action: str,
        request_payload: Mapping[str, Any],
    ) -> OrderDetail:
        try:
            return self._query.get_order_detail(db, app_settings, o_id=o_id)
        except Exception as exc:
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=str(exc),
            )
            raise

    async def _call_gateway_audited(
        self,
        db: Session,
        *,
        user: User,
        action: str,
        o_id: int,
        request_payload: Mapping[str, Any],
        gateway: Any,
        operation: Callable[[], Awaitable[Any]],
    ) -> None:
        if gateway is None:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=BadRequestError("订单写操作需要聚水潭网关客户端"),
            )
        try:
            await operation()
        except Exception as exc:
            self._record_audit(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                result_status="failed",
                error_message=str(exc),
            )
            raise

    async def _refresh_after_write(
        self,
        db: Session,
        app_settings: Settings,
        o_id: int,
        gateway: Any,
    ) -> OrderDetail:
        try:
            return await self._query.refresh_order(db, app_settings, o_id, gateway)
        except Exception as exc:
            logger.warning(
                "Post-write refresh failed for o_id=%s after upstream write succeeded: %s",
                o_id,
                exc,
            )
            db.rollback()
            return self._query.get_order_detail(db, app_settings, o_id=o_id)

    async def _execute_guarded_write(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        action: str,
        request_payload: Mapping[str, Any],
        gateway: Any,
        operation: Callable[[], Awaitable[Any]],
        allowed_statuses: frozenset[str] | None = None,
        disallowed_statuses: frozenset[str] | None = None,
        invalid_state_verb: str,
    ) -> OrderDetail:
        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        status_ok = (allowed_statuses is None or detail.status in allowed_statuses) and (
            disallowed_statuses is None or detail.status not in disallowed_statuses
        )
        if not status_ok:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=InvalidStateError(f"当前订单状态 {detail.status} 不允许{invalid_state_verb}"),
            )

        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=operation,
        )
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def release_order(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        remark: str | None = None,
        confirm_shortage: bool = False,
    ) -> OrderDetail:
        """Release a WaitConfirm order by tagging release_label (writing remark first if given)."""
        action = "order.release"
        cleaned_remark = remark.strip() if remark is not None else ""
        request_payload: dict[str, Any] = {
            "remark": cleaned_remark or None,
            "confirm_shortage": confirm_shortage,
        }

        detail = self._load_order_for_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
        )
        runtime = self._settings.get_runtime_settings(db, app_settings)
        request_payload["release_label"] = runtime.release_label

        # Guard 1: Idempotency — already tagged orders return 409 noop without calling Jushuitan.
        if detail.is_released:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=OrderAlreadyReleasedError("该订单已打上放行标签，无需重复操作"),
                result_status="noop",
            )

        # Guard 2: Only WaitConfirm orders may be released.
        if detail.status != "WaitConfirm":
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=InvalidStateError(f"当前订单状态 {detail.status} 不允许放行推单"),
            )

        # Guard 3: Hard shortage check based on supply_service single source of truth.
        if detail.has_out_of_stock and not confirm_shortage:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=ShortageConfirmRequiredError(
                    "订单含缺货 SKU，放行推单需显式传 confirm_shortage=true"
                ),
            )

        # Step 1: Write remark FIRST when provided; abort release immediately if remark fails.
        if cleaned_remark:
            await self._call_gateway_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                gateway=gateway,
                operation=lambda: gateway.update_order_remark(o_id=o_id, remark=cleaned_remark),
            )

        # Step 2: Upload release label to trigger ERP auto-approval.
        await self._call_gateway_audited(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.upload_order_label(
                o_id=o_id, labels=[runtime.release_label]
            ),
        )

        # Step 3: Commit success audit BEFORE post-write refresh.
        self._record_audit(
            db,
            user=user,
            action=action,
            o_id=o_id,
            request_payload=request_payload,
            result_status="success",
        )

        # Step 4: Refresh single order cache and return latest detail.
        return await self._refresh_after_write(db, app_settings, o_id, gateway)

    async def mark_exception(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        reason: str,
    ) -> OrderDetail:
        """Mark an order as exception in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.exception"
        cleaned_reason = reason.strip()
        request_payload = {"reason": cleaned_reason}
        if not cleaned_reason:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=BadRequestError("转异常原因不能为空"),
            )

        return await self._execute_guarded_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.mark_order_exception(
                o_id=o_id, question_desc=cleaned_reason
            ),
            allowed_statuses=_EXCEPTION_ALLOWED_STATUSES,
            invalid_state_verb="转异常",
        )

    async def update_remark(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        remark: str,
    ) -> OrderDetail:
        """Update seller remark on an order, audit the attempt, and refresh cache."""
        return await self._execute_guarded_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action="order.remark",
            request_payload={"remark": remark},
            gateway=gateway,
            operation=lambda: gateway.update_order_remark(o_id=o_id, remark=remark),
            disallowed_statuses=_REMARK_DISALLOWED_STATUSES,
            invalid_state_verb="修改备注",
        )

    async def modify_warehouse(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        wms_co_id: int,
    ) -> OrderDetail:
        """Change order shipping warehouse in Jushuitan, audit the attempt, and refresh cache."""
        return await self._execute_guarded_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action="order.warehouse",
            request_payload={"wms_co_id": wms_co_id},
            gateway=gateway,
            operation=lambda: gateway.modify_order_warehouse(o_id=o_id, wms_co_id=wms_co_id),
            allowed_statuses=_WAREHOUSE_ALLOWED_STATUSES,
            invalid_state_verb="切换发货仓",
        )

    async def modify_logistics(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        lc_id: str,
    ) -> OrderDetail:
        """Change order logistics company in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.logistics"
        cleaned_lc_id = lc_id.strip()
        request_payload = {"lc_id": cleaned_lc_id}
        if not cleaned_lc_id:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=BadRequestError("物流公司编码 lc_id 不能为空"),
            )

        return await self._execute_guarded_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.modify_order_logistics(o_id=o_id, lc_id=cleaned_lc_id),
            allowed_statuses=_LOGISTICS_ALLOWED_STATUSES,
            invalid_state_verb="修改快递公司",
        )

    async def cancel_order(
        self,
        db: Session,
        app_settings: Settings,
        *,
        o_id: int,
        user: User,
        gateway: Any,
        reason: str,
    ) -> OrderDetail:
        """Cancel an eligible unshipped order in Jushuitan, audit the attempt, and refresh cache."""
        action = "order.cancel"
        cleaned_reason = reason.strip()
        request_payload = {"reason": cleaned_reason}
        if not cleaned_reason:
            self._fail_audited(
                db,
                user=user,
                action=action,
                o_id=o_id,
                request_payload=request_payload,
                exc=BadRequestError("取消原因不能为空"),
            )

        return await self._execute_guarded_write(
            db,
            app_settings,
            o_id=o_id,
            user=user,
            action=action,
            request_payload=request_payload,
            gateway=gateway,
            operation=lambda: gateway.cancel_order(o_id=o_id, remark=cleaned_reason),
            allowed_statuses=_CANCEL_ALLOWED_STATUSES,
            invalid_state_verb="取消订单",
        )
