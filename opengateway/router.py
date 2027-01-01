from __future__ import annotations

from opengateway.capabilities import ModelCapabilities, capabilities_for
from opengateway.config import get_settings
from opengateway.errors import ProviderNotConfiguredError
from opengateway.providers.base import BaseProvider

__all__ = ["ProviderNotConfiguredError", "Router"]


class Router:
    """Resolve a model string to a ``BaseProvider`` for the FastAPI dev path.

    Delegates to the shared bridge resolvers
    (``opengateway.mojo_bridge.routing``) so both servers resolve
    models, API keys, and base URLs identically: the ``ROUTES_JSON``
    table when populated, the prefix fallback (``gpt-*`` → OpenAI,
    ``claude-*`` → Anthropic, ...) otherwise. Provider config is read
    from ``Settings`` (which loads ``.env`` and the process
    environment), not from ``os.environ`` directly.
    """

    def __init__(self, registry: dict[str, BaseProvider] | None = None) -> None:
        self._providers: dict[str, BaseProvider] = registry or {}

    def resolve_modules(
        self, model: str, *, workspace_id: str | None = None
    ) -> tuple[str, str | None] | None:
        """Return ``(primary_module, fallback_module)`` for ``model``, or ``None``.

        Raises :class:`ProviderNotConfiguredError` when a route matches
        but the primary provider has no API key configured, so callers
        can distinguish "unknown model" from "gateway not configured".
        """
        from opengateway.mojo_bridge.routing import (
            _module_name_for,
            _provider_requires_credential,
            preflight_provider_credential,
            resolve_route,
        )

        rule, primary_module = resolve_route(model)
        if not primary_module:
            return None

        # Raises ProviderNotConfiguredError when the primary has no API key;
        # side-effect-free so a rotate pool does not advance twice per request.
        if _provider_requires_credential(primary_module) and not preflight_provider_credential(
            primary_module, workspace_id=workspace_id
        ):
            raise ProviderNotConfiguredError(primary_module)

        fallback_module = (
            _module_name_for(rule.fallback) if rule is not None and rule.fallback else None
        )
        return primary_module, fallback_module

    def capabilities_for(self, model: str) -> ModelCapabilities:
        """Return capability metadata for ``model``'s resolved route."""
        from opengateway.mojo_bridge.routing import resolve_route

        _rule, provider_module = resolve_route(model)
        return capabilities_for(model, provider_module or None)

    def select_provider(self, model: str) -> BaseProvider | None:
        """Return the provider for ``model``, or ``None`` when no route matches.

        Raises :class:`ProviderNotConfiguredError` when a route matches
        but the provider has no API key configured, so callers can
        distinguish "unknown model" from "gateway not configured".
        """
        from opengateway.mojo_bridge.chat import _load_provider_class
        from opengateway.mojo_bridge.routing import _provider_call_kwargs, resolve_route

        _rule, provider_key = resolve_route(model)
        if not provider_key:
            return None

        if provider_key not in self._providers:
            api_key, base_url = _provider_call_kwargs(provider_key, {})
            provider_cls = _load_provider_class(provider_key)
            self._providers[provider_key] = provider_cls(
                api_key=api_key, base_url=base_url, timeout=get_settings().default_timeout
            )
        return self._providers[provider_key]

    def reset(self) -> None:
        """Close all provider connections."""
        for _provider in self._providers.values():
            pass  # Providers handle their own lifecycle
        self._providers.clear()
