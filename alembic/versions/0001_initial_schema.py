"""Initial schema with all 8 core tables.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-26 00:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "jst_token_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("access_token", sa.Text(), nullable=False),
        sa.Column("refresh_token", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "sku_cache",
        sa.Column("sku_id", sa.String(length=64), nullable=False),
        sa.Column("i_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("properties_value", sa.String(length=255), nullable=True),
        sa.Column("barcode", sa.String(length=64), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("pic_url", sa.Text(), nullable=True),
        sa.Column("jst_modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("sku_id"),
    )
    op.create_index("ix_sku_cache_i_id", "sku_cache", ["i_id"], unique=False)
    op.create_index("ix_sku_cache_name", "sku_cache", ["name"], unique=False)
    op.create_index("ix_sku_cache_barcode", "sku_cache", ["barcode"], unique=False)
    op.create_index("ix_sku_cache_jst_modified", "sku_cache", ["jst_modified"], unique=False)

    op.create_table(
        "inventory_cache",
        sa.Column("sku_id", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("order_lock", sa.Integer(), nullable=False),
        sa.Column("available", sa.Integer(), nullable=False),
        sa.Column("jst_modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("sku_id"),
    )
    op.create_index("ix_inventory_cache_available", "inventory_cache", ["available"], unique=False)
    op.create_index(
        "ix_inventory_cache_jst_modified",
        "inventory_cache",
        ["jst_modified"],
        unique=False,
    )

    op.create_table(
        "order_cache",
        sa.Column("o_id", sa.BigInteger(), nullable=False),
        sa.Column("so_id", sa.String(length=64), nullable=True),
        sa.Column("shop_id", sa.BigInteger(), nullable=True),
        sa.Column("shop_name", sa.String(length=128), nullable=True),
        sa.Column("order_type", sa.String(length=64), nullable=True),
        sa.Column("order_from", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=True),
        sa.Column("pay_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("labels_json", sa.Text(), server_default="[]", nullable=False),
        sa.Column("buyer_message", sa.Text(), nullable=True),
        sa.Column("remark", sa.Text(), nullable=True),
        sa.Column("wms_co_id", sa.BigInteger(), nullable=True),
        sa.Column("lc_id", sa.String(length=64), nullable=True),
        sa.Column("logistics_company", sa.String(length=128), nullable=True),
        sa.Column("l_id", sa.String(length=64), nullable=True),
        sa.Column("items_json", sa.Text(), server_default="[]", nullable=False),
        sa.Column("jst_modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("o_id"),
    )
    op.create_index("ix_order_cache_so_id", "order_cache", ["so_id"], unique=False)
    op.create_index("ix_order_cache_shop_id", "order_cache", ["shop_id"], unique=False)
    op.create_index("ix_order_cache_status", "order_cache", ["status"], unique=False)
    op.create_index("ix_order_cache_pay_date", "order_cache", ["pay_date"], unique=False)
    op.create_index("ix_order_cache_jst_modified", "order_cache", ["jst_modified"], unique=False)

    op.create_table(
        "base_archive_cache",
        sa.Column("archive_type", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("archive_type"),
    )

    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("username"),
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_id", sa.String(length=64), nullable=True),
        sa.Column("request_payload", sa.Text(), nullable=False),
        sa.Column("result_status", sa.String(length=16), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_logs_user_id", "audit_logs", ["user_id"], unique=False)
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"], unique=False)
    op.create_index("ix_audit_logs_target_id", "audit_logs", ["target_id"], unique=False)
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"], unique=False)

    op.create_table(
        "system_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def downgrade() -> None:
    op.drop_table("system_settings")

    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_target_id", table_name="audit_logs")
    op.drop_index("ix_audit_logs_action", table_name="audit_logs")
    op.drop_index("ix_audit_logs_user_id", table_name="audit_logs")
    op.drop_table("audit_logs")

    op.drop_table("users")
    op.drop_table("base_archive_cache")

    op.drop_index("ix_order_cache_jst_modified", table_name="order_cache")
    op.drop_index("ix_order_cache_pay_date", table_name="order_cache")
    op.drop_index("ix_order_cache_status", table_name="order_cache")
    op.drop_index("ix_order_cache_shop_id", table_name="order_cache")
    op.drop_index("ix_order_cache_so_id", table_name="order_cache")
    op.drop_table("order_cache")

    op.drop_index("ix_inventory_cache_jst_modified", table_name="inventory_cache")
    op.drop_index("ix_inventory_cache_available", table_name="inventory_cache")
    op.drop_table("inventory_cache")

    op.drop_index("ix_sku_cache_jst_modified", table_name="sku_cache")
    op.drop_index("ix_sku_cache_barcode", table_name="sku_cache")
    op.drop_index("ix_sku_cache_name", table_name="sku_cache")
    op.drop_index("ix_sku_cache_i_id", table_name="sku_cache")
    op.drop_table("sku_cache")

    op.drop_table("jst_token_state")
