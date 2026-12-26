from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar, overload
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

T = TypeVar("T")


@overload
def ensure_tz(dt: None) -> None: ...


@overload
def ensure_tz(dt: datetime) -> datetime: ...


def ensure_tz(dt: datetime | None) -> datetime | None:
    """Attach or convert a datetime to Asia/Shanghai (+08:00) for ISO 8601 output."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(SHANGHAI_TZ)


def _require_tz(dt: datetime) -> datetime:
    return ensure_tz(dt)


AwareDatetime = Annotated[datetime, AfterValidator(_require_tz)]
OptionalAwareDatetime = Annotated[datetime | None, AfterValidator(ensure_tz)]


class ErrorResponse(BaseModel):
    code: str
    message: str
    detail: Any = None


class PaginatedResponse(BaseModel, Generic[T]):
    items: list[T]
    page: int
    page_size: int
    total: int
    has_more: bool


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    database: Literal["ok", "error"]
    app_env: str
    timestamp: AwareDatetime
