from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import AwareDatetime, OptionalAwareDatetime

StockStatusFilter = Literal["all", "in_stock", "low_stock", "out_of_stock"]


class SupplySkuItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sku_id: str
    i_id: str | None = None
    name: str
    properties_value: str | None = None
    barcode: str | None = None
    enabled: bool = True
    pic_url: str | None = None
    qty: int | None = None
    order_lock: int | None = None
    available: int | None = None
    in_stock: bool | None = None
    low_stock: bool | None = None
    synced_at: OptionalAwareDatetime = None


class RelatedOrderBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    o_id: int
    so_id: str
    status: str
    qty: int
    pay_date: OptionalAwareDatetime = None


class SupplySkuDetail(SupplySkuItem):
    related_orders: list[RelatedOrderBrief] = Field(default_factory=list)


class CheckSupplyResponse(BaseModel):
    items: list[SupplySkuItem]
    checked_at: AwareDatetime


class OutOfStockListResponse(BaseModel):
    mode: Literal["out_of_stock", "low_stock"]
    total: int
    items: list[SupplySkuItem]
