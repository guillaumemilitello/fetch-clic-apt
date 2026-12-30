"""HTTP client for the Clic Santé v3 public scheduling API."""

from __future__ import annotations

import time
from datetime import date
from typing import Any, Callable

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


DEFAULT_METADATA_TTL_SECONDS = 21600.0  # 6 hours


class ClicSanteClient:
    """Read-only client for public Clic Santé establishment and schedule endpoints."""

    def __init__(
        self,
        *,
        auth_header: str = "",
        product_header: str = "clicsante",
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = 20,
        metadata_ttl_seconds: float = DEFAULT_METADATA_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.metadata_ttl_seconds = metadata_ttl_seconds
        self._clock = clock
        self._metadata_cache: dict[tuple[str, int], tuple[float, Any]] = {}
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

    def _get_cached_metadata(
        self,
        kind: str,
        establishment_id: int,
        loader: Callable[[], Any],
    ) -> Any:
        key = (kind, establishment_id)
        now = self._clock()
        if self.metadata_ttl_seconds > 0:
            cached = self._metadata_cache.get(key)
            if cached is not None and (now - cached[0]) < self.metadata_ttl_seconds:
                return cached[1]
        value = loader()
        if self.metadata_ttl_seconds > 0:
            self._metadata_cache[key] = (now, value)
        return value

    def get_establishment(self, establishment_id: int) -> dict[str, Any]:
        """Fetch establishment metadata and settings (cached in memory)."""
        return self._get_cached_metadata(
            "establishment",
            establishment_id,
            lambda: (
                data
                if isinstance(
                    (
                        data := self._get_json(
                            f"establishments/{establishment_id}",
                            params={"settings": "true"},
                        )
                    ),
                    dict,
                )
                else {}
            ),
        )

    def get_places(self, establishment_id: int) -> list[dict[str, Any]]:
        """Fetch all places associated with an establishment (cached in memory)."""
        return self._get_cached_metadata(
            "places",
            establishment_id,
            lambda: (
                data
                if isinstance(
                    (data := self._get_json(f"establishments/{establishment_id}/places")),
                    list,
                )
                else []
            ),
        )

    def get_services(self, establishment_id: int) -> list[dict[str, Any]]:
        """Fetch all services offered by an establishment (cached in memory)."""
        return self._get_cached_metadata(
            "services",
            establishment_id,
            lambda: (
                data
                if isinstance(
                    (
                        data := self._get_json(
                            f"establishments/{establishment_id}/services",
                            params={"settings": "true"},
                        )
                    ),
                    list,
                )
                else []
            ),
        )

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
