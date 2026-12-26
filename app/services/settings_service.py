"""Runtime system settings and incremental sync cursor persistence."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import SystemSetting, utc_now
from app.errors import BadRequestError

SETTING_RELEASE_LABEL = "release_label"
SETTING_LOW_STOCK_THRESHOLD = "low_stock_threshold"
SETTING_SUPPLIER_OVERDUE_HOURS = "supplier_overdue_hours"
SYNC_CURSOR_PREFIX = "sync_cursor."

_RUNTIME_SETTING_KEYS = (
    SETTING_RELEASE_LABEL,
    SETTING_LOW_STOCK_THRESHOLD,
    SETTING_SUPPLIER_OVERDUE_HOURS,
)


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """Effective runtime business parameters (DB overrides with config defaults)."""

    release_label: str
    low_stock_threshold: int
    supplier_overdue_hours: int


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _upsert_setting(db: Session, key: str, value: str, now: datetime) -> SystemSetting:
    row = db.get(SystemSetting, key)
    if row is None:
        row = SystemSetting(key=key, value=value, updated_at=now)
        db.add(row)
        return row
    row.value = value
    row.updated_at = now
    return row


class SettingsService:
    """Read/write service for ``system_settings`` key-value entries."""

    @staticmethod
    def get_value(db: Session, key: str) -> str | None:
        """Return the raw string value for ``key``, or ``None`` if unset."""
        row = db.get(SystemSetting, key)
        return row.value if row is not None else None

    @staticmethod
    def set_value(db: Session, key: str, value: str) -> SystemSetting:
        """Insert or update a ``system_settings`` entry with current UTC timestamp."""
        row = _upsert_setting(db, key, value, utc_now())
        db.commit()
        return row

    @staticmethod
    def get_runtime_settings(db: Session, app_settings: Settings) -> RuntimeSettings:
        """Return effective runtime settings by layering DB overrides over app config defaults."""
        rows = db.scalars(
            select(SystemSetting).where(SystemSetting.key.in_(_RUNTIME_SETTING_KEYS))
        ).all()
        overrides = {row.key: row.value for row in rows}

        release_label = overrides.get(SETTING_RELEASE_LABEL, app_settings.default_release_label)
        raw_low_stock = overrides.get(SETTING_LOW_STOCK_THRESHOLD)
        low_stock_threshold = (
            int(raw_low_stock)
            if raw_low_stock is not None
            else app_settings.default_low_stock_threshold
        )
        raw_overdue_hours = overrides.get(SETTING_SUPPLIER_OVERDUE_HOURS)
        supplier_overdue_hours = (
            int(raw_overdue_hours)
            if raw_overdue_hours is not None
            else app_settings.default_supplier_overdue_hours
        )
        return RuntimeSettings(
            release_label=release_label,
            low_stock_threshold=low_stock_threshold,
            supplier_overdue_hours=supplier_overdue_hours,
        )

    @staticmethod
    def update_runtime_settings(
        db: Session,
        app_settings: Settings,
        *,
        release_label: str | None = None,
        low_stock_threshold: int | None = None,
        supplier_overdue_hours: int | None = None,
    ) -> RuntimeSettings:
        """Validate and persist runtime setting overrides, returning the updated effective view."""
        updates: dict[str, str] = {}

        if release_label is not None:
            normalized_label = release_label.strip()
            if not normalized_label:
                raise BadRequestError("release_label 不能为空")
            updates[SETTING_RELEASE_LABEL] = normalized_label

        if low_stock_threshold is not None:
            if isinstance(low_stock_threshold, bool) or low_stock_threshold < 0:
                raise BadRequestError("low_stock_threshold 必须大于或等于 0")
            updates[SETTING_LOW_STOCK_THRESHOLD] = str(low_stock_threshold)

        if supplier_overdue_hours is not None:
            if isinstance(supplier_overdue_hours, bool) or supplier_overdue_hours < 1:
                raise BadRequestError("supplier_overdue_hours 必须大于或等于 1")
            updates[SETTING_SUPPLIER_OVERDUE_HOURS] = str(supplier_overdue_hours)

        if updates:
            now = utc_now()
            for key, value in updates.items():
                _upsert_setting(db, key, value, now)
            db.commit()

        return SettingsService.get_runtime_settings(db, app_settings)

    @staticmethod
    def get_sync_cursor(db: Session, domain: str) -> datetime | None:
        """Return the UTC sync cursor datetime for ``domain``, or ``None`` if not recorded."""
        normalized_domain = domain.strip()
        if not normalized_domain:
            raise BadRequestError("sync cursor domain 不能为空")
        raw = SettingsService.get_value(db, f"{SYNC_CURSOR_PREFIX}{normalized_domain}")
        if raw is None:
            return None
        return _normalize_utc(datetime.fromisoformat(raw))

    @staticmethod
    def set_sync_cursor(db: Session, domain: str, cursor_dt: datetime) -> None:
        """Persist ``cursor_dt`` as an ISO 8601 UTC string under ``sync_cursor.<domain>``."""
        normalized_domain = domain.strip()
        if not normalized_domain:
            raise BadRequestError("sync cursor domain 不能为空")
        SettingsService.set_value(
            db,
            f"{SYNC_CURSOR_PREFIX}{normalized_domain}",
            _normalize_utc(cursor_dt).isoformat(),
        )
