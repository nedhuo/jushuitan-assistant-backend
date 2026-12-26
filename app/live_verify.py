"""Backward-compatible shim for ``app.cli.live_verify``."""

from __future__ import annotations

from app.cli.live_verify import (
    DEFAULT_LIVE_VERIFY_DAYS,
    DEFAULT_REMARK,
    MAX_LIVE_VERIFY_DAYS,
    REQUIRED_LIVE_CREDENTIALS,
    WEBHOOK_EXPECTED_BODY,
    CheckResult,
    CheckStatus,
    LiveVerifier,
    build_arg_parser,
    build_report_payload,
    format_json_report,
    format_text_report,
    main,
    missing_live_credentials,
)

__all__ = [
    "CheckResult",
    "CheckStatus",
    "DEFAULT_LIVE_VERIFY_DAYS",
    "DEFAULT_REMARK",
    "LiveVerifier",
    "MAX_LIVE_VERIFY_DAYS",
    "REQUIRED_LIVE_CREDENTIALS",
    "WEBHOOK_EXPECTED_BODY",
    "build_arg_parser",
    "build_report_payload",
    "format_json_report",
    "format_text_report",
    "main",
    "missing_live_credentials",
]

if __name__ == "__main__":
    raise SystemExit(main())
