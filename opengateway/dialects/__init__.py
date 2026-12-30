"""Shared canonical translation layer and dialect adapters (ADR-004).

The gateway serves four client dialects over one catalogue and one
provider dispatch path:

- OpenAI Chat Completions (existing ``/v1/chat/completions``)
- OpenAI Responses (``/v1/responses``)
- Anthropic Messages (``/v1/messages``, ``/v1/messages/count_tokens``)
- Gemini GenerateContent (``/v1/models/{model}:...``)

Each dialect module parses inbound requests into the canonical chat
request shape used by the existing provider adapters and serialises
canonical provider responses/streams back into the caller's dialect.
"""

from __future__ import annotations
