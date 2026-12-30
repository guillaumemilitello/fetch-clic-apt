"""Local JSON state persistence for alert deduplication."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class StateStore:
    """Tracks previously seen bookable dates per target so alerts do not repeat."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        """Load state from disk if present."""
        if not self.path.exists():
            self._data = {}
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._data = {}
            return
        self._data = loaded if isinstance(loaded, dict) else {}

    def get_last_available_dates(self, target_key: str) -> list[str]:
        """Return the last recorded bookable dates for a target key."""
        entry = self._data.get(target_key)
        if not isinstance(entry, dict):
            return []
        raw = entry.get("last_available_dates")
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw]

    def get_new_available_dates(self, target_key: str, available_dates: list[str]) -> list[str]:
        """Return newly discovered bookable dates without mutating state."""
        previous = set(self.get_last_available_dates(target_key))
        current_sorted = sorted(set(available_dates))
        return [d for d in current_sorted if d not in previous]

    def record_available_dates(
        self,
        target_key: str,
        available_dates: list[str],
        checked_at: str,
    ) -> None:
        """Record the latest seen bookable dates in memory for a target key."""
        self._data[target_key] = {
            "last_available_dates": sorted(set(available_dates)),
            "last_checked_at": checked_at,
        }

    def diff_and_update(
        self,
        target_key: str,
        available_dates: list[str],
        checked_at: str,
    ) -> list[str]:
        """Return newly discovered bookable dates and update in-memory state."""
        new_dates = self.get_new_available_dates(target_key, available_dates)
        self.record_available_dates(target_key, available_dates, checked_at)
        return new_dates

    def _get_meta(self) -> dict[str, Any]:
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            meta = {}
            self._data["__meta__"] = meta
        return meta

    def get_last_daily_email_date(self) -> str | None:
        """Return the ISO date (YYYY-MM-DD) when the last daily summary was sent."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            return None
        value = meta.get("last_daily_email_date")
        return str(value) if value else None

    def set_last_daily_email_date(self, day_iso: str) -> None:
        """Record the ISO date (YYYY-MM-DD) when a daily summary was sent."""
        self._get_meta()["last_daily_email_date"] = day_iso

    def get_sent_daily_slots(self) -> list[str]:
        """Return recently sent daily slot keys (e.g. '2026-12-30@19:00')."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            return []
        raw = meta.get("sent_daily_slots")
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw]

    def record_daily_slot(self, slot_key: str, sent_at: str, max_slots: int = 14) -> None:
        """Record a sent daily summary slot and timestamp."""
        meta = self._get_meta()
        slots = [s for s in self.get_sent_daily_slots() if s != slot_key]
        slots.append(slot_key)
        meta["sent_daily_slots"] = slots[-max_slots:]
        meta["last_daily_email_date"] = sent_at[:10]
        meta["last_daily_summary_at"] = sent_at

    def get_last_daily_summary_at(self) -> str | None:
        """Return the ISO timestamp when the last daily summary email was sent."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            return None
        value = meta.get("last_daily_summary_at")
        return str(value) if value else None

    def record_check(
        self,
        *,
        checked_at: str,
        ok: bool,
        targets_ok: int,
        targets_failed: int,
        available_count: int = 0,
        upcoming_count: int = 0,
        full_count: int = 0,
        error: str | None = None,
        max_entries: int = 150,
    ) -> None:
        """Append a compact poll-cycle entry to the rolling check history."""
        meta = self._get_meta()
        raw = meta.get("check_history")
        history: list[dict[str, Any]] = list(raw) if isinstance(raw, list) else []
        entry: dict[str, Any] = {
            "at": checked_at,
            "ok": ok,
            "t_ok": targets_ok,
            "t_err": targets_failed,
            "avail": available_count,
            "upc": upcoming_count,
            "full": full_count,
        }
        if error:
            entry["err"] = error[:240]
        history.append(entry)
        meta["check_history"] = history[-max_entries:]

    def get_check_history(self, since_iso: str | None = None) -> list[dict[str, Any]]:
        """Return recorded check history entries, optionally filtered strictly after since_iso."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            return []
        raw = meta.get("check_history")
        if not isinstance(raw, list):
            return []
        entries = [item for item in raw if isinstance(item, dict)]
        if not since_iso:
            return entries
        return [e for e in entries if str(e.get("at") or "") > since_iso]

    def get_error_alert_state(self) -> tuple[bool, str | None, int]:
        """Return (in_error_state, last_error_alert_at_iso, error_alert_count)."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            return False, None, 0
        in_error = bool(meta.get("in_error_state", False))
        last_at = meta.get("last_error_alert_at")
        count = int(meta.get("error_alert_count") or 0)
        return in_error, (str(last_at) if last_at else None), count

    def record_error_alert_sent(self, sent_at: str) -> None:
        """Persist that an error alert email was sent."""
        meta = self._get_meta()
        meta["in_error_state"] = True
        meta["last_error_alert_at"] = sent_at
        meta["error_alert_count"] = int(meta.get("error_alert_count") or 0) + 1

    def clear_error_alert_state(self) -> None:
        """Clear persisted error alert state after recovery."""
        meta = self._get_meta()
        meta["in_error_state"] = False
        meta["last_error_alert_at"] = None
        meta["error_alert_count"] = 0

    def save(self) -> None:
        """Atomically persist state to disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def reset(self) -> None:
        """Clear in-memory state and remove the state file if it exists."""
        self._data = {}
        if self.path.exists():
            self.path.unlink()
