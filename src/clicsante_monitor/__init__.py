"""Clic Santé appointment availability monitor."""

__version__ = "0.1.0"

from .client import AuthError, ClicSanteApiError, ClicSanteClient, RateLimitError
from .config import AppConfig, SmtpConfig, TargetConfig, load_config, parse_booking_url
from .monitor import CheckResult, check_target, format_result, month_windows, run_once, run_watch
from .notifier import AvailabilityEvent, EmailDeliveryError, EmailNotifier, Notifier
from .state import StateStore

__all__ = [
    "__version__",
    "AppConfig",
    "AuthError",
    "AvailabilityEvent",
    "CheckResult",
    "ClicSanteApiError",
    "ClicSanteClient",
    "EmailNotifier",
    "Notifier",
    "RateLimitError",
    "SmtpConfig",
    "StateStore",
    "TargetConfig",
    "check_target",
    "format_result",
    "load_config",
    "month_windows",
    "parse_booking_url",
    "run_once",
    "run_watch",
]
