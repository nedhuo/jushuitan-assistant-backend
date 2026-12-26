"""Unified domain exceptions and FastAPI error response handlers."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

_HTTP_STATUS_CODE_MAP: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
    429: "JST_RATE_LIMITED",
    502: "JST_API_ERROR",
}


class AppError(Exception):
    """Base domain exception mapped to API_CONTRACT unified error JSON."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = detail

    def to_payload(self) -> dict[str, Any]:
        """Serialize exception into the contract error envelope."""
        return {
            "code": self.code,
            "message": self.message,
            "detail": jsonable_encoder(self.detail),
        }


class UnauthorizedError(AppError):
    """401 UNAUTHORIZED — missing or invalid credentials/token."""

    def __init__(self, message: str = "未登录或凭证已失效", detail: Any = None) -> None:
        super().__init__(code="UNAUTHORIZED", message=message, status_code=401, detail=detail)


class ForbiddenError(AppError):
    """403 FORBIDDEN — authenticated user lacks permission."""

    def __init__(self, message: str = "当前角色无操作权限", detail: Any = None) -> None:
        super().__init__(code="FORBIDDEN", message=message, status_code=403, detail=detail)


class NotFoundError(AppError):
    """404 NOT_FOUND — requested order, SKU, or resource does not exist."""

    def __init__(self, message: str = "请求的资源不存在", detail: Any = None) -> None:
        super().__init__(code="NOT_FOUND", message=message, status_code=404, detail=detail)


class BadRequestError(AppError):
    """400 BAD_REQUEST — malformed or invalid business request parameters."""

    def __init__(self, message: str = "请求参数不合法", detail: Any = None) -> None:
        super().__init__(code="BAD_REQUEST", message=message, status_code=400, detail=detail)


class InvalidStateError(AppError):
    """409 INVALID_STATE — current entity state disallows the requested action."""

    def __init__(self, message: str = "当前状态不允许执行该操作", detail: Any = None) -> None:
        super().__init__(code="INVALID_STATE", message=message, status_code=409, detail=detail)


class OrderAlreadyReleasedError(AppError):
    """409 ORDER_ALREADY_RELEASED — idempotent guard for already released orders."""

    def __init__(
        self,
        message: str = "该订单已打上放行标签，无需重复操作",
        detail: Any = None,
    ) -> None:
        super().__init__(
            code="ORDER_ALREADY_RELEASED",
            message=message,
            status_code=409,
            detail=detail,
        )


class ShortageConfirmRequiredError(AppError):
    """409 SHORTAGE_CONFIRM_REQUIRED — releasing an order with shortage requires confirmation."""

    def __init__(
        self,
        message: str = "订单包含缺货 SKU，放行推单需显式确认 confirm_shortage=true",
        detail: Any = None,
    ) -> None:
        super().__init__(
            code="SHORTAGE_CONFIRM_REQUIRED",
            message=message,
            status_code=409,
            detail=detail,
        )


class JstApiError(AppError):
    """502 JST_API_ERROR — Jushuitan Open Platform returned an upstream business/system error."""

    def __init__(self, message: str = "聚水潭开放平台接口调用失败", detail: Any = None) -> None:
        super().__init__(code="JST_API_ERROR", message=message, status_code=502, detail=detail)


class JstRateLimitedError(AppError):
    """429 JST_RATE_LIMITED — Jushuitan rate limit protection triggered."""

    def __init__(self, message: str = "触发聚水潭限流保护，请稍后重试", detail: Any = None) -> None:
        super().__init__(
            code="JST_RATE_LIMITED",
            message=message,
            status_code=429,
            detail=detail,
        )


def register_exception_handlers(app: FastAPI) -> None:
    """Register FastAPI exception handlers conforming to API_CONTRACT error schema."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "code": "VALIDATION_ERROR",
                "message": "请求参数校验失败",
                "detail": jsonable_encoder(exc.errors()),
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        code = _HTTP_STATUS_CODE_MAP.get(exc.status_code, "HTTP_ERROR")
        if isinstance(exc.detail, str):
            message = exc.detail
            detail: Any = None
        else:
            message = f"HTTP {exc.status_code}"
            detail = jsonable_encoder(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": code, "message": message, "detail": detail},
            headers=exc.headers,
        )
