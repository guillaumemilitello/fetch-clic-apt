"""Configuration loading, URL parsing, and validation."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Mapping
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from dotenv import dotenv_values

MIN_POLL_INTERVAL_SECONDS = 300
DEFAULT_POLL_INTERVAL_SECONDS = 1200
DEFAULT_POLL_JITTER_SECONDS = 60
DEFAULT_TIMEZONE = "America/Toronto"
DEFAULT_MONTHS_AHEAD = 3

_TAKE_APPT_PATH_RE = re.compile(r"^/(?P<establishment_id>\d+)/take-appt/?$")
_EXPIRING_QUERY_PARAMS = {"searchid"}
_TIME_HHMM_RE = re.compile(r"^(?P<hour>\d{1,2}):(?P<minute>\d{2})$")
_WEEKDAY_MAP = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}
DEFAULT_DAILY_EMAIL_DAYS = (0, 1, 2, 3, 4)  # Monday-Friday
DEFAULT_ERROR_ALERT_THRESHOLD = 2
DEFAULT_ERROR_ALERT_COOLDOWN_SECONDS = 14400  # 4 hours
DEFAULT_DAILY_HISTORY_LIMIT = 50


class ConfigError(ValueError):
    """Raised when configuration or a booking URL is invalid."""


def redact(value: str | None) -> str:
    """Return a safe placeholder for secrets in logs or error messages."""
    if not value:
        return "<unset>"
    return "<redacted>"


def _clean_env_str(raw: str | None) -> str:
    """Strip whitespace and matching surrounding quotes (handles Docker --env-file)."""
    if not raw:
        return ""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _parse_bool(raw: str | bool | None, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ConfigError(f"Invalid boolean value: {raw!r}")


def _parse_int(raw: str | int | None, name: str, default: int) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _parse_int_list(raw: str | list[int] | list[str] | None, name: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw]
    else:
        items = [part.strip() for part in raw.split(",")]
    result: list[int] = []
    for item in items:
        if not item or item.lower() == "null":
            continue
        try:
            result.append(int(item))
        except ValueError as exc:
            raise ConfigError(f"{name} contains non-integer value: {item!r}") from exc
    return tuple(dict.fromkeys(result))


def _parse_email_list(raw: str | None) -> tuple[str, ...]:
    cleaned = _clean_env_str(raw)
    if not cleaned:
        return ()
    return tuple(part.strip() for part in cleaned.split(",") if part.strip())


def parse_time_hhmm(raw: str | None, name: str) -> time | None:
    """Parse an HH:MM (24-hour) string into a datetime.time object, or None if blank."""
    if not raw or not raw.strip():
        return None
    match = _TIME_HHMM_RE.match(raw.strip())
    if not match:
        raise ConfigError(f"{name} must be in HH:MM 24-hour format, got {raw!r}.")
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ConfigError(f"{name} is out of range (00:00-23:59), got {raw!r}.")
    return time(hour=hour, minute=minute)


def parse_time_list(raw: str | None, name: str) -> tuple[time, ...]:
    """Parse comma-separated HH:MM (24-hour) strings into sorted unique time objects."""
    cleaned = _clean_env_str(raw)
    if not cleaned:
        return ()
    times: list[time] = []
    for part in cleaned.split(","):
        item = part.strip()
        if not item:
            continue
        parsed = parse_time_hhmm(item, name)
        if parsed is not None:
            times.append(parsed)
    return tuple(sorted(set(times)))


def parse_weekdays(raw: str | None, name: str = "DAILY_EMAIL_DAYS") -> tuple[int, ...]:
    """Parse comma-separated weekdays (mon..sun, weekdays, weekends, all) into 0..6 ints."""
    if not raw or not raw.strip():
        return DEFAULT_DAILY_EMAIL_DAYS
    days: list[int] = []
    for part in raw.split(","):
        token = part.strip().lower()
        if not token:
            continue
        if token == "weekdays":
            days.extend((0, 1, 2, 3, 4))
        elif token == "weekends":
            days.extend((5, 6))
        elif token == "all":
            days.extend((0, 1, 2, 3, 4, 5, 6))
        elif token in _WEEKDAY_MAP:
            days.append(_WEEKDAY_MAP[token])
        else:
            raise ConfigError(
                f"{name} contains invalid day {part!r}. Use mon..sun, weekdays, weekends, or all."
            )
    if not days:
        raise ConfigError(f"{name} must contain at least one day.")
    return tuple(sorted(set(days)))


@dataclass(frozen=True)
class ParsedBookingUrl:
    """Structured identifiers extracted from a Clic Santé booking URL."""

    establishment_id: int
    service_id: int
    places: tuple[int, ...]
    clean_url: str


def parse_booking_url(url: str) -> ParsedBookingUrl:
    """Parse a Clic Santé take-appt URL and strip expiring parameters like searchId."""
    cleaned = url.strip()
    if not cleaned:
        raise ConfigError("Booking URL cannot be empty.")

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise ConfigError("Booking URL must start with http:// or https://.")

    host = (parsed.hostname or "").lower()
    if host != "clicsante.ca" and not host.endswith(".clicsante.ca"):
        raise ConfigError(f"Booking URL host must belong to clicsante.ca, got {host!r}.")

    match = _TAKE_APPT_PATH_RE.match(parsed.path)
    if not match:
        raise ConfigError(
            "Booking URL path must match /<establishment_id>/take-appt "
            f"(got {parsed.path!r})."
        )

    establishment_id = int(match.group("establishment_id"))
    query = parse_qs(parsed.query, keep_blank_values=False)

    portal_est_values = query.get("portalEst")
    if not portal_est_values:
        raise ConfigError("Booking URL is missing required query parameter 'portalEst'.")
    try:
        service_id = int(portal_est_values[0])
    except ValueError as exc:
        raise ConfigError(
            f"Query parameter 'portalEst' must be an integer, got {portal_est_values[0]!r}."
        ) from exc

    places: list[int] = []
    for raw_place in query.get("portalPlace", []):
        places.extend(_parse_int_list(raw_place, "portalPlace"))

    filtered_pairs: list[tuple[str, str]] = []
    for key, values in query.items():
        if key.lower() in _EXPIRING_QUERY_PARAMS:
            continue
        for value in values:
            filtered_pairs.append((key, value))

    clean_query = urlencode(filtered_pairs, safe=",")
    clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", clean_query, ""))

    return ParsedBookingUrl(
        establishment_id=establishment_id,
        service_id=service_id,
        places=tuple(dict.fromkeys(places)),
        clean_url=clean_url,
    )


def build_clean_booking_url(
    establishment_id: int,
    service_id: int,
    places: tuple[int, ...] = (),
) -> str:
    """Build a canonical Clic Santé booking URL without expiring searchId tokens."""
    params: list[tuple[str, str]] = []
    if places:
        params.append(("portalPlace", str(places[0])))
    params.append(("portalEst", str(service_id)))
    return f"https://clients3.clicsante.ca/{establishment_id}/take-appt?{urlencode(params)}"


@dataclass(frozen=True)
class TargetConfig:
    """Single Clic Santé clinic/service monitoring target."""

    establishment_id: int
    service_id: int
    places: tuple[int, ...] = ()
    timezone: str = DEFAULT_TIMEZONE
    months_ahead: int = DEFAULT_MONTHS_AHEAD
    gap_mode: bool = False
    label: str | None = None
    booking_url: str | None = None

    def __post_init__(self) -> None:
        if self.establishment_id <= 0:
            raise ConfigError("establishment_id must be a positive integer.")
        if self.service_id <= 0:
            raise ConfigError("service_id must be a positive integer.")
        if self.months_ahead < 1:
            raise ConfigError("months_ahead must be at least 1.")

    @property
    def target_key(self) -> str:
        """Stable key used for state deduplication (scoped by places when specified)."""
        base = f"{self.establishment_id}:{self.service_id}"
        if self.places:
            places_part = ",".join(str(p) for p in sorted(set(self.places)))
            return f"{base}:{places_part}"
        return base

    @property
    def clean_booking_url(self) -> str:
        """Return a shareable booking URL with no expiring searchId."""
        if self.booking_url:
            return parse_booking_url(self.booking_url).clean_url
        return build_clean_booking_url(self.establishment_id, self.service_id, self.places)


@dataclass(frozen=True)
class SmtpConfig:
    """SMTP email notification configuration."""

    host: str = ""
    port: int = 587
    use_tls: bool = True
    username: str = ""
    password: str = field(default="", repr=False)
    email_from: str = ""
    email_to: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        """Return True when enough SMTP settings are present to send email."""
        return bool(self.host and self.email_from and self.email_to)


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration."""

    targets: tuple[TargetConfig, ...]
    auth_header: str = field(default="", repr=False)
    product_header: str = "clicsante"
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS
    poll_jitter_seconds: int = DEFAULT_POLL_JITTER_SECONDS
    timezone: str = DEFAULT_TIMEZONE
    quiet_hours_start: time | None = None
    quiet_hours_end: time | None = None
    daily_email_times: tuple[time, ...] = ()
    daily_email_days: tuple[int, ...] = DEFAULT_DAILY_EMAIL_DAYS
    send_startup_email: bool = False
    error_alert_enabled: bool = True
    error_alert_threshold: int = DEFAULT_ERROR_ALERT_THRESHOLD
    error_alert_cooldown_seconds: int = DEFAULT_ERROR_ALERT_COOLDOWN_SECONDS
    daily_history_limit: int = DEFAULT_DAILY_HISTORY_LIMIT
    state_file: Path = Path("state.json")
    smtp: SmtpConfig = field(default_factory=SmtpConfig)

    @property
    def daily_email_time(self) -> time | None:
        """Backward-compatible accessor returning the first configured daily time."""
        return self.daily_email_times[0] if self.daily_email_times else None


def _target_from_dict(
    entry: Mapping[str, object],
    default_timezone: str,
    default_months: int,
    default_gap_mode: bool,
) -> TargetConfig:
    label = str(entry["label"]).strip() if entry.get("label") else None
    timezone = str(entry.get("timezone") or default_timezone).strip()
    months_ahead = _parse_int(
        entry.get("months_ahead") if isinstance(entry.get("months_ahead"), (str, int)) else None,
        "months_ahead",
        default_months,
    )
    gap_mode_raw = entry.get("gap_mode")
    gap_mode = (
        _parse_bool(gap_mode_raw, default_gap_mode)
        if isinstance(gap_mode_raw, (str, bool))
        else default_gap_mode
    )

    booking_url_raw = entry.get("booking_url")
    if booking_url_raw:
        parsed = parse_booking_url(str(booking_url_raw))
        explicit_places = entry.get("places")
        places = (
            _parse_int_list(explicit_places, "places")
            if isinstance(explicit_places, (str, list))
            else parsed.places
        )
        return TargetConfig(
            establishment_id=parsed.establishment_id,
            service_id=parsed.service_id,
            places=places,
            timezone=timezone,
            months_ahead=months_ahead,
            gap_mode=gap_mode,
            label=label,
            booking_url=parsed.clean_url,
        )

    est_raw = entry.get("establishment_id")
    svc_raw = entry.get("service_id")
    if est_raw is None or svc_raw is None:
        raise ConfigError(
            "Each target must specify either 'booking_url' or both "
            "'establishment_id' and 'service_id'."
        )
    places_raw = entry.get("places")
    places = _parse_int_list(places_raw, "places") if isinstance(places_raw, (str, list)) else ()
    return TargetConfig(
        establishment_id=_parse_int(
            est_raw if isinstance(est_raw, (str, int)) else None, "establishment_id", 0
        ),
        service_id=_parse_int(
            svc_raw if isinstance(svc_raw, (str, int)) else None, "service_id", 0
        ),
        places=places,
        timezone=timezone,
        months_ahead=months_ahead,
        gap_mode=gap_mode,
        label=label,
    )


def _load_targets_file(
    path: Path,
    default_timezone: str,
    default_months: int,
    default_gap_mode: bool,
) -> tuple[TargetConfig, ...]:
    if not path.exists():
        raise ConfigError(f"Targets file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Targets file is not valid JSON ({path}): {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise ConfigError("Targets file must contain a non-empty JSON array.")
    targets: list[TargetConfig] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"Target entry #{index + 1} must be a JSON object.")
        targets.append(
            _target_from_dict(item, default_timezone, default_months, default_gap_mode)
        )
    return tuple(targets)


def _merge_env(env_file: Path | None, environ: Mapping[str, str] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file and env_file.exists():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                merged[key] = value
    source = os.environ if environ is None else environ
    for key, value in source.items():
        merged[key] = value
    return merged


def load_config(
    env_file: Path | None = None,
    *,
    url_override: str | None = None,
    months_override: int | None = None,
    require_min_interval: bool = False,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load application configuration from .env and environment variables."""
    values = _merge_env(env_file, environ)

    default_timezone = _clean_env_str(values.get("CLICSANTE_TIMEZONE")) or DEFAULT_TIMEZONE
    default_months = (
        months_override
        if months_override is not None
        else _parse_int(values.get("CLICSANTE_MONTHS_AHEAD"), "CLICSANTE_MONTHS_AHEAD", DEFAULT_MONTHS_AHEAD)
    )
    default_gap_mode = _parse_bool(values.get("CLICSANTE_GAP_MODE"), default=False)

    targets_file_raw = _clean_env_str(values.get("CLICSANTE_TARGETS_FILE"))
    booking_url_raw = _clean_env_str(values.get("CLICSANTE_BOOKING_URL"))
    est_id_raw = _clean_env_str(values.get("CLICSANTE_ESTABLISHMENT_ID"))
    svc_id_raw = _clean_env_str(values.get("CLICSANTE_SERVICE_ID"))

    if url_override:
        parsed = parse_booking_url(url_override)
        targets = (
            TargetConfig(
                establishment_id=parsed.establishment_id,
                service_id=parsed.service_id,
                places=parsed.places,
                timezone=default_timezone,
                months_ahead=default_months,
                gap_mode=default_gap_mode,
                booking_url=parsed.clean_url,
            ),
        )
    elif targets_file_raw:
        targets = _load_targets_file(
            Path(targets_file_raw),
            default_timezone,
            default_months,
            default_gap_mode,
        )
        if months_override is not None:
            targets = tuple(
                TargetConfig(
                    establishment_id=t.establishment_id,
                    service_id=t.service_id,
                    places=t.places,
                    timezone=t.timezone,
                    months_ahead=months_override,
                    gap_mode=t.gap_mode,
                    label=t.label,
                    booking_url=t.booking_url,
                )
                for t in targets
            )
    elif booking_url_raw:
        parsed = parse_booking_url(booking_url_raw)
        targets = (
            TargetConfig(
                establishment_id=parsed.establishment_id,
                service_id=parsed.service_id,
                places=parsed.places,
                timezone=default_timezone,
                months_ahead=default_months,
                gap_mode=default_gap_mode,
                booking_url=parsed.clean_url,
            ),
        )
    elif est_id_raw and svc_id_raw:
        est_id = _parse_int(est_id_raw, "CLICSANTE_ESTABLISHMENT_ID", 0)
        svc_id = _parse_int(svc_id_raw, "CLICSANTE_SERVICE_ID", 0)
        places = _parse_int_list(_clean_env_str(values.get("CLICSANTE_PLACES")), "CLICSANTE_PLACES")
        targets = (
            TargetConfig(
                establishment_id=est_id,
                service_id=svc_id,
                places=places,
                timezone=default_timezone,
                months_ahead=default_months,
                gap_mode=default_gap_mode,
            ),
        )
    else:
        raise ConfigError(
            "No monitoring target configured. Set CLICSANTE_BOOKING_URL, "
            "CLICSANTE_ESTABLISHMENT_ID + CLICSANTE_SERVICE_ID, CLICSANTE_TARGETS_FILE, "
            "or pass --url."
        )

    poll_interval = _parse_int(
        values.get("POLL_INTERVAL_SECONDS"),
        "POLL_INTERVAL_SECONDS",
        DEFAULT_POLL_INTERVAL_SECONDS,
    )
    if require_min_interval and poll_interval < MIN_POLL_INTERVAL_SECONDS:
        raise ConfigError(
            f"POLL_INTERVAL_SECONDS must be at least {MIN_POLL_INTERVAL_SECONDS}s "
            f"in --watch mode to stay polite (got {poll_interval}s)."
        )

    poll_jitter = _parse_int(
        values.get("POLL_JITTER_SECONDS"),
        "POLL_JITTER_SECONDS",
        DEFAULT_POLL_JITTER_SECONDS,
    )
    if poll_jitter < 0:
        raise ConfigError("POLL_JITTER_SECONDS cannot be negative.")

    quiet_start = parse_time_hhmm(values.get("QUIET_HOURS_START"), "QUIET_HOURS_START")
    quiet_end = parse_time_hhmm(values.get("QUIET_HOURS_END"), "QUIET_HOURS_END")
    if (quiet_start is None) != (quiet_end is None):
        raise ConfigError(
            "Both QUIET_HOURS_START and QUIET_HOURS_END must be set together (or both blank)."
        )
    if quiet_start is not None and quiet_start == quiet_end:
        raise ConfigError("QUIET_HOURS_START and QUIET_HOURS_END cannot be identical.")

    daily_email_times = parse_time_list(values.get("DAILY_EMAIL_TIME"), "DAILY_EMAIL_TIME")
    daily_email_days = parse_weekdays(values.get("DAILY_EMAIL_DAYS"), "DAILY_EMAIL_DAYS")
    send_startup_email = _parse_bool(values.get("SEND_STARTUP_EMAIL"), default=False)
    error_alert_enabled = _parse_bool(values.get("ERROR_ALERT_ENABLED"), default=True)
    error_alert_threshold = _parse_int(
        values.get("ERROR_ALERT_THRESHOLD"),
        "ERROR_ALERT_THRESHOLD",
        DEFAULT_ERROR_ALERT_THRESHOLD,
    )
    if error_alert_threshold < 1:
        raise ConfigError("ERROR_ALERT_THRESHOLD must be at least 1.")
    error_alert_cooldown_seconds = _parse_int(
        values.get("ERROR_ALERT_COOLDOWN_SECONDS"),
        "ERROR_ALERT_COOLDOWN_SECONDS",
        DEFAULT_ERROR_ALERT_COOLDOWN_SECONDS,
    )
    if error_alert_cooldown_seconds < 300:
        raise ConfigError("ERROR_ALERT_COOLDOWN_SECONDS must be at least 300.")
    daily_history_limit = _parse_int(
        values.get("DAILY_HISTORY_LIMIT"),
        "DAILY_HISTORY_LIMIT",
        DEFAULT_DAILY_HISTORY_LIMIT,
    )
    if daily_history_limit < 0:
        raise ConfigError("DAILY_HISTORY_LIMIT cannot be negative.")

    smtp = SmtpConfig(
        host=_clean_env_str(values.get("SMTP_HOST")),
        port=_parse_int(values.get("SMTP_PORT"), "SMTP_PORT", 587),
        use_tls=_parse_bool(values.get("SMTP_USE_TLS"), default=True),
        username=_clean_env_str(values.get("SMTP_USERNAME")),
        password=values.get("SMTP_PASSWORD") or "",
        email_from=_clean_env_str(values.get("EMAIL_FROM")),
        email_to=_parse_email_list(values.get("EMAIL_TO")),
    )

    state_file = Path(_clean_env_str(values.get("STATE_FILE")) or "state.json")
    auth_header = _clean_env_str(values.get("CLICSANTE_AUTH_HEADER"))
    product_header = _clean_env_str(values.get("CLICSANTE_PRODUCT_HEADER")) or "clicsante"

    return AppConfig(
        targets=targets,
        auth_header=auth_header,
        product_header=product_header,
        poll_interval_seconds=poll_interval,
        poll_jitter_seconds=poll_jitter,
        timezone=default_timezone,
        quiet_hours_start=quiet_start,
        quiet_hours_end=quiet_end,
        daily_email_times=daily_email_times,
        daily_email_days=daily_email_days,
        send_startup_email=send_startup_email,
        error_alert_enabled=error_alert_enabled,
        error_alert_threshold=error_alert_threshold,
        error_alert_cooldown_seconds=error_alert_cooldown_seconds,
        daily_history_limit=daily_history_limit,
        state_file=state_file,
        smtp=smtp,
    )
