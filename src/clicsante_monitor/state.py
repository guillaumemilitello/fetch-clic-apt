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

    def get_last_daily_email_date(self) -> str | None:
        """Return the ISO date (YYYY-MM-DD) when the last daily summary was sent."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            return None
        value = meta.get("last_daily_email_date")
        return str(value) if value else None

    def set_last_daily_email_date(self, day_iso: str) -> None:
        """Record the ISO date (YYYY-MM-DD) when a daily summary was sent."""
        meta = self._data.get("__meta__")
        if not isinstance(meta, dict):
            meta = {}
            self._data["__meta__"] = meta
        meta["last_daily_email_date"] = day_iso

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
