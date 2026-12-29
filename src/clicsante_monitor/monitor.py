"""Core availability checking, status formatting, and polite polling loop."""

from __future__ import annotations

import random
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .client import ClicSanteApiError, ClicSanteClient, RateLimitError
from .config import AppConfig, MIN_POLL_INTERVAL_SECONDS, TargetConfig
from .notifier import AvailabilityEvent, Notifier
from .state import StateStore


def _add_months(year: int, month: int, offset: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + offset
    return total // 12, (total % 12) + 1


def month_windows(start_date: date, months_ahead: int) -> list[tuple[date, date]]:
    """Return half-open [YYYY-MM-01, next-month-01) ranges for schedules/public."""
    if months_ahead < 1:
        raise ValueError("months_ahead must be at least 1.")
    windows: list[tuple[date, date]] = []
    for offset in range(months_ahead):
        y1, m1 = _add_months(start_date.year, start_date.month, offset)
        y2, m2 = _add_months(y1, m1, 1)
        windows.append((date(y1, m1, 1), date(y2, m2, 1)))
    return windows


def _extract_service_name(services: list[dict[str, Any]], service_id: int) -> str:
    for svc in services:
        if svc.get("id") == service_id:
            return str(svc.get("name_en") or svc.get("name_fr") or f"Service {service_id}")
    return f"Service {service_id}"


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class CheckResult:
    """Complete availability snapshot for one monitoring target."""

    target_key: str
    target_label: str
    establishment_id: int
    establishment_name: str
    service_id: int
    service_name: str
    checked_at: str
    timezone: str
    available_dates: tuple[str, ...]
    upcoming_dates: tuple[str, ...]
    full_dates: tuple[str, ...]
    first_slot_start: str | None
    first_slot_place: int | None
    booking_url: str
    months_checked: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the result for --json output."""
        return asdict(self)


def check_target(
    client: ClicSanteClient,
    target: TargetConfig,
    *,
    today: date | None = None,
) -> CheckResult:
    """Query Clic Santé API for one target and return all status buckets."""
    try:
        tz = ZoneInfo(target.timezone)
        now = datetime.now(tz)
    except Exception:
        now = datetime.now().astimezone()
    current_date = today or now.date()

    establishment = client.get_establishment(target.establishment_id)
    establishment_name = str(establishment.get("name") or f"Establishment {target.establishment_id}")

    all_places = client.get_places(target.establishment_id)
    place_ids = target.places or tuple(
        int(p["id"]) for p in all_places if isinstance(p, dict) and p.get("id") is not None
    )

    services = client.get_services(target.establishment_id)
    service_name = _extract_service_name(services, target.service_id)
    target_label = target.label or f"{establishment_name} — {service_name}"

    first_slot = client.get_first_availability(
        target.establishment_id,
        target.service_id,
        place_ids,
        target.timezone,
        gap_mode=target.gap_mode,
    )
    first_slot_start = str(first_slot["start"]) if first_slot and first_slot.get("start") else None
    first_slot_place = (
        int(first_slot["place"])
        if first_slot and first_slot.get("place") is not None
        else None
    )

    windows = month_windows(current_date, target.months_ahead)
    first_slot_date = _parse_iso_date(first_slot_start)
    if first_slot_date is not None:
        extra_start = date(first_slot_date.year, first_slot_date.month, 1)
        y2, m2 = _add_months(extra_start.year, extra_start.month, 1)
        extra_window = (extra_start, date(y2, m2, 1))
        if extra_window not in windows and extra_start >= date(current_date.year, current_date.month, 1):
            windows.append(extra_window)
            windows.sort()

    available: set[str] = set()
    upcoming: set[str] = set()
    full: set[str] = set()
    months_checked: list[str] = []

    for date_start, date_stop in windows:
        schedule = client.get_public_schedule(
            target.establishment_id,
            target.service_id,
            date_start,
            date_stop,
            target.timezone,
            gap_mode=target.gap_mode,
        )
        months_checked.append(date_start.strftime("%Y-%m"))
        available.update(str(d) for d in schedule.get("availabilities", []))
        upcoming.update(str(d) for d in schedule.get("upcomingAvailabilities", []))
        full.update(str(d) for d in schedule.get("daysComplete", []))

    return CheckResult(
        target_key=target.target_key,
        target_label=target_label,
        establishment_id=target.establishment_id,
        establishment_name=establishment_name,
        service_id=target.service_id,
        service_name=service_name,
        checked_at=now.isoformat(timespec="seconds"),
        timezone=target.timezone,
        available_dates=tuple(sorted(available)),
        upcoming_dates=tuple(sorted(upcoming)),
        full_dates=tuple(sorted(full)),
        first_slot_start=first_slot_start,
        first_slot_place=first_slot_place,
        booking_url=target.clean_booking_url,
        months_checked=tuple(months_checked),
    )


def is_in_quiet_hours(current: dt_time, start: dt_time, end: dt_time) -> bool:
    """Return True if current time falls inside [start, end) (handles overnight windows)."""
    if start < end:
        return start <= current < end
    return current >= start or current < end


def should_send_daily_email(
    now: datetime,
    daily_time: dt_time | None,
    daily_days: tuple[int, ...],
    last_sent_date: str | None,
) -> bool:
    """Return True if the scheduled daily summary email is due right now."""
    if daily_time is None or not daily_days:
        return False
    if now.weekday() not in daily_days:
        return False
    if now.time() < daily_time:
        return False
    return last_sent_date != now.date().isoformat()


def adjust_delay_for_quiet_hours(
    now: datetime,
    delay_seconds: float,
    quiet_start: dt_time | None,
    quiet_end: dt_time | None,
    *,
    jitter_seconds: int = 0,
) -> float:
    """Ensure polling neither runs now nor wakes up inside [quiet_start, quiet_end)."""
    if quiet_start is None or quiet_end is None:
        return delay_seconds

    candidate = now + timedelta(seconds=delay_seconds)
    if not is_in_quiet_hours(candidate.time(), quiet_start, quiet_end):
        return delay_seconds

    end_today = candidate.replace(
        hour=quiet_end.hour,
        minute=quiet_end.minute,
        second=0,
        microsecond=0,
    )
    if candidate.time() >= quiet_end:
        wake_at = end_today + timedelta(days=1)
    else:
        wake_at = end_today

    if jitter_seconds > 0:
        wake_at += timedelta(seconds=random.randint(0, jitter_seconds))

    return max((wake_at - now).total_seconds(), 0.0)


def _now_in_tz(timezone_name: str) -> datetime:
    try:
        return datetime.now(ZoneInfo(timezone_name))
    except Exception:
        return datetime.now().astimezone()


def _format_dates(dates: tuple[str, ...]) -> str:
    return ", ".join(dates) if dates else "none"


def format_result(result: CheckResult) -> str:
    """Format full availability status (available / upcoming / full) for display."""
    lines = [
        f"[{result.checked_at}] {result.target_label}",
        f"  Months checked: {', '.join(result.months_checked)} ({result.timezone})",
        f"  Available:      {_format_dates(result.available_dates)}",
        f"  Upcoming:       {_format_dates(result.upcoming_dates)}",
        f"  Full:           {_format_dates(result.full_dates)}",
        f"  Earliest slot:  {result.first_slot_start or 'none'}",
        f"  Booking URL:    {result.booking_url}",
    ]
    return "\n".join(lines)


def run_once(
    config: AppConfig,
    client: ClicSanteClient,
    state: StateStore,
    notifier: Notifier | None = None,
    *,
    output: Callable[[str], None] | None = None,
    today: date | None = None,
) -> tuple[list[CheckResult], list[AvailabilityEvent]]:
    """Run one check across all targets and alert only on newly bookable dates."""
    results: list[CheckResult] = []
    events: list[AvailabilityEvent] = []

    for target in config.targets:
        result = check_target(client, target, today=today)
        results.append(result)
        new_dates = state.diff_and_update(
            result.target_key,
            list(result.available_dates),
            result.checked_at,
        )

        if output is not None:
            output(format_result(result))

        if new_dates:
            event = AvailabilityEvent(
                target_label=result.target_label,
                establishment_name=result.establishment_name,
                service_name=result.service_name,
                new_dates=tuple(new_dates),
                all_available_dates=result.available_dates,
                booking_url=result.booking_url,
            )
            events.append(event)
            if notifier is not None:
                notifier.send_availability(event)
                if output is not None:
                    output(f"  -> Alert sent for new bookable date(s): {', '.join(new_dates)}")
        elif output is not None and result.available_dates:
            output("  -> Bookable date(s) already alerted earlier (no duplicate email).")

        state.save()

    return results, events


def run_watch(
    config: AppConfig,
    client: ClicSanteClient,
    state: StateStore,
    notifier: Notifier | None = None,
    *,
    output: Callable[[str], None] = print,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_cycles: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Continuously monitor targets with polite interval, jitter, quiet hours, and backoff."""
    base_interval = max(config.poll_interval_seconds, MIN_POLL_INTERVAL_SECONDS)
    consecutive_errors = 0
    cycles = 0
    get_now = now_fn or (lambda: _now_in_tz(config.timezone))

    quiet_desc = (
        f", quiet={config.quiet_hours_start.strftime('%H:%M')}-"
        f"{config.quiet_hours_end.strftime('%H:%M')} {config.timezone}"
        if config.quiet_hours_start and config.quiet_hours_end
        else ""
    )
    daily_desc = (
        f", daily={config.daily_email_time.strftime('%H:%M')} "
        f"({','.join(str(d) for d in config.daily_email_days)})"
        if config.daily_email_time
        else ""
    )
    output(
        f"Starting Clic Santé monitor for {len(config.targets)} target(s) "
        f"(interval={base_interval}s, jitter=±{config.poll_jitter_seconds}s{quiet_desc}{daily_desc})."
    )

    try:
        while max_cycles is None or cycles < max_cycles:
            now = get_now()
            if (
                config.quiet_hours_start is not None
                and config.quiet_hours_end is not None
                and is_in_quiet_hours(now.time(), config.quiet_hours_start, config.quiet_hours_end)
            ):
                sleep_seconds = adjust_delay_for_quiet_hours(
                    now,
                    0,
                    config.quiet_hours_start,
                    config.quiet_hours_end,
                    jitter_seconds=config.poll_jitter_seconds,
                )
                wake_at = now + timedelta(seconds=sleep_seconds)
                output(
                    f"[{now.isoformat(timespec='seconds')}] Quiet hours active "
                    f"({config.quiet_hours_start.strftime('%H:%M')}-"
                    f"{config.quiet_hours_end.strftime('%H:%M')}). "
                    f"Sleeping until {wake_at.strftime('%Y-%m-%d %H:%M:%S %Z')}."
                )
                sleep_fn(sleep_seconds)
                continue

            cycles += 1
            delay = base_interval
            if config.poll_jitter_seconds > 0:
                delay += random.randint(-config.poll_jitter_seconds, config.poll_jitter_seconds)
            delay = max(delay, MIN_POLL_INTERVAL_SECONDS)

            try:
                results, _ = run_once(config, client, state, notifier, output=output)
                consecutive_errors = 0
                if notifier is not None:
                    check_now = get_now()
                    if should_send_daily_email(
                        check_now,
                        config.daily_email_time,
                        config.daily_email_days,
                        state.get_last_daily_email_date(),
                    ):
                        plain_snapshot = "\n\n".join(format_result(r) for r in results)
                        sent_at = check_now.isoformat(timespec="seconds")
                        notifier.send_daily_summary(results, plain_snapshot, sent_at)
                        state.set_last_daily_email_date(check_now.date().isoformat())
                        state.save()
                        output(f"  -> Daily summary email sent ({check_now.date().isoformat()}).")
            except RateLimitError as exc:
                consecutive_errors += 1
                backoff = min(base_interval * (2**consecutive_errors), 3600)
                delay = max(exc.retry_after or 0, backoff)
                output(f"Rate limited: {exc} Backing off for {delay}s.")
            except ClicSanteApiError as exc:
                consecutive_errors += 1
                delay = min(base_interval * (2**consecutive_errors), 3600)
                output(f"API error: {exc} Retrying in {delay}s.")
            except Exception as exc:
                consecutive_errors += 1
                delay = min(base_interval * (2**consecutive_errors), 3600)
                output(f"Unexpected error: {exc} Retrying in {delay}s.")

            if max_cycles is not None and cycles >= max_cycles:
                break

            after_now = get_now()
            adjusted_delay = adjust_delay_for_quiet_hours(
                after_now,
                delay,
                config.quiet_hours_start,
                config.quiet_hours_end,
                jitter_seconds=config.poll_jitter_seconds,
            )
            if adjusted_delay > delay:
                wake_at = after_now + timedelta(seconds=adjusted_delay)
                output(
                    f"Next check deferred past quiet hours to "
                    f"{wake_at.strftime('%Y-%m-%d %H:%M:%S %Z')} ({int(adjusted_delay)}s)."
                )
            else:
                output(f"Next check in {int(adjusted_delay)}s...")
            sleep_fn(adjusted_delay)
    except KeyboardInterrupt:
        output("Monitor stopped.")
