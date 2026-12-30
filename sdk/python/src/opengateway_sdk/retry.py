"""Retry policy with exponential backoff, jitter and Retry-After."""

from __future__ import annotations

import random
from dataclasses import dataclass

from .errors import AllRoutesFailedError, GatewayError


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_s: float = 0.25
    max_delay_s: float = 8.0
    jitter: float = 0.25
    max_elapsed_s: float = 30.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay_s < 0 or self.max_delay_s < 0:
            raise ValueError("delays must be >= 0")
        if self.max_elapsed_s < 0:
            raise ValueError("max_elapsed_s must be >= 0")
        if not 0.0 <= self.jitter <= 1.0:
            raise ValueError("jitter must be between 0 and 1")

    def compute_delay(
        self,
        attempt: int,
        *,
        retry_after_s: float | None = None,
        rand: float | None = None,
    ) -> float:
        """Delay before retry number ``attempt`` (1 = after first failure).

        Retry-After is honoured verbatim (no jitter). Otherwise use
        ``min(max_delay, base * 2**(attempt-1))`` with +/- ``jitter``
        multiplicative jitter, capped at ``max_delay``.
        """
        if retry_after_s is not None:
            return max(0.0, retry_after_s)
        raw = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        sample: float = float(random.random() if rand is None else rand)
        jitter_factor = 1.0 + self.jitter * (sample * 2.0 - 1.0)
        return float(max(0.0, min(self.max_delay_s, raw * jitter_factor)))


def should_retry_error(error: Exception) -> bool:
    if isinstance(error, GatewayError):
        return error.retryable
    return isinstance(error, (TimeoutError, ConnectionError))


def exception_to_gateway_error(
    exc: Exception,
    *,
    dialect: str | None = None,
    provider_hint: str | None = None,
) -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, AllRoutesFailedError):
        last = exc.last_error
        if last is not None:
            return last
    if isinstance(exc, TimeoutError):
        return GatewayError(
            str(exc) or "request timed out",
            status=504,
            code="provider_timeout",
            retryable=True,
            dialect=dialect,
            provider=provider_hint,
        )
    if isinstance(exc, ConnectionError):
        return GatewayError(
            str(exc) or "connection error",
            status=503,
            code="provider_unavailable",
            retryable=True,
            dialect=dialect,
            provider=provider_hint,
        )
    return GatewayError(
        str(exc) or exc.__class__.__name__,
        status=500,
        code="internal_error",
        retryable=False,
        dialect=dialect,
        provider=provider_hint,
    )
