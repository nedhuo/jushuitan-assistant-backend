"""SQLAlchemy 2.0 ORM models matching docs/ARCHITECTURE.md §4."""

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def utc_now() -> datetime:
    """Return current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """DateTime(timezone=True) wrapper ensuring UTC-aware datetimes on SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class JstTokenState(Base):
    """Singleton row (id=1) storing Jushuitan OAuth access/refresh tokens."""

    __tablename__ = "jst_token_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class SkuCache(Base):
    """Local mirror of Jushuitan SKU master records."""

    __tablename__ = "sku_cache"

    sku_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    i_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    properties_value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    barcode: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    pic_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    jst_modified: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class InventoryCache(Base):
    """Local mirror of aggregated Jushuitan inventory (available = qty - order_lock)."""

    __tablename__ = "inventory_cache"

    sku_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    order_lock: Mapped[int] = mapped_column(Integer, nullable=False)
    available: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    jst_modified: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class OrderCache(Base):
    """Local mirror of Jushuitan orders for review, release, and overdue tracking."""

    __tablename__ = "order_cache"

    o_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    so_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    shop_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    shop_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    order_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    order_from: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    pay_date: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    labels_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="[]",
        server_default="[]",
    )
    buyer_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    wms_co_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    lc_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    logistics_company: Mapped[str | None] = mapped_column(String(128), nullable=True)
    l_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    items_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="[]",
        server_default="[]",
    )
    jst_modified: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class BaseArchiveCache(Base):
    """Cached base archive JSON blobs (shops / warehouses / logistics / suppliers)."""

    __tablename__ = "base_archive_cache"

    archive_type: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class User(Base):
    """Internal team member account for App JWT + RBAC authentication."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class AuditLog(Base):
    """Immutable audit trail for all order write actions and admin operations."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    request_payload: Mapped[str] = mapped_column(Text, nullable=False)
    result_status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        index=True,
        default=utc_now,
    )


class SystemSetting(Base):
    """Key-value store for dynamic business parameters and sync cursors."""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
