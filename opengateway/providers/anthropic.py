"""Anthropic provider adapter.

The bridge resolves ``claude-*`` and ``anthropic/*`` to this module.
Anthropic's OpenAI compatibility layer accepts the same chat
completions body at ``{base_url}/chat/completions``, so this adapter
subclasses :class:`opengateway.providers.openai.OpenAIProvider` and
only changes the default base URL.

The class is not imported under its own name here. ``_load_provider_class``
returns the first ``BaseProvider`` subclass it finds in the module, and
binding ``OpenAIProvider`` in this namespace would make that the match.

The native Messages API (``/v1/messages``) is a follow-up. This surface
does not add the ``anthropic-python`` SDK.
"""

from __future__ import annotations

import opengateway.providers.openai as _openai


class AnthropicProvider(_openai.OpenAIProvider):
    """Anthropic adapter via the OpenAI-compatible chat completions endpoint."""

    DEFAULT_BASE_URL = "https://api.anthropic.com/v1"
