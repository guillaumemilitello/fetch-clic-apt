"""Tests for configuration loading, URL parsing, and secret redaction."""

from __future__ import annotations

import json
import sys
from datetime import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from clicsante_monitor.config import (
    ConfigError,
    MIN_POLL_INTERVAL_SECONDS,
    load_config,
    parse_booking_url,
    parse_time_hhmm,
    parse_weekdays,
    redact,
)


def test_parse_booking_url_extracts_ids_and_strips_search_id() -> None:
    url = (
        "https://clients3.clicsante.ca/1234/take-appt"
        "?portalPlace=5678&portalPostalCode=null&lang=fr"
        "&portalServicesUnified=11,22&portalEst=999999"
        "&searchId=00000000-0000-0000-0000-000000000000"
    )
    parsed = parse_booking_url(url)
    assert parsed.establishment_id == 1234
    assert parsed.service_id == 999999
    assert parsed.places == (5678,)
    assert "searchId" not in parsed.clean_url
    assert "portalEst=999999" in parsed.clean_url
    assert "portalPlace=5678" in parsed.clean_url


def test_parse_booking_url_rejects_invalid_inputs() -> None:
    with pytest.raises(ConfigError):
        parse_booking_url("")
    with pytest.raises(ConfigError):
        parse_booking_url("https://example.com/1234/take-appt?portalEst=999")
    with pytest.raises(ConfigError):
        parse_booking_url("https://clients3.clicsante.ca/not-a-number/take-appt?portalEst=999")
    with pytest.raises(ConfigError):
        parse_booking_url("https://clients3.clicsante.ca/1234/take-appt?portalPlace=5678")


def test_load_config_single_target_from_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "CLICSANTE_ESTABLISHMENT_ID=1234",
                "CLICSANTE_SERVICE_ID=999999",
                "CLICSANTE_PLACES=5678,5679",
                "CLICSANTE_TIMEZONE=America/Toronto",
                "CLICSANTE_MONTHS_AHEAD=4",
                "CLICSANTE_AUTH_HEADER=Basic c2VjcmV0",
                "POLL_INTERVAL_SECONDS=600",
                "SMTP_HOST=smtp-mail.outlook.com",
                "SMTP_PORT=587",
                "SMTP_USE_TLS=true",
                "SMTP_USERNAME=sender@outlook.com",
                "SMTP_PASSWORD=super-secret-password",
                "EMAIL_FROM=sender@outlook.com",
                "EMAIL_TO=one@example.com, two@example.com",
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(env_file=env_file, require_min_interval=True, environ={})
    assert len(cfg.targets) == 1
    target = cfg.targets[0]
    assert target.establishment_id == 1234
    assert target.service_id == 999999
    assert target.places == (5678, 5679)
    assert target.months_ahead == 4
    assert target.target_key == "1234:999999:5678,5679"
    assert cfg.smtp.enabled is True
    assert cfg.smtp.email_to == ("one@example.com", "two@example.com")

    # Secrets must not appear in repr output.
    rendered = repr(cfg)
    assert "super-secret-password" not in rendered
    assert "c2VjcmV0" not in rendered
    assert redact("abc") == "<redacted>"
    assert redact("") == "<unset>"


def test_load_config_multi_target_json(tmp_path: Path) -> None:
    targets_file = tmp_path / "targets.local.json"
    targets_file.write_text(
        json.dumps(
            [
                {
                    "label": "Clinic A",
                    "booking_url": "https://clients3.clicsante.ca/1234/take-appt?portalEst=111&portalPlace=22",
                    "months_ahead": 2,
                },
                {
                    "label": "Clinic B",
                    "establishment_id": 5678,
                    "service_id": 222,
                    "places": [33, 44],
                },
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(
        environ={"CLICSANTE_TARGETS_FILE": str(targets_file)},
        require_min_interval=False,
    )
    assert len(cfg.targets) == 2
    assert cfg.targets[0].label == "Clinic A"
    assert cfg.targets[0].months_ahead == 2
    assert cfg.targets[1].places == (33, 44)
    assert cfg.targets[1].months_ahead == 3


def test_load_config_enforces_min_poll_interval_in_watch_mode() -> None:
    with pytest.raises(ConfigError):
        load_config(
            environ={
                "CLICSANTE_ESTABLISHMENT_ID": "1234",
                "CLICSANTE_SERVICE_ID": "999",
                "POLL_INTERVAL_SECONDS": str(MIN_POLL_INTERVAL_SECONDS - 1),
            },
            require_min_interval=True,
        )


def test_parse_quiet_hours_validation() -> None:
    assert parse_time_hhmm("02:00", "QUIET_HOURS_START") == time(2, 0)
    assert parse_time_hhmm("05:00", "QUIET_HOURS_END") == time(5, 0)
    assert parse_time_hhmm("", "QUIET_HOURS_START") is None
    with pytest.raises(ConfigError):
        parse_time_hhmm("25:00", "QUIET_HOURS_START")
    with pytest.raises(ConfigError):
        parse_time_hhmm("2am", "QUIET_HOURS_START")
    with pytest.raises(ConfigError):
        load_config(
            environ={
                "CLICSANTE_ESTABLISHMENT_ID": "1234",
                "CLICSANTE_SERVICE_ID": "999",
                "QUIET_HOURS_START": "02:00",
            },
        )
    cfg = load_config(
        environ={
            "CLICSANTE_ESTABLISHMENT_ID": "1234",
            "CLICSANTE_SERVICE_ID": "999",
            "QUIET_HOURS_START": "02:00",
            "QUIET_HOURS_END": "05:00",
            "POLL_INTERVAL_SECONDS": "1200",
        },
        require_min_interval=True,
    )
    assert cfg.quiet_hours_start == time(2, 0)
    assert cfg.quiet_hours_end == time(5, 0)
    assert cfg.poll_interval_seconds == 1200


def test_parse_weekdays_and_daily_email_config() -> None:
    assert parse_weekdays("mon,tue,wed,thu,fri") == (0, 1, 2, 3, 4)
    assert parse_weekdays("weekdays") == (0, 1, 2, 3, 4)
    assert parse_weekdays("weekends") == (5, 6)
    assert parse_weekdays("all") == (0, 1, 2, 3, 4, 5, 6)
    assert parse_weekdays("") == (0, 1, 2, 3, 4)
    with pytest.raises(ConfigError):
        parse_weekdays("funday")

    cfg = load_config(
        environ={
            "CLICSANTE_ESTABLISHMENT_ID": "1234",
            "CLICSANTE_SERVICE_ID": "999",
            "DAILY_EMAIL_TIME": "19:00",
            "DAILY_EMAIL_DAYS": "mon,wed,fri",
        }
    )
    assert cfg.daily_email_time == time(19, 0)
    assert cfg.daily_email_days == (0, 2, 4)
    assert cfg.send_startup_email is False

    cfg_startup = load_config(
        environ={
            "CLICSANTE_ESTABLISHMENT_ID": "1234",
            "CLICSANTE_SERVICE_ID": "999",
            "SEND_STARTUP_EMAIL": "true",
        }
    )
    assert cfg_startup.send_startup_email is True


def test_parse_multiple_daily_times_and_error_alert_config() -> None:
    cfg = load_config(
        environ={
            "CLICSANTE_ESTABLISHMENT_ID": "1234",
            "CLICSANTE_SERVICE_ID": "999",
            "DAILY_EMAIL_TIME": "19:00, 08:00, 19:00",
            "DAILY_EMAIL_DAYS": "all",
            "ERROR_ALERT_ENABLED": "true",
            "ERROR_ALERT_THRESHOLD": "3",
            "ERROR_ALERT_COOLDOWN_SECONDS": "7200",
            "DAILY_HISTORY_LIMIT": "40",
        }
    )
    assert cfg.daily_email_times == (time(8, 0), time(19, 0))
    assert cfg.daily_email_time == time(8, 0)
    assert cfg.daily_email_days == (0, 1, 2, 3, 4, 5, 6)
    assert cfg.error_alert_enabled is True
    assert cfg.error_alert_threshold == 3
    assert cfg.error_alert_cooldown_seconds == 7200
    assert cfg.daily_history_limit == 40

    with pytest.raises(ConfigError):
        load_config(
            environ={
                "CLICSANTE_ESTABLISHMENT_ID": "1234",
                "CLICSANTE_SERVICE_ID": "999",
                "ERROR_ALERT_THRESHOLD": "0",
            }
        )
    with pytest.raises(ConfigError):
        load_config(
            environ={
                "CLICSANTE_ESTABLISHMENT_ID": "1234",
                "CLICSANTE_SERVICE_ID": "999",
                "ERROR_ALERT_COOLDOWN_SECONDS": "60",
            }
        )


def test_load_config_strips_docker_env_file_quotes() -> None:
    cfg = load_config(
        environ={
            "CLICSANTE_BOOKING_URL": '"https://clients3.clicsante.ca/1234/take-appt?portalEst=999"',
            "SMTP_HOST": "'smtp.gmail.com'",
            "EMAIL_FROM": '"Clic Santé Monitor <sender@example.com>"',
            "EMAIL_TO": '"dest@example.com"',
        }
    )
    assert cfg.targets[0].establishment_id == 1234
    assert cfg.smtp.host == "smtp.gmail.com"
    assert cfg.smtp.email_from == "Clic Santé Monitor <sender@example.com>"
    assert cfg.smtp.email_to == ("dest@example.com",)


def test_target_key_scopes_by_sorted_places() -> None:
    from clicsante_monitor.config import TargetConfig

    no_places = TargetConfig(establishment_id=1234, service_id=999)
    site_a = TargetConfig(establishment_id=1234, service_id=999, places=(20, 10))
    site_a_reordered = TargetConfig(establishment_id=1234, service_id=999, places=(10, 20))
    site_b = TargetConfig(establishment_id=1234, service_id=999, places=(30,))

    assert no_places.target_key == "1234:999"
    assert site_a.target_key == "1234:999:10,20"
    assert site_a.target_key == site_a_reordered.target_key
    assert site_a.target_key != site_b.target_key
