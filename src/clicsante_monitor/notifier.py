"""Notification abstractions and formatted SMTP email notifier (plain-text + HTML)."""

from __future__ import annotations

import html
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from typing import Any, Protocol, Sequence
from zoneinfo import ZoneInfo

from .config import SmtpConfig


@dataclass(frozen=True)
class AvailabilityEvent:
    """Payload emitted when new bookable dates appear."""

    target_label: str
    establishment_name: str
    service_name: str
    new_dates: tuple[str, ...]
    all_available_dates: tuple[str, ...]
    booking_url: str


class Notifier(Protocol):
    """Protocol implemented by notification backends."""

    def send_availability(self, event: AvailabilityEvent) -> None:
        """Send an alert for newly bookable dates."""

    def send_test(
        self,
        sample_snapshot: str | None = None,
        results: Sequence[Any] | None = None,
    ) -> None:
        """Send a test notification to confirm configuration."""

    def send_daily_summary(
        self,
        results: Sequence[Any],
        plain_snapshot: str,
        sent_at: str,
    ) -> None:
        """Send a scheduled daily status email across all monitored schedules."""

    def send_startup_summary(
        self,
        results: Sequence[Any],
        plain_snapshot: str,
        sent_at: str,
    ) -> None:
        """Send a startup status email to confirm the monitor is running."""


def _format_local_slot(raw: str | None, timezone_name: str) -> str:
    if not raw:
        return "None"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        tz = ZoneInfo(timezone_name)
        local_dt = dt.astimezone(tz)
        return local_dt.strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        return raw


def _render_badges(dates: Sequence[str], *, bg: str, fg: str, border: str, empty_text: str) -> str:
    if not dates:
        return f'<span style="color:#6b7280;font-size:13px;">{html.escape(empty_text)}</span>'
    pills = [
        (
            f'<span style="display:inline-block;margin:2px 6px 2px 0;padding:3px 8px;'
            f'border-radius:999px;background:{bg};color:{fg};border:1px solid {border};'
            f'font-size:12px;font-weight:600;white-space:nowrap;">{html.escape(d)}</span>'
        )
        for d in dates
    ]
    return "".join(pills)


def _wrap_html_email(title: str, subtitle: str, accent: str, content_html: str, footer: str) -> str:
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:24px 12px;background:#f3f4f6;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Helvetica,Arial,sans-serif;'
        'color:#111827;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
        'style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:12px;'
        'overflow:hidden;border:1px solid #e5e7eb;box-shadow:0 1px 3px rgba(0,0,0,0.06);">'
        f'<tr><td style="background:{accent};padding:20px 24px;color:#ffffff;">'
        f'<div style="font-size:18px;font-weight:700;line-height:1.3;">{html.escape(title)}</div>'
        f'<div style="font-size:13px;opacity:0.92;margin-top:4px;">{html.escape(subtitle)}</div>'
        '</td></tr>'
        f'<tr><td style="padding:20px 24px;">{content_html}</td></tr>'
        '<tr><td style="padding:14px 24px;background:#f9fafb;border-top:1px solid #e5e7eb;'
        f'font-size:12px;color:#6b7280;line-height:1.5;">{html.escape(footer)}</td></tr>'
        '</table></body></html>'
    )


def _build_availability_html(event: AvailabilityEvent) -> str:
    new_pills = _render_badges(
        event.new_dates,
        bg="#dcfce7",
        fg="#166534",
        border="#86efac",
        empty_text="None",
    )
    all_pills = _render_badges(
        event.all_available_dates,
        bg="#eff6ff",
        fg="#1e40af",
        border="#bfdbfe",
        empty_text="None",
    )
    safe_url = html.escape(event.booking_url, quote=True)
    content = (
        f'<div style="font-size:16px;font-weight:700;color:#111827;">'
        f'{html.escape(event.establishment_name or event.target_label)}</div>'
        f'<div style="font-size:14px;color:#374151;margin:4px 0 16px;">'
        f'{html.escape(event.service_name or event.target_label)}</div>'
        '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
        'style="border-collapse:collapse;margin-bottom:18px;">'
        '<tr><td style="padding:8px 0;width:120px;font-size:13px;font-weight:600;color:#374151;'
        'vertical-align:top;">New dates</td>'
        f'<td style="padding:6px 0;">{new_pills}</td></tr>'
        '<tr><td style="padding:8px 0;font-size:13px;font-weight:600;color:#374151;'
        'vertical-align:top;border-top:1px solid #f3f4f6;">All bookable</td>'
        f'<td style="padding:6px 0;border-top:1px solid #f3f4f6;">{all_pills}</td></tr>'
        '</table>'
        f'<a href="{safe_url}" style="display:inline-block;padding:11px 20px;'
        'background:#0f766e;color:#ffffff;text-decoration:none;border-radius:8px;'
        'font-size:14px;font-weight:600;">Open Booking Page &rarr;</a>'
    )
    return _wrap_html_email(
        title="New Clic Santé Slots Available",
        subtitle=f"Earliest new date: {event.new_dates[0]}",
        accent="#0f766e",
        content_html=content,
        footer=(
            "This alert was triggered only for genuinely bookable dates "
            "(not upcoming or full dates)."
        ),
    )


def _build_snapshot_cards_html(results: Sequence[Any]) -> str:
    cards: list[str] = []
    for r in results:
        has_available = bool(r.available_dates)
        badge_bg = "#dcfce7" if has_available else "#f3f4f6"
        badge_fg = "#166534" if has_available else "#4b5563"
        badge_text = "AVAILABLE" if has_available else "NO SLOTS YET"

        avail_html = _render_badges(
            r.available_dates,
            bg="#dcfce7",
            fg="#166534",
            border="#86efac",
            empty_text="None right now",
        )
        upcoming_html = _render_badges(
            r.upcoming_dates,
            bg="#fef3c7",
            fg="#92400e",
            border="#fcd34d",
            empty_text="None",
        )
        full_html = _render_badges(
            r.full_dates,
            bg="#f3f4f6",
            fg="#4b5563",
            border="#e5e7eb",
            empty_text="None",
        )
        full_label = f"Full ({len(r.full_dates)})" if r.full_dates else "Full"
        earliest = _format_local_slot(r.first_slot_start, r.timezone)
        months = ", ".join(r.months_checked)
        safe_url = html.escape(r.booking_url, quote=True)

        cards.append(
            '<div style="border:1px solid #e5e7eb;border-radius:10px;padding:16px;'
            'margin-bottom:14px;background:#ffffff;">'
            '<table role="presentation" cellpadding="0" cellspacing="0" width="100%">'
            '<tr><td style="vertical-align:top;">'
            f'<div style="font-size:15px;font-weight:700;color:#111827;">'
            f'{html.escape(r.establishment_name)}</div>'
            f'<div style="font-size:13px;color:#4b5563;margin-top:2px;">'
            f'{html.escape(r.service_name)}</div>'
            '</td><td style="text-align:right;vertical-align:top;width:118px;">'
            f'<span style="display:inline-block;padding:4px 9px;border-radius:999px;'
            f'background:{badge_bg};color:{badge_fg};font-size:11px;font-weight:700;'
            f'letter-spacing:0.03em;white-space:nowrap;">{badge_text}</span>'
            '</td></tr></table>'
            '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
            'style="border-collapse:collapse;margin-top:12px;">'
            '<tr><td style="padding:6px 0;width:105px;font-size:12px;font-weight:600;'
            'color:#374151;vertical-align:top;">Available</td>'
            f'<td style="padding:4px 0;">{avail_html}</td></tr>'
            '<tr><td style="padding:6px 0;font-size:12px;font-weight:600;color:#374151;'
            'vertical-align:top;border-top:1px solid #f3f4f6;">Upcoming</td>'
            f'<td style="padding:4px 0;border-top:1px solid #f3f4f6;">{upcoming_html}</td></tr>'
            f'<tr><td style="padding:6px 0;font-size:12px;font-weight:600;color:#374151;'
            f'vertical-align:top;border-top:1px solid #f3f4f6;">{full_label}</td>'
            f'<td style="padding:4px 0;border-top:1px solid #f3f4f6;">{full_html}</td></tr>'
            '<tr><td style="padding:6px 0;font-size:12px;font-weight:600;color:#374151;'
            'border-top:1px solid #f3f4f6;">Earliest slot</td>'
            f'<td style="padding:6px 0;font-size:13px;color:#111827;'
            f'border-top:1px solid #f3f4f6;">{html.escape(earliest)}</td></tr>'
            '<tr><td style="padding:6px 0;font-size:12px;font-weight:600;color:#374151;'
            'border-top:1px solid #f3f4f6;">Months</td>'
            f'<td style="padding:6px 0;font-size:12px;color:#6b7280;'
            f'border-top:1px solid #f3f4f6;">{html.escape(months)} ({html.escape(r.timezone)})</td></tr>'
            '</table>'
            '<div style="margin-top:12px;">'
            f'<a href="{safe_url}" style="display:inline-block;padding:8px 14px;'
            'background:#0f766e;color:#ffffff;text-decoration:none;border-radius:7px;'
            'font-size:13px;font-weight:600;">Open Booking Page &rarr;</a>'
            '</div></div>'
        )
    return "".join(cards)


class EmailNotifier:
    """Multipart plain-text + HTML SMTP email notifier using Python stdlib."""

    def __init__(self, config: SmtpConfig, *, timeout: int = 20) -> None:
        self.config = config
        self.timeout = timeout

    def _build_message(self, subject: str, plain_body: str, html_body: str) -> EmailMessage:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.config.email_from
        message["To"] = ", ".join(self.config.email_to)
        message.set_content(plain_body)
        message.add_alternative(html_body, subtype="html")
        return message

    def _send(self, message: EmailMessage) -> None:
        if not self.config.enabled:
            raise RuntimeError(
                "SMTP email is not configured. Set SMTP_HOST, EMAIL_FROM, and EMAIL_TO in .env."
            )
        if self.config.username and not self.config.password:
            raise RuntimeError(
                "SMTP_PASSWORD is empty. Add your SMTP password or App Password in .env "
                "to authenticate outgoing email."
            )

        context = ssl.create_default_context()
        try:
            if self.config.port == 465:
                with smtplib.SMTP_SSL(
                    self.config.host,
                    self.config.port,
                    timeout=self.timeout,
                    context=context,
                ) as smtp:
                    if self.config.username:
                        smtp.login(self.config.username, self.config.password)
                    smtp.send_message(message)
                return

            with smtplib.SMTP(self.config.host, self.config.port, timeout=self.timeout) as smtp:
                smtp.ehlo()
                if self.config.use_tls:
                    smtp.starttls(context=context)
                    smtp.ehlo()
                if self.config.username:
                    smtp.login(self.config.username, self.config.password)
                smtp.send_message(message)
        except (smtplib.SMTPException, OSError) as exc:
            raise RuntimeError(
                f"SMTP error sending email via {self.config.host}:{self.config.port}: {exc}"
            ) from exc

    def send_availability(self, event: AvailabilityEvent) -> None:
        """Send a formatted alert email for newly available dates."""
        first_date = event.new_dates[0]
        subject_name = event.service_name or event.target_label
        subject = f"[Clic Santé] Slots available: {subject_name} ({first_date})"

        plain_lines = [
            "New appointment dates are now bookable on Clic Santé.",
            "",
            f"Target:        {event.target_label}",
            f"Establishment: {event.establishment_name or 'N/A'}",
            f"Service:       {event.service_name or 'N/A'}",
            f"New dates:     {', '.join(event.new_dates)}",
            f"All available: {', '.join(event.all_available_dates)}",
            "",
            f"Book here: {event.booking_url}",
            "",
            "(This alert was sent only for bookable slots, not upcoming/full dates.)",
        ]
        html_body = _build_availability_html(event)
        self._send(self._build_message(subject, "\n".join(plain_lines), html_body))

    def send_test(
        self,
        sample_snapshot: str | None = None,
        results: Sequence[Any] | None = None,
    ) -> None:
        """Send a formatted test email with the current live appointment snapshot."""
        subject = "[Clic Santé] Monitor status & test notification"
        plain_lines = [
            "Your Clic Santé availability monitor email configuration is working.",
            "",
            "During normal monitoring, you will receive an email here only when "
            "genuinely bookable dates appear (not upcoming or full dates).",
        ]
        if sample_snapshot:
            plain_lines.extend(["", "Current appointment snapshot:", "", sample_snapshot])

        if results:
            intro = (
                '<p style="margin:0 0 16px;font-size:14px;color:#374151;line-height:1.5;">'
                "Your email alerts are working. Below is the live status across "
                f"<strong>{len(results)}</strong> monitored schedule(s).</p>"
            )
            content_html = intro + _build_snapshot_cards_html(results)
        elif sample_snapshot:
            content_html = (
                '<p style="margin:0 0 12px;font-size:14px;color:#374151;">'
                "Your email alerts are working. Current snapshot:</p>"
                '<pre style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;'
                f'padding:12px;font-size:12px;overflow-x:auto;">{html.escape(sample_snapshot)}</pre>'
            )
        else:
            content_html = (
                '<p style="margin:0;font-size:14px;color:#374151;">'
                "Your Clic Santé availability monitor email configuration is working.</p>"
            )

        html_body = _wrap_html_email(
            title="Clic Santé Monitor — Test Email",
            subtitle=f"Monitoring {len(results)} schedule(s)" if results else "Configuration check",
            accent="#1e3a5f",
            content_html=content_html,
            footer=(
                "During normal polling, alerts are sent only when genuinely bookable "
                "dates appear (never for upcoming or full dates)."
            ),
        )
        self._send(self._build_message(subject, "\n".join(plain_lines), html_body))

    def _send_summary(
        self,
        *,
        results: Sequence[Any],
        plain_snapshot: str,
        sent_at: str,
        subject_prefix: str,
        heading: str,
        intro_verb: str,
        footer: str,
    ) -> None:
        available_count = sum(1 for r in results if r.available_dates)
        day_label = sent_at[:10]
        if available_count:
            subject = f"[Clic Santé] {subject_prefix} ({day_label}) — {available_count} with slots!"
            accent = "#0f766e"
        else:
            subject = f"[Clic Santé] {subject_prefix} ({day_label}) — No slots yet"
            accent = "#1e3a5f"

        plain_lines = [
            f"{heading} ({sent_at}).",
            "",
            plain_snapshot,
        ]
        intro = (
            '<p style="margin:0 0 16px;font-size:14px;color:#374151;line-height:1.5;">'
            f"{html.escape(intro_verb)} across <strong>{len(results)}</strong> "
            f"monitored schedule(s) at {html.escape(sent_at)}.</p>"
        )
        content_html = intro + _build_snapshot_cards_html(results)
        html_body = _wrap_html_email(
            title=heading,
            subtitle=day_label,
            accent=accent,
            content_html=content_html,
            footer=footer,
        )
        self._send(self._build_message(subject, "\n".join(plain_lines), html_body))

    def send_daily_summary(
        self,
        results: Sequence[Any],
        plain_snapshot: str,
        sent_at: str,
    ) -> None:
        """Send a scheduled daily status email across all monitored schedules."""
        self._send_summary(
            results=results,
            plain_snapshot=plain_snapshot,
            sent_at=sent_at,
            subject_prefix="Daily summary",
            heading="Clic Santé — Daily Summary",
            intro_verb="Scheduled status check",
            footer=(
                "You receive this scheduled summary so you know the monitor is running. "
                "Immediate alerts still fire whenever new bookable dates appear."
            ),
        )

    def send_startup_summary(
        self,
        results: Sequence[Any],
        plain_snapshot: str,
        sent_at: str,
    ) -> None:
        """Send a startup status email identical in format to the daily summary."""
        self._send_summary(
            results=results,
            plain_snapshot=plain_snapshot,
            sent_at=sent_at,
            subject_prefix="Monitor started",
            heading="Clic Santé — Monitor Started",
            intro_verb="Monitor started cleanly; initial status check",
            footer=(
                "Sent once at startup to confirm the monitor and email alerts are working. "
                "Immediate alerts fire whenever new bookable dates appear."
            ),
        )
