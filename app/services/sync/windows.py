"""Time window slicing and cursor/backfill window resolution for incremental sync."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.errors import BadRequestError

SYNC_OVERLAP_SECONDS = 60
MAX_WINDOW_DAYS = 7
MAX_BACKFILL_DAYS = 365


def normalize_utc(dt: datetime) -> datetime:
    """Return a timezone-aware UTC datetime, assuming naive datetimes are UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def validate_backfill_days(days: int) -> None:
    """Ensure backfill day count is an integer within ``[1, MAX_BACKFILL_DAYS]``."""
    if isinstance(days, bool) or days < 1 or days > MAX_BACKFILL_DAYS:
        raise BadRequestError(f"backfill_days 必须在 1 到 {MAX_BACKFILL_DAYS} 之间")


def slice_time_windows(
    start: datetime,
    end: datetime,
    max_days: int = MAX_WINDOW_DAYS,
) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end]`` into contiguous windows each spanning at most ``max_days``."""
    if isinstance(max_days, bool) or max_days < 1:
        raise ValueError("max_days must be a positive integer")

    if (start.tzinfo is None) != (end.tzinfo is None):
        start = normalize_utc(start)
        end = normalize_utc(end)

    if start > end:
        raise ValueError("start must be less than or equal to end")
    if start == end:
        return [(start, end)]

    max_span = timedelta(days=max_days)
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        window_end = min(cursor + max_span, end)
        windows.append((cursor, window_end))
        cursor = window_end
    return windows


def resolve_sync_windows(
    *,
    now: datetime,
    existing_cursor: datetime | None,
    default_initial_days: int,
    backfill_days: int | None = None,
    max_window_days: int = MAX_WINDOW_DAYS,
    overlap_seconds: int = SYNC_OVERLAP_SECONDS,
) -> list[tuple[datetime, datetime]]:
    """Compute sliced UTC sync windows from backfill settings or persisted cursor."""
    end_time = normalize_utc(now)

    if backfill_days is not None:
        validate_backfill_days(backfill_days)
        start_time = end_time - timedelta(days=backfill_days)
    elif existing_cursor is None:
        initial_days = max(1, default_initial_days)
        start_time = end_time - timedelta(days=initial_days)
    else:
        cursor_utc = normalize_utc(existing_cursor)
        start_time = min(cursor_utc - timedelta(seconds=overlap_seconds), end_time)

    return slice_time_windows(start_time, end_time, max_days=max_window_days)
