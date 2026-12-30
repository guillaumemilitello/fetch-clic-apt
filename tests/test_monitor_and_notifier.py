"""Tests for API client error handling, monitoring logic, state, and email notifier."""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from clicsante_monitor.client import AuthError, ClicSanteClient, RateLimitError
from clicsante_monitor.config import AppConfig, SmtpConfig, TargetConfig
from clicsante_monitor.monitor import (
    adjust_delay_for_quiet_hours,
    check_target,
    due_daily_email_slot,
    format_result,
    is_in_quiet_hours,
    month_windows,
    run_once,
    run_watch,
    should_send_daily_email,
    should_send_error_alert,
)
from clicsante_monitor.notifier import AvailabilityEvent, EmailNotifier
from clicsante_monitor.state import StateStore


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.content = b"" if payload is None else b"{}"

    def json(self) -> Any:
        return self._payload


class FakeClient(ClicSanteClient):
    def __init__(self, schedules: dict[str, dict[str, list[str]]], first_slot: dict[str, Any] | None = None) -> None:
        super().__init__()
        self._schedules = schedules
        self._first_slot = first_slot

    def get_establishment(self, establishment_id: int) -> dict[str, Any]:
        return {"id": establishment_id, "name": "Example Clinic"}

    def get_places(self, establishment_id: int) -> list[dict[str, Any]]:
        return [{"id": 5678, "name_en": "Main Site"}]

    def get_services(self, establishment_id: int) -> list[dict[str, Any]]:
        return [{"id": 999999, "name_en": "Example Service"}]

    def get_first_availability(
        self,
        establishment_id: int,
        service_id: int,
        places: tuple[int, ...],
        timezone: str,
        *,
        gap_mode: bool = False,
    ) -> dict[str, Any] | None:
        return self._first_slot

    def get_public_schedule(
        self,
        establishment_id: int,
        service_id: int,
        date_start: date,
        date_stop: date,
        timezone: str,
        *,
        gap_mode: bool = False,
    ) -> dict[str, list[str]]:
        return self._schedules.get(
            date_start.isoformat(),
            {
                "availabilities": [],
                "daysComplete": [],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            },
        )


def test_month_windows_crosses_year_boundary() -> None:
    windows = month_windows(date(2026, 12, 29), 3)
    assert windows == [
        (date(2026, 12, 1), date(2027, 1, 1)),
        (date(2027, 1, 1), date(2027, 2, 1)),
        (date(2027, 2, 1), date(2027, 3, 1)),
    ]


def test_upcoming_and_full_displayed_without_sending_alert(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, places=(5678,), months_ahead=2)
    client = FakeClient(
        schedules={
            "2026-12-01": {
                "availabilities": [],
                "daysComplete": ["2026-12-30"],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            },
            "2027-01-01": {
                "availabilities": [],
                "daysComplete": [],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            },
            "2027-02-01": {
                "availabilities": [],
                "daysComplete": [],
                "upcomingAvailabilities": ["2027-02-14"],
                "pastAvailabilities": [],
            },
        },
        first_slot={"start": "2027-02-14T13:00:00+00:00", "place": 5678},
    )
    config = AppConfig(targets=(target,), state_file=tmp_path / "state.json")
    state = StateStore(config.state_file)
    notifier = MagicMock()
    lines: list[str] = []

    results, events = run_once(
        config,
        client,
        state,
        notifier,
        output=lines.append,
        today=date(2026, 12, 29),
    )

    assert len(results) == 1
    assert results[0].available_dates == ()
    assert results[0].upcoming_dates == ("2027-02-14",)
    assert results[0].full_dates == ("2026-12-30",)
    assert results[0].months_checked == ("2026-12", "2027-01", "2027-02")
    assert events == []
    notifier.send_availability.assert_not_called()

    rendered = "\n".join(lines)
    assert "Available:      none" in rendered
    assert "Upcoming:       2027-02-14" in rendered
    assert "Full:           2026-12-30" in rendered


def test_available_dates_trigger_deduplicated_alerts(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, places=(5678,), months_ahead=1)
    config = AppConfig(targets=(target,), state_file=tmp_path / "state.json")
    state = StateStore(config.state_file)
    notifier = MagicMock()

    client1 = FakeClient(
        schedules={
            "2027-01-01": {
                "availabilities": ["2027-01-10"],
                "daysComplete": [],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            }
        }
    )
    _, events1 = run_once(config, client1, state, notifier, today=date(2027, 1, 1))
    assert len(events1) == 1
    assert events1[0].new_dates == ("2027-01-10",)
    assert notifier.send_availability.call_count == 1

    # Same date again -> no duplicate email
    _, events2 = run_once(config, client1, state, notifier, today=date(2027, 1, 1))
    assert events2 == []
    assert notifier.send_availability.call_count == 1

    # A new date appears -> email fires with only the new date in new_dates
    client2 = FakeClient(
        schedules={
            "2027-01-01": {
                "availabilities": ["2027-01-10", "2027-01-12"],
                "daysComplete": [],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            }
        }
    )
    _, events3 = run_once(config, client2, state, notifier, today=date(2027, 1, 1))
    assert len(events3) == 1
    assert events3[0].new_dates == ("2027-01-12",)
    assert events3[0].all_available_dates == ("2027-01-10", "2027-01-12")
    assert notifier.send_availability.call_count == 2


def test_client_error_mapping() -> None:
    session = MagicMock()
    client = ClicSanteClient(session=session)

    session.get.return_value = FakeResponse(401)
    with pytest.raises(AuthError):
        client.get_establishment(1234)

    session.get.return_value = FakeResponse(429, headers={"Retry-After": "120"})
    with pytest.raises(RateLimitError) as exc_info:
        client.get_establishment(1234)
    assert exc_info.value.retry_after == 120


def test_client_omits_filter_params_by_default() -> None:
    session = MagicMock()
    session.get.return_value = FakeResponse(
        200,
        {
            "availabilities": [],
            "daysComplete": ["2027-01-05"],
            "upcomingAvailabilities": [],
            "pastAvailabilities": [],
        },
    )
    client = ClicSanteClient(session=session)
    client.get_public_schedule(1234, 999999, date(2027, 1, 1), date(2027, 2, 1), "America/Toronto")
    params = session.get.call_args.kwargs["params"]
    assert "filter1" not in params
    assert "filter2" not in params
    assert "filter3" not in params

    session.get.return_value = FakeResponse(200, None)
    client.get_first_availability(1234, 999999, (5678,), "America/Toronto")
    first_params = session.get.call_args.kwargs["params"]
    assert "filter1" not in first_params
    assert "filter2" not in first_params
    assert "filter3" not in first_params


def test_client_caches_metadata_with_ttl() -> None:
    now = [100.0]
    session = MagicMock()
    session.get.return_value = FakeResponse(200, {"id": 1234, "name": "Example Clinic"})
    client = ClicSanteClient(
        session=session,
        metadata_ttl_seconds=60.0,
        clock=lambda: now[0],
    )

    first = client.get_establishment(1234)
    now[0] = 159.0
    second = client.get_establishment(1234)
    assert first == second
    assert session.get.call_count == 1

    # After TTL expires, refresh from API
    now[0] = 160.0
    client.get_establishment(1234)
    assert session.get.call_count == 2


def test_email_notifier_starttls_and_ssl() -> None:
    event = AvailabilityEvent(
        target_label="Example Clinic — Example Service",
        establishment_name="Example Clinic",
        service_name="Example Service",
        new_dates=("2027-01-10",),
        all_available_dates=("2027-01-10", "2027-01-12"),
        booking_url="https://clients3.clicsante.ca/1234/take-appt?portalEst=999999",
    )

    smtp_tls = SmtpConfig(
        host="smtp-mail.outlook.com",
        port=587,
        use_tls=True,
        username="sender@outlook.com",
        password="secret",
        email_from="sender@outlook.com",
        email_to=("a@example.com", "b@example.com"),
    )
    with patch("clicsante_monitor.notifier.smtplib.SMTP") as mock_smtp_cls:
        smtp_instance = mock_smtp_cls.return_value.__enter__.return_value
        EmailNotifier(smtp_tls).send_availability(event)
        smtp_instance.starttls.assert_called_once()
        smtp_instance.login.assert_called_once_with("sender@outlook.com", "secret")
        sent_msg = smtp_instance.send_message.call_args.args[0]
        assert "2027-01-10" in sent_msg["Subject"]
        assert sent_msg["To"] == "a@example.com, b@example.com"
        plain_part = sent_msg.get_body(preferencelist=("plain",)).get_content()
        html_part = sent_msg.get_body(preferencelist=("html",)).get_content()
        assert "portalEst=999999" in plain_part
        assert "Open Booking Page" in html_part
        assert "2027-01-12" in html_part

    smtp_ssl = SmtpConfig(
        host="smtp.example.com",
        port=465,
        use_tls=True,
        username="sender@outlook.com",
        password="secret",
        email_from="sender@outlook.com",
        email_to=("a@example.com",),
    )
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    sample_result = check_target(
        FakeClient(
            schedules={
                "2027-01-01": {
                    "availabilities": [],
                    "daysComplete": ["2027-01-06"],
                    "upcomingAvailabilities": ["2027-01-20"],
                    "pastAvailabilities": [],
                }
            },
            first_slot={"start": "2027-01-20T14:00:00+00:00", "place": 5678},
        ),
        target,
        today=date(2027, 1, 1),
    )
    with patch("clicsante_monitor.notifier.smtplib.SMTP_SSL") as mock_ssl_cls:
        ssl_instance = mock_ssl_cls.return_value.__enter__.return_value
        EmailNotifier(smtp_ssl).send_test(
            sample_snapshot=format_result(sample_result),
            results=[sample_result],
        )
        ssl_instance.login.assert_called_once_with("sender@outlook.com", "secret")
        sent_test = ssl_instance.send_message.call_args.args[0]
        plain_test = sent_test.get_body(preferencelist=("plain",)).get_content()
        html_test = sent_test.get_body(preferencelist=("html",)).get_content()
        assert "2027-01-20" in plain_test
        assert "NO SLOTS YET" in html_test
        assert "2027-01-20" in html_test
        assert "2027-01-06" in html_test
        assert "Example Clinic" in html_test


def test_email_notifier_requires_password_when_username_set() -> None:
    smtp_missing_pw = SmtpConfig(
        host="smtp-mail.outlook.com",
        port=587,
        use_tls=True,
        username="sender@outlook.com",
        password="",
        email_from="sender@outlook.com",
        email_to=("dest@example.com",),
    )
    with pytest.raises(RuntimeError, match="SMTP_PASSWORD is empty"):
        EmailNotifier(smtp_missing_pw).send_test()


def test_email_notifier_wraps_network_and_smtp_errors() -> None:
    smtp_cfg = SmtpConfig(
        host="smtp.example.com",
        port=587,
        use_tls=True,
        username="sender@example.com",
        password="secret",
        email_from="sender@example.com",
        email_to=("dest@example.com",),
    )
    with patch("clicsante_monitor.notifier.smtplib.SMTP", side_effect=OSError(-3, "Try again")):
        with pytest.raises(
            RuntimeError,
            match=r"SMTP error sending email via smtp\.example\.com:587",
        ):
            EmailNotifier(smtp_cfg).send_test()


def test_format_result_includes_all_buckets() -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    client = FakeClient(
        schedules={
            "2027-01-01": {
                "availabilities": ["2027-01-05"],
                "daysComplete": ["2027-01-06"],
                "upcomingAvailabilities": ["2027-01-20"],
                "pastAvailabilities": [],
            }
        },
        first_slot={"start": "2027-01-05T14:00:00+00:00", "place": 5678},
    )
    result = check_target(client, target, today=date(2027, 1, 1))
    text = format_result(result)
    assert "Available:      2027-01-05" in text
    assert "Upcoming:       2027-01-20" in text
    assert "Full:           2027-01-06" in text
    assert "Earliest slot:  2027-01-05T14:00:00+00:00" in text


def test_quiet_hours_logic_and_deferral() -> None:
    start, end = time(2, 0), time(5, 0)
    assert is_in_quiet_hours(time(2, 0), start, end) is True
    assert is_in_quiet_hours(time(3, 30), start, end) is True
    assert is_in_quiet_hours(time(4, 59), start, end) is True
    assert is_in_quiet_hours(time(5, 0), start, end) is False
    assert is_in_quiet_hours(time(1, 59), start, end) is False

    # Overnight window crossing midnight
    assert is_in_quiet_hours(time(23, 30), time(23, 0), time(6, 0)) is True
    assert is_in_quiet_hours(time(5, 30), time(23, 0), time(6, 0)) is True
    assert is_in_quiet_hours(time(12, 0), time(23, 0), time(6, 0)) is False

    # At 01:50 with a 20m delay (would land at 02:10), defer until 05:00 (3h10m = 11400s)
    now = datetime(2027, 1, 10, 1, 50, tzinfo=timezone.utc)
    deferred = adjust_delay_for_quiet_hours(now, 1200, start, end, jitter_seconds=0)
    assert deferred == 11400.0

    # At 03:00 inside quiet hours, sleep until 05:00 (2h = 7200s)
    inside = datetime(2027, 1, 10, 3, 0, tzinfo=timezone.utc)
    assert adjust_delay_for_quiet_hours(inside, 0, start, end, jitter_seconds=0) == 7200.0

    # At 10:00 outside quiet hours, delay unchanged
    daytime = datetime(2027, 1, 10, 10, 0, tzinfo=timezone.utc)
    assert adjust_delay_for_quiet_hours(daytime, 1200, start, end, jitter_seconds=0) == 1200


def test_run_watch_skips_fetch_during_quiet_hours(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    config = AppConfig(
        targets=(target,),
        poll_interval_seconds=1200,
        poll_jitter_seconds=0,
        timezone="UTC",
        quiet_hours_start=time(2, 0),
        quiet_hours_end=time(5, 0),
        state_file=tmp_path / "state.json",
    )
    client = MagicMock(spec=ClicSanteClient)
    client.get_establishment.return_value = {"name": "Example Clinic"}
    client.get_places.return_value = [{"id": 5678}]
    client.get_services.return_value = [{"id": 999999, "name_en": "Example Service"}]
    client.get_first_availability.return_value = None
    client.get_public_schedule.return_value = {
        "availabilities": [],
        "daysComplete": [],
        "upcomingAvailabilities": [],
        "pastAvailabilities": [],
    }
    state = StateStore(config.state_file)
    times = iter(
        [
            datetime(2027, 1, 10, 2, 30, tzinfo=timezone.utc),  # inside quiet hours -> sleep
            datetime(2027, 1, 10, 5, 0, tzinfo=timezone.utc),   # outside quiet hours -> fetch
            datetime(2027, 1, 10, 5, 0, tzinfo=timezone.utc),   # timestamp for check history
        ]
    )
    slept: list[float] = []
    logs: list[str] = []

    run_watch(
        config,
        client,
        state,
        output=logs.append,
        sleep_fn=slept.append,
        max_cycles=1,
        now_fn=lambda: next(times),
    )

    assert slept == [9000.0]  # 02:30 -> 05:00
    assert client.get_public_schedule.call_count == 1
    assert any("Quiet hours active" in line for line in logs)


def test_should_send_daily_email_and_state_dedup(tmp_path: Path) -> None:
    weekdays = (0, 1, 2, 3, 4)
    # 2027-01-11 is a Monday, 2027-01-10 is a Sunday
    mon_before = datetime(2027, 1, 11, 18, 59, tzinfo=timezone.utc)
    mon_after = datetime(2027, 1, 11, 19, 5, tzinfo=timezone.utc)
    sun_after = datetime(2027, 1, 10, 19, 5, tzinfo=timezone.utc)

    assert should_send_daily_email(mon_before, time(19, 0), weekdays, None) is False
    assert should_send_daily_email(mon_after, time(19, 0), weekdays, None) is True
    assert should_send_daily_email(mon_after, time(19, 0), weekdays, "2027-01-11") is False
    assert should_send_daily_email(sun_after, time(19, 0), weekdays, None) is False
    assert should_send_daily_email(mon_after, None, weekdays, None) is False

    # Persists across reloads
    state_path = tmp_path / "state.json"
    state = StateStore(state_path)
    state.set_last_daily_email_date("2027-01-11")
    state.save()
    reloaded = StateStore(state_path)
    assert reloaded.get_last_daily_email_date() == "2027-01-11"


def test_run_watch_sends_daily_summary_once(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    config = AppConfig(
        targets=(target,),
        poll_interval_seconds=1200,
        poll_jitter_seconds=0,
        timezone="UTC",
        daily_email_times=(time(19, 0),),
        daily_email_days=(0, 1, 2, 3, 4),
        state_file=tmp_path / "state.json",
    )
    client = MagicMock(spec=ClicSanteClient)
    client.get_establishment.return_value = {"name": "Example Clinic"}
    client.get_places.return_value = [{"id": 5678}]
    client.get_services.return_value = [{"id": 999999, "name_en": "Example Service"}]
    client.get_first_availability.return_value = None
    client.get_public_schedule.return_value = {
        "availabilities": [],
        "daysComplete": [],
        "upcomingAvailabilities": [],
        "pastAvailabilities": [],
    }
    state = StateStore(config.state_file)
    notifier = MagicMock()
    monday_evening = datetime(2027, 1, 11, 19, 5, tzinfo=timezone.utc)

    run_watch(
        config,
        client,
        state,
        notifier,
        output=lambda _: None,
        sleep_fn=lambda _: None,
        max_cycles=2,
        now_fn=lambda: monday_evening,
    )

    assert notifier.send_daily_summary.call_count == 1
    assert state.get_last_daily_email_date() == "2027-01-11"
    assert state.get_sent_daily_slots() == ["2027-01-11@19:00"]


def test_email_notifier_daily_summary_format() -> None:
    smtp_tls = SmtpConfig(
        host="smtp.example.com",
        port=587,
        use_tls=True,
        username="sender@example.com",
        password="secret",
        email_from="sender@example.com",
        email_to=("dest@example.com",),
    )
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    sample_result = check_target(
        FakeClient(
            schedules={
                "2027-01-01": {
                    "availabilities": [],
                    "daysComplete": ["2027-01-06"],
                    "upcomingAvailabilities": ["2027-01-20"],
                    "pastAvailabilities": [],
                }
            }
        ),
        target,
        today=date(2027, 1, 1),
    )
    with patch("clicsante_monitor.notifier.smtplib.SMTP") as mock_smtp_cls:
        smtp_instance = mock_smtp_cls.return_value.__enter__.return_value
        EmailNotifier(smtp_tls).send_daily_summary(
            [sample_result],
            format_result(sample_result),
            "2027-01-11T19:05:00-05:00",
        )
        sent_msg = smtp_instance.send_message.call_args.args[0]
        assert "Daily summary (2027-01-11)" in sent_msg["Subject"]
        html_body = sent_msg.get_body(preferencelist=("html",)).get_content()
        assert "Daily Summary" in html_body
        assert "Full (1)" in html_body


def test_smtp_failure_preserves_alert_for_next_retry(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, places=(5678,), months_ahead=1)
    config = AppConfig(targets=(target,), state_file=tmp_path / "state.json")
    state = StateStore(config.state_file)
    client = FakeClient(
        schedules={
            "2027-01-01": {
                "availabilities": ["2027-01-10"],
                "daysComplete": [],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            }
        }
    )
    notifier = MagicMock()
    notifier.send_availability.side_effect = [RuntimeError("SMTP temporary error"), None]

    with pytest.raises(RuntimeError, match="SMTP temporary error"):
        run_once(config, client, state, notifier, today=date(2027, 1, 1))

    # In-memory state must NOT have recorded 2027-01-10 yet
    assert state.get_last_available_dates(target.target_key) == []

    # Second attempt using the SAME StateStore must retry and deliver the alert
    _, events = run_once(config, client, state, notifier, today=date(2027, 1, 1))
    assert len(events) == 1
    assert events[0].new_dates == ("2027-01-10",)
    assert notifier.send_availability.call_count == 2
    assert state.get_last_available_dates(target.target_key) == ["2027-01-10"]


def test_run_once_continue_on_error_checks_remaining_targets(tmp_path: Path) -> None:
    t1 = TargetConfig(establishment_id=1111, service_id=100, months_ahead=1, label="Clinic 1")
    t2 = TargetConfig(establishment_id=2222, service_id=200, months_ahead=1, label="Clinic 2")
    config = AppConfig(targets=(t1, t2), state_file=tmp_path / "state.json")
    state = StateStore(config.state_file)
    notifier = MagicMock()

    client = MagicMock(spec=ClicSanteClient)
    client.get_establishment.side_effect = [
        RuntimeError("Clinic 1 down"),
        {"name": "Clinic 2"},
    ]
    client.get_places.return_value = [{"id": 5678}]
    client.get_services.return_value = [{"id": 200, "name_en": "Service 2"}]
    client.get_first_availability.return_value = None
    client.get_public_schedule.return_value = {
        "availabilities": ["2027-01-15"],
        "daysComplete": [],
        "upcomingAvailabilities": [],
        "pastAvailabilities": [],
    }

    with pytest.raises(RuntimeError, match="Clinic 1 down"):
        run_once(config, client, state, notifier, today=date(2027, 1, 1), continue_on_error=True)

    # Clinic 2 must still have been checked, alerted, and saved!
    assert notifier.send_availability.call_count == 1
    assert state.get_last_available_dates(t2.target_key) == ["2027-01-15"]


def test_quiet_hours_dst_transitions_america_toronto() -> None:
    tz = ZoneInfo("America/Toronto")
    start, end = time(2, 0), time(5, 0)

    # Spring forward (2027-03-14: 02:00 EST jumps to 03:00 EDT).
    # At 01:50 EST, waking at 05:00 EDT is 2h10m (7800s) of real elapsed time.
    spring_now = datetime(2027, 3, 14, 1, 50, tzinfo=tz)
    spring_delay = adjust_delay_for_quiet_hours(spring_now, 1200, start, end, jitter_seconds=0)
    assert spring_delay == 7800.0

    # Fall back (2027-11-07: 02:00 EDT repeats as 01:00 EST).
    # At 01:50 EST (fold=1), waking at 05:00 EST is 3h10m (11400s);
    # at 01:50 EDT (fold=0), +20m lands at 01:10 EST (still outside 02:00-05:00) -> unchanged 1200s!
    fall_fold0 = datetime(2027, 11, 7, 1, 50, tzinfo=tz, fold=0)
    assert adjust_delay_for_quiet_hours(fall_fold0, 1200, start, end, jitter_seconds=0) == 1200
    fall_fold1 = datetime(2027, 11, 7, 1, 50, tzinfo=tz, fold=1)
    assert adjust_delay_for_quiet_hours(fall_fold1, 1200, start, end, jitter_seconds=0) == 11400.0


def test_cli_test_notify_handles_bad_smtp_port_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import check_availabilities

    bad_env = tmp_path / ".env"
    bad_env.write_text("SMTP_PORT=not-a-number\n", encoding="utf-8")
    code = check_availabilities.main(["--env-file", str(bad_env), "--test-notify"])
    assert code == 2
    assert "Configuration error" in capsys.readouterr().err


def test_run_watch_sends_startup_email_once_and_avoids_daily_duplicate(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    client = MagicMock(spec=ClicSanteClient)
    client.get_establishment.return_value = {"name": "Example Clinic"}
    client.get_places.return_value = [{"id": 5678}]
    client.get_services.return_value = [{"id": 999999, "name_en": "Example Service"}]
    client.get_first_availability.return_value = None
    client.get_public_schedule.return_value = {
        "availabilities": [],
        "daysComplete": [],
        "upcomingAvailabilities": [],
        "pastAvailabilities": [],
    }

    # Case 1: Startup before 19:00 sends startup summary once across 2 cycles
    cfg_morning = AppConfig(
        targets=(target,),
        poll_interval_seconds=1200,
        poll_jitter_seconds=0,
        timezone="UTC",
        daily_email_times=(time(19, 0),),
        daily_email_days=(0, 1, 2, 3, 4),
        send_startup_email=True,
        state_file=tmp_path / "state1.json",
    )
    notifier1 = MagicMock()
    monday_morning = datetime(2027, 1, 11, 10, 0, tzinfo=timezone.utc)
    run_watch(
        cfg_morning,
        client,
        StateStore(cfg_morning.state_file),
        notifier1,
        output=lambda _: None,
        sleep_fn=lambda _: None,
        max_cycles=2,
        now_fn=lambda: monday_morning,
    )
    assert notifier1.send_startup_summary.call_count == 1
    assert notifier1.send_daily_summary.call_count == 0

    # Case 2: Startup after 19:00 on a weekday sends daily summary only (no duplicate startup email)
    cfg_evening = AppConfig(
        targets=(target,),
        poll_interval_seconds=1200,
        poll_jitter_seconds=0,
        timezone="UTC",
        daily_email_times=(time(19, 0),),
        daily_email_days=(0, 1, 2, 3, 4),
        send_startup_email=True,
        state_file=tmp_path / "state2.json",
    )
    notifier2 = MagicMock()
    monday_evening = datetime(2027, 1, 11, 19, 5, tzinfo=timezone.utc)
    run_watch(
        cfg_evening,
        client,
        StateStore(cfg_evening.state_file),
        notifier2,
        output=lambda _: None,
        sleep_fn=lambda _: None,
        max_cycles=2,
        now_fn=lambda: monday_evening,
    )
    assert notifier2.send_daily_summary.call_count == 1
    assert notifier2.send_startup_summary.call_count == 0


def test_email_notifier_startup_summary_format() -> None:
    smtp_tls = SmtpConfig(
        host="smtp.example.com",
        port=587,
        use_tls=True,
        username="sender@example.com",
        password="secret",
        email_from="sender@example.com",
        email_to=("dest@example.com",),
    )
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    sample_result = check_target(
        FakeClient(
            schedules={
                "2027-01-01": {
                    "availabilities": [],
                    "daysComplete": ["2027-01-06"],
                    "upcomingAvailabilities": ["2027-01-20"],
                    "pastAvailabilities": [],
                }
            }
        ),
        target,
        today=date(2027, 1, 1),
    )
    with patch("clicsante_monitor.notifier.smtplib.SMTP") as mock_smtp_cls:
        smtp_instance = mock_smtp_cls.return_value.__enter__.return_value
        EmailNotifier(smtp_tls).send_startup_summary(
            [sample_result],
            format_result(sample_result),
            "2027-01-11T10:00:00-05:00",
        )
        sent_msg = smtp_instance.send_message.call_args.args[0]
        assert "Monitor started (2027-01-11)" in sent_msg["Subject"]
        html_body = sent_msg.get_body(preferencelist=("html",)).get_content()
        assert "Monitor Started" in html_body
        assert "Full (1)" in html_body


def test_due_daily_email_slot_supports_multiple_times() -> None:
    times = (time(8, 0), time(19, 0))
    weekdays = (0, 1, 2, 3, 4)
    mon_0759 = datetime(2027, 1, 11, 7, 59, tzinfo=timezone.utc)
    mon_0805 = datetime(2027, 1, 11, 8, 5, tzinfo=timezone.utc)
    mon_1905 = datetime(2027, 1, 11, 19, 5, tzinfo=timezone.utc)

    assert due_daily_email_slot(mon_0759, times, weekdays, []) is None
    assert due_daily_email_slot(mon_0805, times, weekdays, []) == "2027-01-11@08:00"
    assert due_daily_email_slot(mon_0805, times, weekdays, ["2027-01-11@08:00"]) is None
    assert due_daily_email_slot(mon_1905, times, weekdays, ["2027-01-11@08:00"]) == "2027-01-11@19:00"
    assert due_daily_email_slot(mon_1905, times, weekdays, ["2027-01-11@19:00"]) is None


def test_error_alert_threshold_block_cooldown_and_recovery(tmp_path: Path) -> None:
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    config = AppConfig(
        targets=(target,),
        poll_interval_seconds=1200,
        poll_jitter_seconds=0,
        timezone="UTC",
        error_alert_enabled=True,
        error_alert_threshold=2,
        error_alert_cooldown_seconds=14400,
        state_file=tmp_path / "state.json",
    )
    state = StateStore(config.state_file)
    notifier = MagicMock()

    # Immediate on 403, respects cooldown
    t0 = datetime(2027, 1, 11, 10, 0, tzinfo=timezone.utc)
    assert should_send_error_alert(
        t0,
        consecutive_errors=1,
        status_code=403,
        threshold=2,
        cooldown_seconds=14400,
        last_alert_at_iso=None,
    ) is True
    assert should_send_error_alert(
        t0,
        consecutive_errors=1,
        status_code=500,
        threshold=2,
        cooldown_seconds=14400,
        last_alert_at_iso=None,
    ) is False
    assert should_send_error_alert(
        datetime(2027, 1, 11, 11, 0, tzinfo=timezone.utc),
        consecutive_errors=3,
        status_code=403,
        threshold=2,
        cooldown_seconds=14400,
        last_alert_at_iso=t0.isoformat(timespec="seconds"),
    ) is False

    # End-to-end watch: 403 triggers error alert, then success triggers recovery alert
    client = MagicMock(spec=ClicSanteClient)
    client.get_establishment.side_effect = [
        AuthError("Forbidden", status_code=403),
        {"name": "Example Clinic"},
    ]
    client.get_places.return_value = [{"id": 5678}]
    client.get_services.return_value = [{"id": 999999, "name_en": "Example Service"}]
    client.get_first_availability.return_value = None
    client.get_public_schedule.return_value = {
        "availabilities": [],
        "daysComplete": [],
        "upcomingAvailabilities": [],
        "pastAvailabilities": [],
    }
    now_vals = iter(
        [
            datetime(2027, 1, 11, 10, 0, tzinfo=timezone.utc),
            datetime(2027, 1, 11, 10, 0, tzinfo=timezone.utc),
            datetime(2027, 1, 11, 10, 1, tzinfo=timezone.utc),
            datetime(2027, 1, 11, 10, 40, tzinfo=timezone.utc),
            datetime(2027, 1, 11, 10, 40, tzinfo=timezone.utc),
        ]
    )
    run_watch(
        config,
        client,
        state,
        notifier,
        output=lambda _: None,
        sleep_fn=lambda _: None,
        max_cycles=2,
        now_fn=lambda: next(now_vals),
    )

    assert notifier.send_error_alert.call_count == 1
    assert notifier.send_recovery_alert.call_count == 1
    history = state.get_check_history()
    assert len(history) == 2
    assert history[0]["ok"] is False
    assert history[1]["ok"] is True


def test_daily_summary_includes_check_history_table() -> None:
    smtp_cfg = SmtpConfig(
        host="smtp.example.com",
        port=587,
        use_tls=True,
        username="sender@example.com",
        password="secret",
        email_from="sender@example.com",
        email_to=("dest@example.com",),
    )
    target = TargetConfig(establishment_id=1234, service_id=999999, months_ahead=1)
    sample_result = check_target(
        FakeClient(schedules={}),
        target,
        today=date(2027, 1, 11),
    )
    history = [
        {"at": "2027-01-11T09:00:00-05:00", "ok": True, "avail": 0, "upc": 1, "full": 5},
        {"at": "2027-01-11T09:20:00-05:00", "ok": False, "avail": 0, "upc": 0, "full": 0, "err": "HTTP 429"},
    ]
    with patch("clicsante_monitor.notifier.smtplib.SMTP") as mock_smtp_cls:
        smtp_instance = mock_smtp_cls.return_value.__enter__.return_value
        EmailNotifier(smtp_cfg).send_daily_summary(
            [sample_result],
            format_result(sample_result),
            "2027-01-11T19:00:00-05:00",
            history=history,
        )
        sent_msg = smtp_instance.send_message.call_args.args[0]
        plain_body = sent_msg.get_body(preferencelist=("plain",)).get_content()
        html_body = sent_msg.get_body(preferencelist=("html",)).get_content()
        assert "1/2 OK, 1 failed" in plain_body
        assert "HTTP 429" in plain_body
        assert "Monitor health: 1/2 checks OK" in html_body
        assert "HTTP 429" in html_body
