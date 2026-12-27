"""Retry logic module for handling transient and recoverable errors.

This module provides intelligent error categorization and retry strategies
for import operations, distinguishing between:
- Transient errors: Temporary issues that may succeed on retry
- Permanent errors: Structural issues that will never succeed
- Recoverable errors: Issues that can be resolved with alternative actions
"""

import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

from ..logging_config import log

T = TypeVar("T")


class ErrorCategory(Enum):
    """Categories of errors for retry decision making."""

    TRANSIENT = "transient"  # May succeed on retry
    PERMANENT = "permanent"  # Will never succeed
    RECOVERABLE = "recoverable"  # Can be handled with alternative action


@dataclass
class RetryConfig:
    """Configuration for retry behavior."""

    max_retries: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    exponential_base: float = 2.0
    jitter: bool = True


@dataclass
class RetryStats:
    """Statistics about retry operations."""

    total_attempts: int = 0
    successful_retries: int = 0
    failed_retries: int = 0
    transient_errors: int = 0
    permanent_errors: int = 0
    recoverable_errors: int = 0
    total_retry_delay: float = 0.0
    error_counts: dict[str, int] = field(default_factory=dict)

    def record_error(self, category: ErrorCategory, error_type: str) -> None:
        """Record an error occurrence."""
        if category == ErrorCategory.TRANSIENT:
            self.transient_errors += 1
        elif category == ErrorCategory.PERMANENT:
            self.permanent_errors += 1
        elif category == ErrorCategory.RECOVERABLE:
            self.recoverable_errors += 1

        self.error_counts[error_type] = self.error_counts.get(error_type, 0) + 1


# Error patterns for categorization
TRANSIENT_ERROR_PATTERNS = [
    # Network/connection issues
    "timeout",
    "timed out",
    "read timeout",
    "connection refused",
    "connection reset",
    "connection closed",
    "network unreachable",
    "name resolution failed",
    "broken pipe",
    "connection aborted",
    "remotedisconnected",
    "connectionerror",
    # Server overload. The bare gateway status codes (502/503/504) are matched
    # by ``_HTTP_OVERLOAD_RE`` below, not as substrings: a substring "503" also
    # lives inside ids and amounts ("account 150300"), which misread a permanent
    # data error as a transient and triggered a chunk-halving retry storm.
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "server busy",
    "too many requests",
    "too many clients",
    "rate limit",
    # Server crash / empty response (common with single worker)
    "jsondecode",
    "json decode",
    "expecting value",  # JSONDecodeError message
    "empty response",
    "incomplete read",
    "response ended prematurely",
    "eof occurred",
    "unexpected eof",
    # Database contention
    "could not serialize access",
    "concurrent update",
    "deadlock",
    "lock wait timeout",
    "database is locked",
    # Resource exhaustion
    "connection pool",
    "too many connections",
    "poolerror",
    "out of memory",
    "memoryerror",
    "memory error",
    # Odoo/server transient
    "bus.bus",
    "cursor already closed",
    "transaction aborted",
    "server closed connection",
    "internal server error",
    # Odoo's model registry was reloaded mid-request (typically a concurrent
    # module install), raising "RuntimeError: dictionary changed size during
    # iteration" from the server. It is transient: the same payload succeeds once
    # the registry settles, so retry/backoff instead of stalling the run.
    "dictionary changed size during iteration",
    # NOTE: bare substrings like "500", "memory", "dns" and "no data" were removed:
    # they match permanent errors whose text merely *contains* those characters
    # (an id/amount "…500…", a "memory_" field, "no data provided"), which
    # misclassified them as transient and triggered a chunk-halving retry storm
    # before the row reached the fail file. The specific variants above
    # ("internal server error", "out of memory", "name resolution failed", the
    # 502/503/504 gateway codes, "empty response") still cover the real transients.
]

PERMANENT_ERROR_PATTERNS = [
    # Constraint violations
    "unique constraint",
    "duplicate key",
    "violates unique",
    "already exists",
    # Field/type errors
    "invalid literal",
    "invalid value",
    "incorrect type",
    "type error",
    "cannot cast",
    # Access/permission errors
    "access denied",
    "permission denied",
    "access rights",
    "not allowed",
    "security restriction",
    # Structure errors
    "field does not exist",
    "unknown field",
    "model does not exist",
    "invalid model",
    "no such column",
    # Validation errors
    "validation error",
    "required field",
    "cannot be empty",
    "invalid format",
]

RECOVERABLE_ERROR_PATTERNS = [
    # Missing references (can try auto-create or skip field)
    "no matching record found",
    "external id",
    "xmlid",
    "missing required value",
    "not found in",
    "reference not found",
    # Company access issues (can adjust context)
    "company",
    "multi-company",
    "allowed_company",
]


#: Matches a 502/503/504 gateway status code only when it is not embedded in a
#: longer number, so an id or amount such as ``account 150300`` (which contains
#: "503") is never read as a server-overload transient.
_HTTP_OVERLOAD_RE = re.compile(r"(?<!\d)(50[234])(?!\d)")


def categorize_error(error: str) -> tuple[ErrorCategory, str]:
    """Categorize an error message into transient, permanent, or recoverable.

    Args:
        error: The error message string.

    Returns:
        Tuple of (ErrorCategory, matched_pattern).
    """
    error_lower = error.lower()

    # Check transient patterns first (higher priority)
    for pattern in TRANSIENT_ERROR_PATTERNS:
        if pattern in error_lower:
            return ErrorCategory.TRANSIENT, pattern

    # A bare gateway status code (502/503/504) with no accompanying text, matched
    # on a digit boundary so it is a real status and not part of a longer number.
    code = _HTTP_OVERLOAD_RE.search(error_lower)
    if code:
        return ErrorCategory.TRANSIENT, code.group(1)

    # Check recoverable patterns
    for pattern in RECOVERABLE_ERROR_PATTERNS:
        if pattern in error_lower:
            return ErrorCategory.RECOVERABLE, pattern

    # Check permanent patterns
    for pattern in PERMANENT_ERROR_PATTERNS:
        if pattern in error_lower:
            return ErrorCategory.PERMANENT, pattern

    # Default to permanent for unknown errors (fail fast)
    return ErrorCategory.PERMANENT, "unknown"


def calculate_backoff_delay(
    attempt: int,
    config: RetryConfig,
) -> float:
    """Calculate exponential backoff delay with optional jitter.

    Args:
        attempt: The current retry attempt (1-based).
        config: Retry configuration.

    Returns:
        Delay in seconds before next retry.
    """
    # Exponential backoff: base_delay * (exponential_base ^ attempt)
    delay = config.base_delay * (config.exponential_base ** (attempt - 1))

    # Cap at max delay
    delay = min(delay, config.max_delay)

    # Add jitter to prevent thundering herd
    if config.jitter:
        jitter_range = delay * 0.25
        delay = delay + random.uniform(-jitter_range, jitter_range)  # noqa: S311

    return max(0.1, delay)  # Minimum 100ms


def retry_with_backoff(
    func: Callable[[], T],
    config: RetryConfig | None = None,
    stats: RetryStats | None = None,
    on_retry: Callable[[int, str, float], None] | None = None,
) -> tuple[T | None, str | None]:
    """Execute a function with exponential backoff retry.

    Args:
        func: Function to execute.
        config: Retry configuration.
        stats: Stats object to update.
        on_retry: Callback for retry events (attempt, error, delay).

    Returns:
        Tuple of (result, error_message). Result is None if all retries failed.
    """
    config = config or RetryConfig()
    stats = stats or RetryStats()

    last_error = ""
    for attempt in range(1, config.max_retries + 2):  # +2 for initial + retries
        stats.total_attempts += 1

        try:
            result = func()
            if attempt > 1:
                stats.successful_retries += 1
            return result, None

        except Exception as e:
            last_error = str(e)
            category, pattern = categorize_error(last_error)
            stats.record_error(category, pattern)

            # Don't retry permanent errors
            if category == ErrorCategory.PERMANENT:
                log.debug(f"Permanent error (pattern: {pattern}), not retrying: {e}")
                return None, last_error

            # Check if we have retries left
            if attempt > config.max_retries:
                stats.failed_retries += 1
                log.debug(f"Max retries ({config.max_retries}) exceeded: {e}")
                return None, last_error

            # Calculate delay and wait
            delay = calculate_backoff_delay(attempt, config)
            stats.total_retry_delay += delay

            log.debug(
                f"Retry {attempt}/{config.max_retries} after {delay:.2f}s "
                f"(error: {pattern}): {e}"
            )

            if on_retry:
                on_retry(attempt, last_error, delay)

            time.sleep(delay)

    return None, last_error


def should_retry_error(error: str) -> bool:
    """Quick check if an error should be retried.

    Args:
        error: The error message string.

    Returns:
        True if the error is transient and should be retried.
    """
    category, _ = categorize_error(error)
    return category == ErrorCategory.TRANSIENT


def is_recoverable_error(error: str) -> bool:
    """Check if an error is recoverable with alternative action.

    Args:
        error: The error message string.

    Returns:
        True if the error can be recovered with alternative action.
    """
    category, _ = categorize_error(error)
    return category == ErrorCategory.RECOVERABLE


# HTTP 413 surfaces differently per transport and per proxy: json2 raises
# "Unexpected status code 413: …", the pooled json-rpc transport raises
# "HTTP 413 Request Entity Too Large …", and reverse proxies phrase the body as
# "Request Entity Too Large" (RFC 7231) or "Content Too Large" (RFC 9110). Match
# the distinctive phrases rather than a bare "413", which the codebase already
# learned can appear incidentally inside ids/amounts (see the note on the
# TRANSIENT patterns above).
PAYLOAD_TOO_LARGE_PATTERNS = [
    "request entity too large",
    "payload too large",
    "content too large",
    "entity too large",
    "http 413",
    "status code 413",
    "status 413",
]


def is_payload_too_large(error: str) -> bool:
    """Check whether an error means the request body exceeded the server limit.

    This is HTTP 413 — the request (or a reverse proxy, e.g. nginx's
    ``client_max_body_size``) rejected the payload as too large. Such a request
    can never succeed unchanged: the caller must send a smaller payload (fewer
    records per batch, or a smaller binary field) and retry.

    Args:
        error: The error message string.

    Returns:
        bool: True if the error indicates an oversized request payload (HTTP 413).
    """
    error_lower = error.lower()
    return any(pattern in error_lower for pattern in PAYLOAD_TOO_LARGE_PATTERNS)


def get_retry_recommendation(error: str) -> dict[str, Any]:
    """Get a recommendation for how to handle an error.

    Args:
        error: The error message string.

    Returns:
        Dictionary with recommendation details.
    """
    category, pattern = categorize_error(error)

    recommendation: dict[str, Any] = {
        "category": category.value,
        "pattern": pattern,
        "should_retry": category == ErrorCategory.TRANSIENT,
        "action": "fail",
    }

    if category == ErrorCategory.TRANSIENT:
        recommendation["action"] = "retry"
        recommendation["message"] = (
            f"Transient error ({pattern}). Will retry with exponential backoff."
        )
    elif category == ErrorCategory.RECOVERABLE:
        if "company" in pattern.lower():
            recommendation["action"] = "adjust_context"
            recommendation["message"] = (
                "Company access issue. Consider using --all-companies flag."
            )
        elif "reference" in pattern.lower() or "not found" in pattern.lower():
            recommendation["action"] = "skip_or_create"
            recommendation["message"] = (
                "Missing reference. Use --on-missing-ref to handle."
            )
        else:
            recommendation["action"] = "investigate"
            recommendation["message"] = (
                f"Recoverable error ({pattern}). May need config adjustment."
            )
    else:
        recommendation["action"] = "fail"
        recommendation["message"] = (
            f"Permanent error ({pattern}). Record will be written to fail file."
        )

    return recommendation
