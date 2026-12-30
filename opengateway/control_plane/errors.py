"""Control-plane domain errors mapped to the stable gateway taxonomy."""

from __future__ import annotations


class ControlPlaneError(Exception):
    """Base class for control-plane validation and persistence failures."""


class ControlPlaneValidationError(ControlPlaneError, ValueError):
    """Invalid input, duplicate unique field or illegal state transition."""


class ControlPlaneNotFoundError(ControlPlaneError, LookupError):
    """The requested control-plane object does not exist."""


class ControlPlaneStoreError(ControlPlaneError):
    """Control-plane persistence is unreadable or unavailable."""
