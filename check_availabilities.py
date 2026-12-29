#!/usr/bin/env python3
"""CLI entry point for monitoring Clic Santé appointment availabilities."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from clicsante_monitor.client import ClicSanteApiError, ClicSanteClient
from clicsante_monitor.config import (
    ConfigError,
    SmtpConfig,
    _clean_env_str,
    _merge_env,
    _parse_bool,
    _parse_email_list,
    _parse_int,
    load_config,
)
from clicsante_monitor.monitor import check_target, format_result, run_once, run_watch
from clicsante_monitor.notifier import EmailNotifier
from clicsante_monitor.state import StateStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch Clic Santé appointment availabilities and email alerts on bookable slots."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        default=False,
        help="Run a single check and exit (default).",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        default=False,
        help="Continuously poll on a polite interval (minimum 300s).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="Path to .env file (default: .env).",
    )
    parser.add_argument(
        "--url",
        type=str,
        default=None,
        help="Ad-hoc Clic Santé booking URL for a one-off check (overrides .env target).",
    )
    parser.add_argument(
        "--months",
        type=int,
        default=None,
        help="Override CLICSANTE_MONTHS_AHEAD.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print structured JSON output (for --once mode).",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        default=False,
        help="Disable SMTP email alerts for this run.",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        default=False,
        help="Send a test email (with live appointment snapshot if configured) and exit.",
    )
    parser.add_argument(
        "--reset-state",
        action="store_true",
        default=False,
        help="Clear saved deduplication state before running.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.test_notify:
        sample_snapshot: str | None = None
        results = None
        try:
            config = load_config(
                env_file=args.env_file,
                url_override=args.url,
                months_override=args.months,
                require_min_interval=False,
            )
        except ConfigError:
            try:
                values = _merge_env(args.env_file, os.environ)
                smtp = SmtpConfig(
                    host=_clean_env_str(values.get("SMTP_HOST")),
                    port=_parse_int(values.get("SMTP_PORT"), "SMTP_PORT", 587),
                    use_tls=_parse_bool(values.get("SMTP_USE_TLS"), default=True),
                    username=_clean_env_str(values.get("SMTP_USERNAME")),
                    password=values.get("SMTP_PASSWORD") or "",
                    email_from=_clean_env_str(values.get("EMAIL_FROM")),
                    email_to=_parse_email_list(values.get("EMAIL_TO")),
                )
            except ConfigError as smtp_exc:
                print(f"Configuration error: {smtp_exc}", file=sys.stderr)
                return 2
            notifier = EmailNotifier(smtp)
        else:
            notifier = EmailNotifier(config.smtp)
            client = ClicSanteClient(
                auth_header=config.auth_header,
                product_header=config.product_header,
            )
            try:
                results = [check_target(client, target) for target in config.targets]
                sample_snapshot = "\n\n".join(format_result(r) for r in results)
            except ClicSanteApiError as exc:
                print(
                    f"Warning: could not fetch live snapshot for test email: {exc}",
                    file=sys.stderr,
                )

        try:
            notifier.send_test(sample_snapshot=sample_snapshot, results=results)
        except Exception as exc:
            print(f"Failed to send test email: {exc}", file=sys.stderr)
            if sample_snapshot:
                print("\nPreview of notification details that would be sent:\n")
                print(sample_snapshot)
            return 2
        print("Test email sent successfully.")
        if sample_snapshot:
            print("\nIncluded snapshot:\n")
            print(sample_snapshot)
        return 0

    try:
        config = load_config(
            env_file=args.env_file,
            url_override=args.url,
            months_override=args.months,
            require_min_interval=args.watch,
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    state = StateStore(config.state_file)
    if args.reset_state:
        state.reset()

    client = ClicSanteClient(
        auth_header=config.auth_header,
        product_header=config.product_header,
    )
    notifier = None if args.no_email or not config.smtp.enabled else EmailNotifier(config.smtp)

    if args.watch:
        run_watch(config, client, state, notifier, output=print)
        return 0

    try:
        results, _ = run_once(
            config,
            client,
            state,
            notifier,
            output=None if args.json else print,
        )
    except ClicSanteApiError as exc:
        print(f"API error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
