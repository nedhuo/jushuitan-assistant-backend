from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import OptionalAwareDatetime

OrderStatusLiteral = Literal["WaitConfirm", "Question", "WaitOuterSent", "Sent"]


class OrderItemWithSupply(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sku_id: str
    name: str
    properties_value: str | None = None
    qty: int
    inventory_qty: int | None = None
    inventory_order_lock: int | None = None
    available: int | None = None
    in_stock: bool | None = None
    low_stock: bool | None = None


class OrderSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    o_id: int
    so_id: str
    shop_id: int | None = None
    shop_name: str | None = None
    order_type: str | None = None
    order_from: str | None = None
    status: str
    pay_date: OptionalAwareDatetime = None
    waiting_hours: float | None = None
    is_overdue: bool = False
    labels: list[str] = Field(default_factory=list)
    is_released: bool = False
    has_out_of_stock: bool = False
    buyer_message: str | None = None
    remark: str | None = None
    wms_co_id: int | None = None
    lc_id: str | None = None
    logistics_company: str | None = None
    l_id: str | None = None
    items: list[OrderItemWithSupply] = Field(default_factory=list)
    synced_at: OptionalAwareDatetime = None


class OrderDetail(OrderSummary):
    pass


class ReleaseOrderRequest(BaseModel):
    remark: str | None = Field(default=None, max_length=1000)
    confirm_shortage: bool = False


class ExceptionOrderRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


class RemarkOrderRequest(BaseModel):
    remark: str = Field(..., max_length=1000)


class WarehouseOrderRequest(BaseModel):
    wms_co_id: int


class LogisticsOrderRequest(BaseModel):
    lc_id: str = Field(..., min_length=1, max_length=64)


class CancelOrderRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)
