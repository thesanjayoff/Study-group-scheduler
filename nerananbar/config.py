"""Single source of truth for application configuration.

Rename the app across the entire UI, ICS metadata, PWA manifest, and reminder
templates by changing APP_NAME (or setting the APP_NAME environment variable).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


# Single config constant for renaming the application everywhere.
APP_NAME: str = os.environ.get("APP_NAME", "Nera Nanbar")
APP_NAME_TA: str = os.environ.get("APP_NAME_TA", "நேர நண்பர்")
APP_SLUG: str = os.environ.get("APP_SLUG", "nera-nanbar")
APP_VERSION: str = "1.0.0"


@dataclass(frozen=True)
class Settings:
    app_name: str = APP_NAME
    app_name_ta: str = APP_NAME_TA
    app_slug: str = APP_SLUG
    default_timezone: str = os.environ.get("DEFAULT_TZ", "Asia/Kolkata")
    default_locale: str = os.environ.get("DEFAULT_LOCALE", "en")
    supported_locales: tuple[str, ...] = ("en", "ta")

    # Persistence
    db_path: str = os.environ.get("DB_PATH", os.path.join("data", "nerananbar.db"))
    base_url: str = os.environ.get("BASE_URL", "http://localhost:8000")

    # Security & upload caps
    max_ics_bytes: int = int(os.environ.get("MAX_ICS_BYTES", str(2 * 1024 * 1024)))
    max_csv_bytes: int = int(os.environ.get("MAX_CSV_BYTES", str(1 * 1024 * 1024)))
    max_image_bytes: int = int(os.environ.get("MAX_IMAGE_BYTES", str(5 * 1024 * 1024)))
    max_url_fetch_bytes: int = int(os.environ.get("MAX_URL_FETCH_BYTES", str(2 * 1024 * 1024)))
    url_fetch_timeout_s: float = float(os.environ.get("URL_FETCH_TIMEOUT_S", "8.0"))
    token_bytes: int = 24  # 192 bits of entropy -> 32 URL-safe chars

    # Rate limits (per IP per window)
    rate_limit_create_poll: int = int(os.environ.get("RL_CREATE_POLL", "30"))
    rate_limit_respond: int = int(os.environ.get("RL_RESPOND", "120"))
    rate_limit_import: int = int(os.environ.get("RL_IMPORT", "30"))
    rate_limit_window_s: int = int(os.environ.get("RL_WINDOW_S", "600"))

    # Retention & expiry
    default_poll_expiry_days: int = int(os.environ.get("DEFAULT_POLL_EXPIRY_DAYS", "30"))
    delete_after_event_days: int = int(os.environ.get("DELETE_AFTER_EVENT_DAYS", "30"))

    # Respectful reminders
    reminder_daily_cap: int = int(os.environ.get("REMINDER_DAILY_CAP", "1"))
    reminder_total_cap: int = int(os.environ.get("REMINDER_TOTAL_CAP", "3"))
    quiet_hours_start: int = int(os.environ.get("QUIET_HOURS_START", "22"))  # 22:00 local
    quiet_hours_end: int = int(os.environ.get("QUIET_HOURS_END", "7"))       # 07:00 local

    # Optional local AI (OFF by default)
    ai_enabled: bool = os.environ.get("AI_ENABLED", "false").lower() in ("1", "true", "yes")
    ai_endpoint: str = os.environ.get("AI_ENDPOINT", "http://127.0.0.1:11434/api/generate")
    ai_model: str = os.environ.get("AI_MODEL", "llama3.2:3b")

    # Supported grid cell granularities (minutes)
    grid_granularities: tuple[int, ...] = (15, 30, 60)

    # Privacy-first secret key for optional session signing (generated if unset)
    secret_key: str = field(
        default_factory=lambda: os.environ.get("SECRET_KEY", "")
    )

    # Demo seeding on first run
    seed_demo_data: bool = os.environ.get("SEED_DEMO_DATA", "true").lower() in ("1", "true", "yes")


settings = Settings()
