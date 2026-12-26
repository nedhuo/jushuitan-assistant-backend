"""CLI entrypoint and report formatters for live integration verification."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from typing import Any

from app.cli.live_verify_checks import (
    DEFAULT_LIVE_VERIFY_DAYS,
    DEFAULT_REMARK,
    MAX_LIVE_VERIFY_DAYS,
    REQUIRED_LIVE_CREDENTIALS,
    WEBHOOK_EXPECTED_BODY,
    CheckResult,
    CheckStatus,
    LiveVerifier,
    collect_secrets,
    missing_live_credentials,
    redact_text,
    redact_value,
)
from app.config import Settings
from app.db.base import Base, create_db_engine
from app.db.session import create_session_factory
from app.jushuitan.client import JushuitanClient
from app.jushuitan.gateway import JushuitanGateway
from app.jushuitan.token_manager import JstTokenManager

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


def build_report_payload(results: Sequence[CheckResult], settings: Settings) -> dict[str, Any]:
    """Build a sanitized, machine-readable verification report dictionary."""
    secrets = collect_secrets(settings)
    counts = {
        "passed": sum(1 for item in results if item.status == "passed"),
        "failed": sum(1 for item in results if item.status == "failed"),
        "warning": sum(1 for item in results if item.status == "warning"),
        "skipped": sum(1 for item in results if item.status == "skipped"),
    }
    payload = {
        "ok": counts["failed"] == 0,
        "summary": counts,
        "results": [item.to_dict() for item in results],
    }
    return redact_value(payload, secrets)


def format_json_report(results: Sequence[CheckResult], settings: Settings) -> str:
    """Format verification results as sanitized JSON."""
    payload = build_report_payload(results, settings)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    return redact_text(rendered, collect_secrets(settings))


def format_text_report(results: Sequence[CheckResult], settings: Settings) -> str:
    """Format verification results as a human-readable sanitized text report."""
    payload = build_report_payload(results, settings)
    lines = ["=== 聚水潭真实接口联调门禁报告 ==="]
    for item in payload["results"]:
        tag = item["status"].upper()
        lines.append(f"[{tag}] {item['name']}: {item['message']}")
    summary = payload["summary"]
    lines.append(
        "汇总: "
        f"passed={summary['passed']} "
        f"warning={summary['warning']} "
        f"skipped={summary['skipped']} "
        f"failed={summary['failed']}"
    )
    rendered = "\n".join(lines)
    return redact_text(rendered, collect_secrets(settings))


def _days_arg_type(raw_value: str) -> int:
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("days 必须为整数") from exc
    if value < 1 or value > MAX_LIVE_VERIFY_DAYS:
        raise argparse.ArgumentTypeError(f"days 必须在 1 到 {MAX_LIVE_VERIFY_DAYS} 之间")
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for ``python -m app.live_verify``."""
    parser = argparse.ArgumentParser(
        prog="python -m app.live_verify",
        description="聚水潭开放平台真实接口联调门禁验证工具（PRD §5.1 / DEV_PLAN §5）",
    )
    parser.add_argument(
        "--days",
        type=_days_arg_type,
        default=DEFAULT_LIVE_VERIFY_DAYS,
        help="订单与库存查询回溯天数（1..7，默认 3）",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        help="显式允许执行写接口验证（必须同时提供 --test-o-id 才会执行）",
    )
    parser.add_argument(
        "--test-o-id",
        type=int,
        default=None,
        help="指定用于写接口验证的测试订单内部单号 o_id（必须同时提供 --allow-write）",
    )
    parser.add_argument(
        "--webhook-url",
        type=str,
        default=None,
        help="待探测的库存 Webhook 回调 URL（如 https://example.com/webhooks/jushuitan/inventory）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="以机器可读 JSON 格式输出验证报告",
    )
    return parser


async def _run_with_default_verifier(
    settings: Settings,
    *,
    days: int,
    test_o_id: int | None,
    allow_write: bool,
    webhook_url: str | None,
) -> list[CheckResult]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    token_manager = JstTokenManager(session_factory=session_factory, settings=settings)
    client = JushuitanClient(settings=settings, token_manager=token_manager)
    gateway = JushuitanGateway(client=client)
    verifier = LiveVerifier(gateway=gateway, settings=settings)
    try:
        return await verifier.run_all(
            days=days,
            test_o_id=test_o_id,
            allow_write=allow_write,
            webhook_url=webhook_url,
        )
    finally:
        await client.aclose()
        await token_manager.aclose()
        engine.dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    verifier: LiveVerifier | None = None,
) -> int:
    """CLI entrypoint returning exit code 0 (pass), 1 (check failed), or 2 (missing creds)."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    active_settings = settings or Settings()
    missing = missing_live_credentials(active_settings)
    if missing:
        message = (
            f"缺少必需的聚水潭开放平台凭证环境变量: {', '.join(missing)}。"
            "请通过环境变量或 Secrets 注入后再运行（严禁写入代码仓库）。"
        )
        if args.output_json:
            payload = {
                "ok": False,
                "error": "missing_credentials",
                "missing_credentials": missing,
                "message": message,
                "results": [],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(message, file=sys.stderr)
        return 2

    if verifier is not None:
        results = asyncio.run(
            verifier.run_all(
                days=args.days,
                test_o_id=args.test_o_id,
                allow_write=args.allow_write,
                webhook_url=args.webhook_url,
            )
        )
    else:
        results = asyncio.run(
            _run_with_default_verifier(
                active_settings,
                days=args.days,
                test_o_id=args.test_o_id,
                allow_write=args.allow_write,
                webhook_url=args.webhook_url,
            )
        )

    if args.output_json:
        print(format_json_report(results, active_settings))
    else:
        print(format_text_report(results, active_settings))

    has_failure = any(result.status == "failed" for result in results)
    return 1 if has_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
