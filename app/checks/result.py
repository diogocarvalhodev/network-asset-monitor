from dataclasses import dataclass
from enum import StrEnum


class CheckError(StrEnum):
    """Every failure code a check can report. Never carries targets or exception text."""

    INVALID_TARGET = "invalid_target"
    BLOCKED_ADDRESS = "blocked_address"
    DNS_ERROR = "dns_error"
    DNS_TIMEOUT = "dns_timeout"
    TIMEOUT = "timeout"
    CONNECT_ERROR = "connect_error"
    TLS_ERROR = "tls_error"
    HTTP_STATUS = "http_status"
    HTTP_PROTOCOL = "http_protocol"
    PING_FAILED = "ping_failed"
    PING_UNAVAILABLE = "ping_unavailable"


@dataclass(frozen=True)
class CheckOutcome:
    success: bool
    latency_ms: float | None = None
    error: CheckError | None = None
