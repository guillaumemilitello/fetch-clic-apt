"""HTTP client for the Clic Santé v3 public scheduling API."""

from __future__ import annotations

from datetime import date
from typing import Any

import requests

DEFAULT_BASE_URL = "https://api3.clicsante.ca/v3"
DEFAULT_ORIGIN = "https://clients3.clicsante.ca"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class ClicSanteApiError(RuntimeError):
    """Base exception for Clic Santé API errors."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AuthError(ClicSanteApiError):
    """Raised on HTTP 401/403 responses from api3.clicsante.ca."""


class RateLimitError(ClicSanteApiError):
    """Raised on HTTP 429 responses from api3.clicsante.ca."""

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message, status_code=429)
        self.retry_after = retry_after


def _parse_retry_after(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value > 0 else None


class ClicSanteClient:
    """Read-only client for public Clic Santé establishment and schedule endpoints."""

    def __init__(
        self,
        *,
        auth_header: str = "",
        product_header: str = "clicsante",
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = 20,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Origin": DEFAULT_ORIGIN,
                "Referer": f"{DEFAULT_ORIGIN}/",
                "User-Agent": DEFAULT_USER_AGENT,
            }
        )
        if product_header:
            self.session.headers["product"] = product_header
        if auth_header:
            self.session.headers["Authorization"] = auth_header

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ClicSanteApiError(f"Network error calling {path}: {exc}") from exc

        if response.status_code in {401, 403}:
            raise AuthError(
                f"API returned HTTP {response.status_code} for {path}. "
                "Verify CLICSANTE_AUTH_HEADER in your local .env file.",
                status_code=response.status_code,
            )
        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            raise RateLimitError(
                f"API rate-limited request to {path} (HTTP 429).",
                retry_after=retry_after,
            )
        if response.status_code >= 400:
            raise ClicSanteApiError(
                f"API returned HTTP {response.status_code} for {path}.",
                status_code=response.status_code,
            )

        if response.status_code == 204 or not response.content.strip():
            return None

        try:
            return response.json()
        except ValueError as exc:
            raise ClicSanteApiError(f"Invalid JSON response from {path}.") from exc

    def get_establishment(self, establishment_id: int) -> dict[str, Any]:
        """Fetch establishment metadata and settings."""
        data = self._get_json(
            f"establishments/{establishment_id}",
            params={"settings": "true"},
        )
        return data if isinstance(data, dict) else {}

    def get_places(self, establishment_id: int) -> list[dict[str, Any]]:
        """Fetch all places associated with an establishment."""
        data = self._get_json(f"establishments/{establishment_id}/places")
        return data if isinstance(data, list) else []

    def get_services(self, establishment_id: int) -> list[dict[str, Any]]:
        """Fetch all services offered by an establishment."""
        data = self._get_json(
            f"establishments/{establishment_id}/services",
            params={"settings": "true"},
        )
        return data if isinstance(data, list) else []

    def get_first_availability(
        self,
        establishment_id: int,
        service_id: int,
        places: tuple[int, ...],
        timezone: str,
        *,
        gap_mode: bool = False,
    ) -> dict[str, Any] | None:
        """Fetch the earliest configured availability slot (may be upcoming)."""
        params = {
            "service": str(service_id),
            "timezone": timezone,
            "gapMode": "true" if gap_mode else "false",
        }
        if places:
            params["places"] = ",".join(str(p) for p in places)
        data = self._get_json(
            f"establishments/{establishment_id}/availabilities/first",
            params=params,
        )
        return data if isinstance(data, dict) else None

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
        """Fetch public schedule buckets for a half-open [date_start, date_stop) range."""
        params = {
            "dateStart": date_start.isoformat(),
            "dateStop": date_stop.isoformat(),
            "service": str(service_id),
            "timezone": timezone,
            "gapMode": "true" if gap_mode else "false",
        }
        data = self._get_json(
            f"establishments/{establishment_id}/schedules/public",
            params=params,
        )
        if not isinstance(data, dict):
            return {
                "availabilities": [],
                "daysComplete": [],
                "upcomingAvailabilities": [],
                "pastAvailabilities": [],
            }
        return {
            "availabilities": list(data.get("availabilities") or []),
            "daysComplete": list(data.get("daysComplete") or []),
            "upcomingAvailabilities": list(data.get("upcomingAvailabilities") or []),
            "pastAvailabilities": list(data.get("pastAvailabilities") or []),
        }
