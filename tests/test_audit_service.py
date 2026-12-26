"""Tests for S3-T2 AuditService: persistence, payload redaction, RBAC isolation, and pagination."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import Base, create_db_engine
from app.db.models import AuditLog, User, utc_now
from app.db.session import create_session_factory
from app.errors import BadRequestError, ForbiddenError
from app.services.audit_service import (
    REDACTED_VALUE,
    SENSITIVE_KEYS,
    AuditService,
    parse_payload,
    sanitize_payload,
)


def _create_db_and_users() -> tuple[sessionmaker[Session], dict[str, User]]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = create_session_factory(engine)

    with session_factory() as db:
        admin = User(
            username="admin_user",
            password_hash="hashed-admin",
            role="admin",
            is_active=True,
            created_at=utc_now(),
        )
        op1 = User(
            username="operator_a",
            password_hash="hashed-op1",
            role="operator",
            is_active=True,
            created_at=utc_now(),
        )
        op2 = User(
            username="operator_b",
            password_hash="hashed-op2",
            role="operator",
            is_active=True,
            created_at=utc_now(),
        )
        viewer = User(
            username="viewer_user",
            password_hash="hashed-viewer",
            role="viewer",
            is_active=True,
            created_at=utc_now(),
        )
        db.add_all([admin, op1, op2, viewer])
        db.commit()
        for user in (admin, op1, op2, viewer):
            db.refresh(user)
            db.expunge(user)

    return session_factory, {
        "admin": admin,
        "op1": op1,
        "op2": op2,
        "viewer": viewer,
    }


def test_record_persists_success_failed_noop_and_redacts_nested_secrets() -> None:
    session_factory, users = _create_db_and_users()
    service = AuditService()

    original_payload = {
        "o_id": 987654321,
        "remark": "加急发货",
        "password": "plain-password",
        "old_password": "old-secret",
        "new_password": "new-secret",
        "password_hash": "$argon2id$hash",
        "credentials": {
            "access_token": "tok-access-123",
            "refresh_token": "tok-refresh-456",
            "app_secret": "jst-app-secret",
            "MCP_API_KEY": "mcp-key-789",
        },
        "steps": [
            {"name": "auth", "jwt_secret_key": "jwt-super-secret", "ok": True},
            ("nested", {"password": "tuple-secret"}),
        ],
    }

    with session_factory() as db:
        success_log = service.record(
            db,
            user=users["op1"],
            action="order.release",
            target_id="987654321",
            request_payload=original_payload,
            result_status="success",
        )
        failed_log = service.record(
            db,
            user=users["op1"],
            action="order.cancel",
            target_id="987654322",
            request_payload={"reason": "客户申请取消", "access_token": "secret-tok"},
            result_status="failed",
            error_message="聚水潭返回: 订单已发货无法取消",
        )
        noop_log = service.record(
            db,
            user=users["admin"],
            action="admin.sync",
            target_id=None,
            request_payload={"scope": "inventory"},
            result_status="noop",
            error_message="已有相同同步任务执行中",
        )

    # Caller payload must not be mutated in place
    assert original_payload["password"] == "plain-password"
    assert original_payload["credentials"]["access_token"] == "tok-access-123"

    # Verify records were committed immediately and readable from a new session
    with session_factory() as verify_db:
        stored_success = verify_db.get(AuditLog, success_log.id)
        stored_failed = verify_db.get(AuditLog, failed_log.id)
        stored_noop = verify_db.get(AuditLog, noop_log.id)

        assert stored_success is not None
        assert stored_success.user_id == users["op1"].id
        assert stored_success.username == "operator_a"
        assert stored_success.action == "order.release"
        assert stored_success.target_id == "987654321"
        assert stored_success.result_status == "success"
        assert stored_success.error_message is None
        assert "加急发货" in stored_success.request_payload

        # Ensure zero raw secrets leaked into stored JSON string
        for leaked in (
            "plain-password",
            "old-secret",
            "new-secret",
            "$argon2id$hash",
            "tok-access-123",
            "tok-refresh-456",
            "jst-app-secret",
            "mcp-key-789",
            "jwt-super-secret",
            "tuple-secret",
        ):
            assert leaked not in stored_success.request_payload

        parsed = service.parse_payload(stored_success.request_payload)
        assert parsed["o_id"] == 987654321
        assert parsed["remark"] == "加急发货"
        assert parsed["password"] == REDACTED_VALUE
        assert parsed["old_password"] == REDACTED_VALUE
        assert parsed["new_password"] == REDACTED_VALUE
        assert parsed["password_hash"] == REDACTED_VALUE
        assert parsed["credentials"]["access_token"] == REDACTED_VALUE
        assert parsed["credentials"]["refresh_token"] == REDACTED_VALUE
        assert parsed["credentials"]["app_secret"] == REDACTED_VALUE
        assert parsed["credentials"]["MCP_API_KEY"] == REDACTED_VALUE
        assert parsed["steps"][0]["jwt_secret_key"] == REDACTED_VALUE
        assert parsed["steps"][0]["ok"] is True
        assert parsed["steps"][1][1]["password"] == REDACTED_VALUE

        assert stored_failed is not None
        assert stored_failed.result_status == "failed"
        assert stored_failed.error_message == "聚水潭返回: 订单已发货无法取消"
        assert parse_payload(stored_failed.request_payload) == {
            "reason": "客户申请取消",
            "access_token": REDACTED_VALUE,
        }

        assert stored_noop is not None
        assert stored_noop.result_status == "noop"
        assert stored_noop.target_id is None
        assert stored_noop.error_message == "已有相同同步任务执行中"
        assert parse_payload(stored_noop.request_payload) == {"scope": "inventory"}


def test_sanitize_payload_covers_all_sensitive_keys_and_parse_payload_edge_cases() -> None:
    payload = {key: f"val-{key}" for key in SENSITIVE_KEYS}
    payload["safe"] = "keep-me"
    sanitized = sanitize_payload(payload)
    for key in SENSITIVE_KEYS:
        assert sanitized[key] == REDACTED_VALUE
    assert sanitized["safe"] == "keep-me"

    assert parse_payload("") == {}
    assert parse_payload("not-json") == {}
    assert parse_payload("[1, 2, 3]") == {}
    assert AuditService.parse_payload('{"k": "v"}') == {"k": "v"}


def test_list_logs_rbac_row_level_isolation() -> None:
    session_factory, users = _create_db_and_users()
    service = AuditService()

    with session_factory() as db:
        op1_log = service.record(
            db,
            user=users["op1"],
            action="order.release",
            target_id="1001",
            request_payload={"confirm_shortage": False},
            result_status="success",
        )
        op2_log = service.record(
            db,
            user=users["op2"],
            action="order.release",
            target_id="1002",
            request_payload={"confirm_shortage": True},
            result_status="success",
        )
        admin_log = service.record(
            db,
            user=users["admin"],
            action="admin.settings",
            target_id="release_label",
            request_payload={"release_label": "APP_PASS"},
            result_status="success",
        )

        # operator_a sees ONLY own logs
        op1_rows, op1_total = service.list_logs(db, current_user=users["op1"])
        assert op1_total == 1
        assert [row.id for row in op1_rows] == [op1_log.id]

        # operator_a cannot access operator_b's log even by explicit target_id filter
        cross_rows, cross_total = service.list_logs(
            db,
            current_user=users["op1"],
            target_id="1002",
        )
        assert cross_total == 0
        assert cross_rows == []

        # operator_b sees ONLY own logs
        op2_rows, op2_total = service.list_logs(db, current_user=users["op2"])
        assert op2_total == 1
        assert [row.id for row in op2_rows] == [op2_log.id]

        # admin sees ALL users' logs
        admin_rows, admin_total = service.list_logs(db, current_user=users["admin"])
        assert admin_total == 3
        assert {row.id for row in admin_rows} == {op1_log.id, op2_log.id, admin_log.id}

        # viewer raises ForbiddenError
        with pytest.raises(ForbiddenError, match="当前角色无权查看审计日志"):
            service.list_logs(db, current_user=users["viewer"])


def test_list_logs_filtering_ordering_and_pagination() -> None:
    session_factory, users = _create_db_and_users()
    service = AuditService()
    base_time = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)

    with session_factory() as db:
        # Insert rows with explicit timestamps (including ties to verify id DESC tie-breaker)
        rows_to_insert = [
            AuditLog(
                user_id=users["op1"].id,
                username=users["op1"].username,
                action="order.release",
                target_id="2001",
                request_payload='{"seq": 1}',
                result_status="success",
                created_at=base_time,
            ),
            AuditLog(
                user_id=users["op1"].id,
                username=users["op1"].username,
                action="order.remark",
                target_id="2001",
                request_payload='{"seq": 2}',
                result_status="success",
                created_at=base_time + timedelta(minutes=1),
            ),
            AuditLog(
                user_id=users["op2"].id,
                username=users["op2"].username,
                action="order.release",
                target_id="2002",
                request_payload='{"seq": 3}',
                result_status="failed",
                error_message="boom",
                created_at=base_time + timedelta(minutes=2),
            ),
            AuditLog(
                user_id=users["admin"].id,
                username=users["admin"].username,
                action="order.release",
                target_id="2001",
                request_payload='{"seq": 4}',
                result_status="success",
                created_at=base_time + timedelta(minutes=2),
            ),
            AuditLog(
                user_id=users["admin"].id,
                username=users["admin"].username,
                action="admin.settings",
                target_id="low_stock_threshold",
                request_payload='{"seq": 5}',
                result_status="success",
                created_at=base_time + timedelta(minutes=3),
            ),
        ]
        db.add_all(rows_to_insert)
        db.commit()

        # Verify ordering: created_at DESC, id DESC
        page1, total = service.list_logs(db, current_user=users["admin"], page=1, page_size=2)
        assert total == 5
        assert [parse_payload(r.request_payload)["seq"] for r in page1] == [5, 4]

        page2, total2 = service.list_logs(db, current_user=users["admin"], page=2, page_size=2)
        assert total2 == 5
        assert [parse_payload(r.request_payload)["seq"] for r in page2] == [3, 2]

        page3, total3 = service.list_logs(db, current_user=users["admin"], page=3, page_size=2)
        assert total3 == 5
        assert [parse_payload(r.request_payload)["seq"] for r in page3] == [1]

        # Filter by action
        release_rows, release_total = service.list_logs(
            db,
            current_user=users["admin"],
            action="order.release",
        )
        assert release_total == 3
        assert [parse_payload(r.request_payload)["seq"] for r in release_rows] == [4, 3, 1]

        # Filter by target_id
        target_rows, target_total = service.list_logs(
            db,
            current_user=users["admin"],
            target_id="2001",
        )
        assert target_total == 3
        assert [parse_payload(r.request_payload)["seq"] for r in target_rows] == [4, 2, 1]

        # Combined action + target_id filter
        both_rows, both_total = service.list_logs(
            db,
            current_user=users["admin"],
            action="order.release",
            target_id="2001",
        )
        assert both_total == 2
        assert [parse_payload(r.request_payload)["seq"] for r in both_rows] == [4, 1]

        # Operator combined with filter stays scoped to own rows
        op_rows, op_total = service.list_logs(
            db,
            current_user=users["op1"],
            target_id="2001",
        )
        assert op_total == 2
        assert [parse_payload(r.request_payload)["seq"] for r in op_rows] == [2, 1]

        # Invalid pagination raises BadRequestError
        with pytest.raises(BadRequestError):
            service.list_logs(db, current_user=users["admin"], page=0)
        with pytest.raises(BadRequestError):
            service.list_logs(db, current_user=users["admin"], page_size=0)
