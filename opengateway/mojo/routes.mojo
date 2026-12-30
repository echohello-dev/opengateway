"""Route table for the Mojo (flare) HTTP server.

The Mojo layer owns transport routing: this pure-string classifier maps
``(method, url)`` to one of the handler categories below. Hot paths
(health, metrics, chat completions, limits) are served natively or via
the dedicated Python bridge; dialect paths go through the dialect bridge
(streaming-capable); the control plane, dashboard, observability, SCIM,
alerts, router-explain, docs and the 404/405 fallback go through the
in-process FastAPI ASGI bridge. Every FastAPI route in
``opengateway/main.py`` must land in a non-``NOT_FOUND`` category for
the API surface it belongs to — ``tests/test_mojo_parity.py`` enforces
that contract, and ``test_routes.mojo`` exercises this classifier.
"""

comptime ROUTE_NOT_FOUND = 0
comptime ROUTE_HEALTH = 1
comptime ROUTE_METRICS = 2
comptime ROUTE_CHAT_COMPLETIONS = 3
comptime ROUTE_LIMITS = 4
comptime ROUTE_DIALECT = 5
comptime ROUTE_FASTAPI = 6


def _path_of(url: String) -> String:
    """Return the path portion of a request URL (strip ``?query``)."""
    var n = url.byte_length()
    var cut = n
    for i in range(n):
        if url.as_bytes()[i] == UInt8(63):
            cut = i
            break
    return String(unsafe_from_utf8=url.as_bytes()[0:cut])


@always_inline
def _is_prefix(path: String, prefix: String) -> Bool:
    """True when ``path`` equals ``prefix`` or starts with ``prefix + "/"``."""
    if path == prefix:
        return True
    return path.startswith(prefix + "/")


def classify_path(url: String) -> Int:
    """Classify a URL into the Mojo dispatch category (method agnostic)."""
    var path = _path_of(url)

    if path == "/health":
        return ROUTE_HEALTH
    if path == "/metrics":
        return ROUTE_METRICS
    if path == "/v1/chat/completions":
        return ROUTE_CHAT_COMPLETIONS
    if path == "/v1/limits":
        return ROUTE_LIMITS

    # Dialect + discovery + Gemini Files paths (streaming-capable bridge).
    if path == "/v1/responses" or path.startswith("/v1/responses/"):
        return ROUTE_DIALECT
    if path == "/v1/messages" or path.startswith("/v1/messages/"):
        return ROUTE_DIALECT
    if path == "/v1/models" or path.startswith("/v1/models/"):
        return ROUTE_DIALECT
    if path.startswith("/upload/"):
        return ROUTE_DIALECT
    if path == "/v1/files" or path.startswith("/v1/files/"):
        return ROUTE_DIALECT

    # Management / long-tail surfaces dispatched to the in-process FastAPI
    # ASGI bridge so auth, RBAC, SCIM, SSO, alerts and status shapes stay
    # identical to the dev server.
    if _is_prefix(path, "/dashboard"):
        return ROUTE_FASTAPI
    if _is_prefix(path, "/admin/v1"):
        return ROUTE_FASTAPI
    if _is_prefix(path, "/observability"):
        return ROUTE_FASTAPI
    if _is_prefix(path, "/scim/v2"):
        return ROUTE_FASTAPI
    if _is_prefix(path, "/v1/alerts"):
        return ROUTE_FASTAPI
    if path.startswith("/v1/routers/"):
        return ROUTE_FASTAPI
    if (
        path == "/openapi.json"
        or path == "/docs"
        or path == "/docs/oauth2-redirect"
        or path == "/redoc"
    ):
        return ROUTE_FASTAPI

    return ROUTE_NOT_FOUND


def metrics_enabled(raw: String) -> Bool:
    """Parse ``ENABLE_METRICS`` like pydantic-settings (empty = enabled)."""
    if raw.byte_length() == 0:
        return True
    var lowered = String(raw).strip().lower()
    return lowered not in {"0", "false", "no", "off", "f", "n"}
