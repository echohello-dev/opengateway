"""Shared provider/deployment health, cooldown and circuit breaker.

State is process-wide (one tracker shared by every request path in the
process) and keyed by provider deployment. Failure attribution separates
caller mistakes from deployment faults so malformed requests, auth/policy
failures and context-length errors never trip a provider breaker or cool a
key-pool entry. Retryable credential failures are attributed to the
credential path (key-pool cooldown) rather than the deployment breaker.

States follow the classic breaker lifecycle:

- ``closed``: traffic flows; failures are sampled in a sliding window and
  the breaker opens on a failure-rate threshold (with minimum volume) or a
  consecutive-failure threshold.
- ``open``: requests are skipped until ``cooldown_until`` expires.
- ``half-open``: one probe is admitted; success closes the breaker and
  failure re-opens it with an exponential cooldown escalation.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from opengateway.failover import classify_failure

Attribution = Literal["caller", "credential", "deployment"]
BreakerState = Literal["closed", "open", "half-open"]

_CALLER_HTTP_STATUSES = frozenset({400, 404, 405, 406, 409, 410, 413, 414, 415, 422})
_CREDENTIAL_HTTP_STATUSES = frozenset({401, 402, 403})
_DEPLOYMENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})


def classify_failure_attribution(exc: BaseException) -> Attribution | None:
    """Attribute a provider failure without inspecting message text.

    Returns ``None`` for errors that should not influence health at all.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        status = response.status_code if response is not None else 0
        failure_class = classify_failure(exc)
        if failure_class == "context-length-exceeded":
            return "caller"
        if status in _CREDENTIAL_HTTP_STATUSES:
            return "credential"
        if status in _CALLER_HTTP_STATUSES:
            return "caller"
        if status in _DEPLOYMENT_HTTP_STATUSES:
            return "deployment"
        if failure_class in {"rate-limited", "timeout", "provider-unavailable"}:
            return "deployment"
        if failure_class == "transport-error":
            return "deployment"
        return "caller" if 400 <= status < 500 else None
    failure_class = classify_failure(exc)
    if failure_class == "context-length-exceeded":
        return "caller"
    if failure_class in {"rate-limited", "timeout", "provider-unavailable", "transport-error"}:
        return "deployment"
    if isinstance(
        exc,
        (
            httpx.TimeoutException,
            TimeoutError,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
            ConnectionError,
        ),
    ):
        return "deployment"
    name = type(exc).__name__
    if "NotConfigured" in name or "Credential" in name or "WorkloadIdentity" in name:
        return "credential"
    if "InvalidRequest" in name or "PermissionDenied" in name or "Budget" in name:
        return "caller"
    return None


def is_retryable_health_failure(exc: BaseException) -> bool:
    return classify_failure_attribution(exc) == "deployment"


@dataclass(frozen=True, slots=True)
class HealthPolicy:
    enabled: bool = True
    failure_rate_threshold: float = 0.5
    min_requests: int = 5
    window_seconds: float = 60.0
    consecutive_failure_threshold: int = 5
    cooldown_seconds: float = 30.0
    max_cooldown_seconds: float = 300.0

    @classmethod
    def from_settings(cls, settings: Any) -> HealthPolicy:
        return cls(
            enabled=bool(settings.health_enabled),
            failure_rate_threshold=float(settings.health_failure_rate_threshold),
            min_requests=int(settings.health_min_requests),
            window_seconds=float(settings.health_window_seconds),
            consecutive_failure_threshold=int(settings.health_consecutive_failure_threshold),
            cooldown_seconds=float(settings.health_cooldown_seconds),
            max_cooldown_seconds=float(settings.health_max_cooldown_seconds),
        )


@dataclass
class _TargetState:
    state: BreakerState = "closed"
    samples: deque[tuple[float, bool]] = field(default_factory=deque)
    failures: int = 0
    successes: int = 0
    caller_errors: int = 0
    credential_errors: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    open_count: int = 0
    half_open_probe: bool = False
    last_failure_class: str | None = None
    generation: int = 0


class HealthTracker:
    """Process-wide provider health tracker and circuit breaker."""

    def __init__(
        self,
        policy: HealthPolicy | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._fixed_policy = policy
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._states: dict[str, _TargetState] = {}

    def _policy(self) -> HealthPolicy:
        if self._fixed_policy is not None:
            return self._fixed_policy
        from opengateway.config import get_settings

        return HealthPolicy.from_settings(get_settings())

    def _state_for(self, target: str) -> _TargetState:
        state = self._states.get(target)
        if state is None:
            state = _TargetState()
            self._states[target] = state
        return state

    def _prune(self, state: _TargetState, policy: HealthPolicy, now: float) -> None:
        cutoff = now - policy.window_seconds
        while state.samples and state.samples[0][0] < cutoff:
            state.samples.popleft()

    def _open(self, state: _TargetState, policy: HealthPolicy, now: float) -> None:
        state.open_count += 1
        multiplier = 2 ** min(max(state.open_count - 1, 0), 8)
        cooldown = min(
            policy.cooldown_seconds * multiplier,
            max(policy.max_cooldown_seconds, policy.cooldown_seconds),
        )
        state.state = "open"
        state.cooldown_until = now + cooldown
        state.half_open_probe = False
        state.generation += 1

    def _close(self, state: _TargetState) -> None:
        state.state = "closed"
        state.cooldown_until = 0.0
        state.open_count = 0
        state.consecutive_failures = 0
        state.half_open_probe = False
        state.generation += 1

    def _failure_rate(self, state: _TargetState) -> float:
        total = len(state.samples)
        if total == 0:
            return 0.0
        failures = sum(1 for _ts, ok in state.samples if not ok)
        return failures / total

    def allow_request(self, target: str) -> tuple[bool, str]:
        """Return ``(allowed, reason)`` and transition open -> half-open."""
        policy = self._policy()
        if not policy.enabled:
            return True, "disabled"
        now = self._clock()
        with self._lock:
            state = self._state_for(target)
            self._prune(state, policy, now)
            if state.state == "closed":
                return True, "closed"
            if state.state == "open":
                if now >= state.cooldown_until:
                    state.state = "half-open"
                    state.half_open_probe = True
                    state.generation += 1
                    return True, "half-open"
                return False, "open"
            # half-open: allow a single probe at a time
            if state.half_open_probe:
                return False, "half-open-probe"
            state.half_open_probe = True
            return True, "half-open"

    def is_available(self, target: str) -> bool:
        allowed, _reason = self.allow_request(target)
        return allowed

    def peek_state(self, target: str) -> BreakerState:
        """Return the breaker state without transitioning or consuming a probe."""
        policy = self._policy()
        if not policy.enabled:
            return "closed"
        now = self._clock()
        with self._lock:
            state = self._states.get(target)
            if state is None:
                return "closed"
            if state.state == "open" and now >= state.cooldown_until:
                return "half-open"
            return state.state

    def record_success(self, target: str) -> None:
        policy = self._policy()
        now = self._clock()
        with self._lock:
            state = self._state_for(target)
            self._prune(state, policy, now)
            state.samples.append((now, True))
            state.successes += 1
            state.consecutive_failures = 0
            if state.state in {"open", "half-open"}:
                self._close(state)
            else:
                state.half_open_probe = False
                state.generation += 1

    def record_failure(
        self,
        target: str,
        *,
        attribution: Attribution | None = "deployment",
        failure_class: str | None = None,
    ) -> None:
        if attribution is None:
            return
        policy = self._policy()
        now = self._clock()
        with self._lock:
            state = self._state_for(target)
            self._prune(state, policy, now)
            if attribution == "caller":
                state.caller_errors += 1
                return
            if attribution == "credential":
                state.credential_errors += 1
                return
            state.failures += 1
            state.consecutive_failures += 1
            state.last_failure_class = failure_class
            state.samples.append((now, False))
            if not policy.enabled:
                return
            if state.state == "half-open":
                self._open(state, policy, now)
                return
            if state.state == "open":
                return
            failure_rate = self._failure_rate(state)
            if len(state.samples) >= policy.min_requests and (
                failure_rate >= policy.failure_rate_threshold
            ):
                self._open(state, policy, now)
                return
            if state.consecutive_failures >= policy.consecutive_failure_threshold:
                self._open(state, policy, now)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        policy = self._policy()
        now = self._clock()
        with self._lock:
            result: dict[str, dict[str, Any]] = {}
            for target, state in sorted(self._states.items()):
                self._prune(state, policy, now)
                cooldown_remaining = (
                    max(0.0, state.cooldown_until - now) if state.state == "open" else 0.0
                )
                result[target] = {
                    "state": state.state,
                    "failure_rate": round(self._failure_rate(state), 4),
                    "window_samples": len(state.samples),
                    "failures": state.failures,
                    "successes": state.successes,
                    "caller_errors": state.caller_errors,
                    "credential_errors": state.credential_errors,
                    "consecutive_failures": state.consecutive_failures,
                    "cooldown_remaining_seconds": round(cooldown_remaining, 3),
                    "open_count": state.open_count,
                    "last_failure_class": state.last_failure_class,
                    "health_generation": state.generation,
                }
            return result

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


def deployment_key(provider_module: str, model: str | None = None) -> str:
    """Stable secret-free health key for one provider deployment target."""
    prefix = "opengateway.providers."
    provider = (
        provider_module[len(prefix) :] if provider_module.startswith(prefix) else provider_module
    )
    return f"{provider}:{model}" if model else provider


_tracker = HealthTracker()


def get_health_tracker() -> HealthTracker:
    return _tracker


def reset_health_tracker() -> None:
    _tracker.reset()
