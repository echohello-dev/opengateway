"""OpenGateway Mojo entry point — single static-binary deployment.

Hosts the full OpenGateway HTTP surface on top of flare v0.9. Transport,
routing, request-id propagation, structured logging, content negotiation,
panic safety, rate limiting, metrics, and graceful drain are native to
flare / this Mojo layer.

The Mojo layer owns transport and routing:

- ``opengateway/mojo/routes.mojo`` classifies every URL into a dispatch
  category (health, metrics, chat completions, limits, dialect, FastAPI
  management/long-tail, not-found).
- ``GatewayRoutes`` stamps request ids, dispatches hot paths to native
  handlers or the dedicated Python bridge, and sends dialect requests to
  the streaming-capable dialect bridge.
- Dashboard, control plane, observability, SCIM, alerts, router explain,
  docs and unknown/method-mismatch requests go through the in-process
  FastAPI ASGI bridge so their auth/RBAC/status/error shapes stay
  identical to the dev server.

Python (``opengateway.mojo_bridge``) owns auth, validation, provider
dispatch and state. The boundary is a synchronous call returning an
envelope dict; for ``stream: true`` the bridge spawns a pump thread that
feeds SSE frames into a bounded queue which the Mojo reactor drains via
``PythonQueueSource``.

Run:

    pixi run -e mojo mojo run opengateway/mojo/main.mojo

or build a static binary for production:

    pixi run -e mojo mojo build opengateway/mojo/main.mojo \\
        -O3 -D ASSERT=none -o dist-mojo/opengateway-mojo
"""
from std.collections import Optional
from std.ffi import c_int, OwnedDLHandle
from std.os import getenv
from std.time import perf_counter_ns

from flare.prelude import (
    CatchPanic,
    Compress,
    HttpServer,
    Request,
    Response,
    ok,
)
from flare.http import (
    Cancel,
    ChunkSource,
    Handler,
    Metrics,
    RateLimit,
    StructuredLogger,
    stream_response,
)
from flare.net import SocketAddr

from std.python import Python, PythonObject
from std.python._cpython import GILAcquired, GILReleased


# ── GIL ─────────────────────────────────────────────────────────────────────
#
# ``serve`` releases the GIL, so every handler path that touches Python has to
# take it with ``GILAcquired``. Calling CPython without it segfaults.

from opengateway.mojo.routes import (
    ROUTE_CHAT_COMPLETIONS,
    ROUTE_DIALECT,
    ROUTE_FASTAPI,
    ROUTE_HEALTH,
    ROUTE_LIMITS,
    ROUTE_METRICS,
    ROUTE_NOT_FOUND,
    classify_path,
    is_safe_request_id,
    metrics_enabled,
)


# ── Bridge (lazily imported Python module) ──────────────────────────────────


@always_inline
def _import_bridge() raises -> PythonObject:
    return Python.import_module("opengateway.mojo_bridge")


# ── Python GIL management ───────────────────────────────────────────────────


def _open_python_lib() raises -> OwnedDLHandle:
    """Open the CPython shared library so worker threads can take the GIL.

    Mojo's ``Python`` interop does not implicitly re-acquire the GIL on
    reactor worker threads; ``serve`` releases the main thread's GIL so
    Python pump threads can run, and each bridge call must wrap its
    PythonObject work in ``PyGILState_Ensure`` / ``PyGILState_Release``.
    The library is already mapped by the Mojo runtime; ``dlopen`` here is
    just a refcount bump that yields callable symbols portably.
    """
    var candidates = List[String]()
    var env_lib = getenv("MOJO_PYTHON_LIBRARY")
    if env_lib.byte_length() > 0:
        candidates.append(env_lib)
    var names = List[String]()
    names.append("libpython3.13.dylib")
    names.append("libpython3.12.dylib")
    names.append("libpython3.13.so.1.0")
    names.append("libpython3.12.so.1.0")
    names.append("libpython3.13.so")
    names.append("libpython3.12.so")
    var prefix = getenv("CONDA_PREFIX")
    if prefix.byte_length() > 0:
        for i in range(len(names)):
            var candidate = String("")
            candidate += prefix
            candidate += "/lib/"
            candidate += names[i]
            candidates.append(candidate)
    for i in range(len(names)):
        candidates.append(names[i])
    for i in range(len(candidates)):
        try:
            return OwnedDLHandle(candidates[i])
        except Exception:
            pass
    raise Error("opengateway: could not locate libpython for GIL management")


@always_inline
def _gil_ensure(read lib: OwnedDLHandle) -> Int:
    var ensure = lib.get_function[def() thin abi("C") -> c_int](
        "PyGILState_Ensure"
    )
    return Int(ensure())


@always_inline
def _gil_release(read lib: OwnedDLHandle, state: Int):
    var release = lib.get_function[def(c_int) thin abi("C") -> NoneType](
        "PyGILState_Release"
    )
    release(c_int(state))


def _render_bridge_token_metrics() raises -> String:
    var lib = _open_python_lib()
    var state = _gil_ensure(lib)
    try:
        var out = String(py=_import_bridge().render_token_metrics())
        _gil_release(lib, state)
        return out^
    except:
        _gil_release(lib, state)
        raise Error("token metrics failed")


# ── Helpers ────────────────────────────────────────────────────────────────


@always_inline
def _has_key(obj: PythonObject, key: String) -> Bool:
    try:
        _ = obj[key]
        return True
    except Exception:
        return False


def _ok_json_from_string(s: String) raises -> Response:
    var resp = Response(status=200)
    resp.body = _string_to_bytes(s)
    resp.headers.set("Content-Type", "application/json")
    return resp^


def _build_error(status: Int, body_json: String) raises -> Response:
    var resp = Response(status=status)
    resp.body = _string_to_bytes(body_json)
    resp.headers.set("Content-Type", "application/json")
    return resp^


def _apply_headers(mut resp: Response, envelope: PythonObject) raises:
    """Copy the bridge's ``[[name, value], ...]`` headers onto ``resp``.

    Error envelopes carry the ADR-005 retry guidance here
    (``x-og-error-code``, ``x-should-retry``, ``retry-after``,
    ``retry-after-ms``).
    """
    if not _has_key(envelope, "headers"):
        return
    var headers = envelope["headers"]
    var n = Int(py=Python.import_module("builtins").len(headers))
    for i in range(n):
        var pair = headers[i]
        resp.headers.set(String(py=pair[0]), String(py=pair[1]))


def _code_framework_error(mut resp: Response) raises:
    """Give any flare-generated error the ADR-005 coded envelope.

    The normal dispatch paths return coded JSON from the bridge or the
    ASGI bridge, so this is a safety net for framework-level 404 / 405 /
    429 responses. Bodies match ``opengateway.errors.openai_error_body``.
    """
    if resp.status < 400:
        return
    if resp.headers.get("content-type").startswith("application/json"):
        return
    var code: String
    var kind: String
    var message: String
    if resp.status == 429:
        code = "rate_limited"
        kind = "rate_limit_error"
        message = "rate limit exceeded"
        resp.headers.set("retry-after", "1")
        resp.headers.set("retry-after-ms", "1000")
        resp.headers.set("x-should-retry", "true")
    elif resp.status == 404:
        code = "not_found"
        kind = "invalid_request_error"
        message = "Not Found"
        resp.headers.set("x-should-retry", "false")
    elif resp.status == 405:
        code = "method_not_allowed"
        kind = "invalid_request_error"
        message = "Method Not Allowed"
        resp.headers.set("x-should-retry", "false")
    else:
        return
    var body = (
        String('{"error": {"message": "')
        + message
        + '", "type": "'
        + kind
        + '", "param": null, "code": "'
        + code
        + '"}}'
    )
    resp.body = _string_to_bytes(body)
    resp.headers.set("Content-Type", "application/json")
    resp.headers.set("x-og-error-code", code)


def _internal_error_response() raises -> Response:
    """Coded 500 envelope for an exception raised inside the stack."""
    var body = (
        String('{"error": {"message": "internal error", "type": ')
        + '"internal_error", "param": null, "code": "internal_error"}}'
    )
    var resp = Response(status=500)
    resp.body = _string_to_bytes(body)
    resp.headers.set("Content-Type", "application/json")
    resp.headers.set("x-og-error-code", "internal_error")
    resp.headers.set("x-should-retry", "true")
    return resp^


@always_inline
def _string_to_bytes(s: String) raises -> List[UInt8]:
    var out = List[UInt8]()
    var n = s.byte_length()
    out.resize(n, UInt8(0))
    var src = s.as_bytes()
    var dst = out.unsafe_ptr()
    for i in range(n):
        dst[i] = src[i]
    return out^


def _request_id(req: Request) -> String:
    """Return a validated inbound ``X-Request-Id`` or a fresh ``req-<ns>``."""
    var raw = req.headers.get("x-request-id")
    var candidate = String("")
    candidate += raw.strip()
    if is_safe_request_id(candidate):
        return candidate^
    return String("req-") + String(perf_counter_ns())


def _stamp_request_ids(mut resp: Response, id: String) raises:
    """Set the same id on ``x-request-id``, ``request-id`` and
    ``x-og-request-id`` (ADR-005 §5)."""
    resp.headers.set("X-Request-Id", id)
    resp.headers.set("Request-Id", id)
    resp.headers.set("X-OG-Request-Id", id)


# ── Streaming chunk source ──────────────────────────────────────────────────


struct PythonQueueSource(ChunkSource, Copyable, Movable):
    """A ``ChunkSource`` that pulls SSE frames from the Python bridge.

    Holds the ``StreamHandle`` returned by
    ``bridge.handle_chat_stream``. Each ``next`` call blocks up to
    500 ms in ``handle.next_chunk`` (a ``queue.get`` that releases the
    GIL), which matches the blocking profile of the non-streaming
    path: a flare worker is occupied by one request at a time either
    way. Between pulls the source re-checks the cancel token, so a
    client disconnect or request deadline ends the stream and signals
    the pump thread to stop producing.
    """

    var handle: PythonObject

    def __init__(out self, var handle: PythonObject):
        self.handle = handle^

    def next(mut self, cancel: Cancel) raises -> Optional[List[UInt8]]:
        with GILAcquired(Python()):
            return self._next_locked(cancel)

    def _next_locked(
        mut self, cancel: Cancel
    ) raises -> Optional[List[UInt8]]:
        while True:
            var lib = _open_python_lib()
            var state = _gil_ensure(lib)
            var code = 0
            var frame = String("")
            var cancelled = False
            try:
                if cancel.cancelled():
                    cancelled = True
                    try:
                        _ = self.handle.cancel()
                    except:
                        pass
                else:
                    var result = self.handle.next_chunk(0.5)
                    code = Int(py=result[0])
                    if code != 2:
                        frame = String(py=result[1])
            except:
                code = 2
            _gil_release(lib, state)
            if cancelled or code == 2:
                return Optional[List[UInt8]]()
            if frame.byte_length() == 0:
                continue
            return Optional[List[UInt8]](_string_to_bytes(frame))


def _serve_bridge_envelope(
    req: Request, envelope: PythonObject
) raises -> Response:
    """Turn a bridge envelope into a JSON or streaming SSE response."""
    var status = Int(py=envelope["status"])
    if _has_key(envelope, "raw"):
        var raw_resp = Response(status=status)
        raw_resp.body = _string_to_bytes(String(py=envelope["body"]))
        _apply_headers(raw_resp, envelope)
        return raw_resp^
    if status == 200 and _has_key(envelope, "handle"):
        var source = PythonQueueSource(envelope["handle"])
        var resp = stream_response[PythonQueueSource](source^, 200)
        resp.headers.set("Content-Type", "text/event-stream")
        resp.headers.set("Cache-Control", "no-cache")
        resp.headers.set("X-Accel-Buffering", "no")
        _apply_headers(resp, envelope)
        return resp^
    var body_json = String(py=envelope["body"])
    if status == 200:
        var ok_resp = _ok_json_from_string(body_json)
        _apply_headers(ok_resp, envelope)
        return ok_resp^
    var err = _build_error(status, body_json)
    _apply_headers(err, envelope)
    return err^


# ── Native endpoints ────────────────────────────────────────────────────────


def health(req: Request) raises -> Response:
    var resp = ok('{"status":"ok"}')
    resp.headers.set("Content-Type", "application/json")
    return resp^


# ── Route dispatcher (inside the middleware stack) ──────────────────────────


struct GatewayRoutes(Copyable, Defaultable, Handler, Movable):
    """Route every request via ``routes.mojo`` and dispatch to its owner.

    This is the innermost handler inside flare's ``Metrics -> RateLimit ->
    StructuredLogger -> Compress`` stack, so every non-``/metrics`` request
    is measured, rate-limited, logged and compressed. It computes the
    canonical request id once, passes it to the bridge (so error bodies and
    traces match the response headers), and stamps all three request-id
    headers on the way out.
    """

    def __init__(out self):
        pass

    def serve(self, req: Request) raises -> Response:
        var id = _request_id(req)
        try:
            var resp = self._dispatch_with_gil(req, id)
            _stamp_request_ids(resp, id)
            return resp^
        except:
            var err = _internal_error_response()
            _stamp_request_ids(err, id)
            return err^

    def _dispatch_with_gil(self, req: Request, id: String) raises -> Response:
        var route = classify_path(req.url)
        if route == ROUTE_HEALTH and req.method == "GET":
            # Pure Mojo hot path; no Python call or GIL needed.
            return health(req)
        var lib = _open_python_lib()
        var state = _gil_ensure(lib)
        try:
            var resp = self._dispatch(req, id)
            _gil_release(lib, state)
            return resp^
        except:
            _gil_release(lib, state)
            return _internal_error_response()

    def _dispatch(self, req: Request, id: String) raises -> Response:
        var bridge = _import_bridge()
        var method = req.method
        var url = req.url
        var route = classify_path(url)
        var body_text = req.text()

        # ── Hot paths: native Mojo or dedicated bridge entry point ──────
        if route == ROUTE_HEALTH and method == "GET":
            return health(req)
        if route == ROUTE_CHAT_COMPLETIONS and method == "POST":
            var envelope = bridge.handle_chat_completions_mojo(
                body_text,
                req.headers.get("authorization"),
                req.headers.get("x-og-fidelity"),
                id,
                req.headers.get("x-og-trace"),
                req.headers.get("x-og-trace-text"),
                req.headers.get("x-og-session-id"),
                req.headers.get("x-og-project"),
                req.headers.get("x-og-tags"),
                req.headers.get("x-og-provider"),
                req.headers.get("x-og-provider-order"),
                req.headers.get("x-og-max-attempts"),
                req.headers.get("content-type"),
                req.headers.get("content-encoding"),
            )
            return _serve_bridge_envelope(req, envelope)
        if route == ROUTE_LIMITS and method == "GET":
            var envelope = bridge.handle_limits(
                req.headers.get("authorization")
            )
            return _serve_bridge_envelope(req, envelope)

        # ── Dialect / discovery / Gemini Files (streaming-capable) ──────
        if route == ROUTE_DIALECT and (
            method == "GET"
            or method == "POST"
            or method == "PUT"
            or method == "PATCH"
            or method == "DELETE"
        ):
            var envelope = bridge.handle_http_request_mojo(
                method,
                url,
                body_text,
                req.headers.get("authorization"),
                req.headers.get("x-api-key"),
                req.headers.get("x-goog-api-key"),
                req.headers.get("anthropic-version"),
                req.headers.get("anthropic-beta"),
                req.headers.get("x-og-fidelity"),
                req.headers.get("content-type"),
                id,
                req.headers.get("x-og-trace"),
                req.headers.get("x-og-trace-text"),
                req.headers.get("x-og-session-id"),
                req.headers.get("x-og-project"),
                req.headers.get("x-og-tags"),
                req.headers.get("x-og-provider"),
                req.headers.get("x-og-provider-order"),
                req.headers.get("x-og-max-attempts"),
                req.headers.get("x-goog-upload-file-name"),
                req.headers.get("content-encoding"),
            )
            return _serve_bridge_envelope(req, envelope)

        # ── Management / dashboard / observability / SCIM / alerts /
        #    router explain / docs / unknown paths / hot-path method
        #    mismatches: in-process FastAPI ASGI bridge preserves the
        #    exact route, auth, RBAC, status and error contract. ─────────
        var envelope = bridge.handle_dashboard_request_mojo(
            method,
            url,
            body_text,
            req.headers.get("authorization"),
            req.headers.get("x-og-session"),
            req.headers.get("content-type"),
            id,
            req.headers.get("accept"),
            req.headers.get("x-og-ingest-token"),
            req.headers.get("x-goog-api-key"),
            req.headers.get("host"),
            req.headers.get("x-forwarded-proto"),
            req.headers.get("content-encoding"),
        )
        return _serve_bridge_envelope(req, envelope)


# ── App shell (/metrics interception + safety net) ──────────────────────────


comptime AppInner = Metrics[
    RateLimit[StructuredLogger[Compress[GatewayRoutes]]]
]


struct AppShell(Copyable, Defaultable, Handler, Movable):
    """Outermost application handler.

    Intercepts ``GET /metrics`` before the middleware stack and renders
    the flare ``Metrics`` registry as Prometheus text exposition, then
    appends ``opengateway_tokens_total`` from the Python bridge
    (``ENABLE_METRICS=false`` returns a coded 404 like FastAPI).
    Everything else delegates to the wrapped middleware + ``GatewayRoutes``
    stack. Request ids are owned by ``GatewayRoutes``; this shell stamps
    a fallback on responses that bypassed it (``/metrics``, panics).
    """

    var inner: AppInner

    def __init__(out self):
        self.inner = AppInner()

    def __init__(out self, var inner: AppInner):
        self.inner = inner^

    def serve(self, req: Request) raises -> Response:
        var route = classify_path(req.url)
        if route == ROUTE_METRICS and req.method == "GET":
            var id = _request_id(req)
            if not metrics_enabled(getenv("ENABLE_METRICS")):
                var disabled = _build_error(
                    404,
                    String(
                        '{"error": {"message": "Not Found", '
                        '"type": "invalid_request_error", "param": null, '
                        '"code": "not_found"}}'
                    ),
                )
                disabled.headers.set("x-og-error-code", "not_found")
                disabled.headers.set("x-should-retry", "false")
                _stamp_request_ids(disabled, id)
                return disabled^
            var body = self.inner.render()
            # Token totals are recorded in the bridge so the unary and
            # streaming paths share one counter. A bridge failure must
            # not hide flare's HTTP series.
            try:
                var extra = _render_bridge_token_metrics()
                body += extra
            except:
                pass
            var resp = ok(body)
            resp.headers.set(
                "Content-Type", "text/plain; version=0.0.4; charset=utf-8"
            )
            _stamp_request_ids(resp, id)
            return resp^

        var resp = self._serve_safely(req)
        _code_framework_error(resp)
        var id = resp.headers.get("x-request-id")
        if id.byte_length() == 0:
            id = _request_id(req)
        _stamp_request_ids(resp, id)
        return resp^

    def _serve_safely(self, req: Request) raises -> Response:
        try:
            var resp = self.inner.serve(req)
            return resp^
        except:
            return _internal_error_response()


# ── Server entry point ──────────────────────────────────────────────────────


def _env_int(name: String, default: Int) -> Int:
    """Read an integer environment variable, falling back to ``default``."""
    var raw = getenv(name)
    if raw.byte_length() == 0:
        return default
    try:
        return Int(raw)
    except Exception:
        return default


def serve(
    host: String = "0.0.0.0",
    port: Int = 8080,
    num_workers: Int = 4,
) raises:
    """Bind the HTTP server and block until shutdown.

    Middleware ordering (outside-in):

    - CatchPanic: convert any raise in the inner stack to a sanitised 500.
    - AppShell: intercept ``GET /metrics`` (and ``ENABLE_METRICS``) then
      delegate to the middleware stack; stamps a fallback request id.
    - Metrics: Prometheus counters / latency histogram for every
      non-``/metrics`` request, native and bridge alike.
    - RateLimit: token-bucket admission gate, tuned by
      ``RATE_LIMIT_RPS`` / ``RATE_LIMIT_BURST`` (0 = disabled).
    - StructuredLogger: one JSON-per-line log record per response,
      including the request id stamped by ``GatewayRoutes``.
    - Compress: gzip / brotli content negotiation on buffered bodies.
    - GatewayRoutes: request-id ownership, route dispatch, bridge calls
      and coded error handling for every endpoint.

    ``HTTP3_ENABLED=1`` raises loudly because flare's reactor-side h3
    driver is not integrated into ``serve()`` at the pinned commit.
    """
    if getenv("HTTP3_ENABLED").byte_length() > 0:
        raise Error(
            "opengateway: HTTP3_ENABLED is set but flare's reactor-"
            "side h3 driver is not yet integrated into serve() at the "
            "pinned commit. ADR-003 follow-up 6. Disable HTTP3_ENABLED "
            "(TLS over TCP still works) or upgrade opengateway's flare "
            "pin once the reactor integration lands upstream."
        )

    # Initialise CPython on the main thread before the startup guard runs;
    # the GIL is released again around the reactor loop below.
    var py = Python()
    # Refuse to bind with the known default/weak ROOT_KEY unless the
    # operator explicitly opted into insecure local-development defaults.
    _import_bridge().validate_startup_config()

    var routes = GatewayRoutes()
    var app = StructuredLogger(Compress(routes^))
    var limited = RateLimit(
        app^,
        rate_per_sec=_env_int("RATE_LIMIT_RPS", 0),
        burst=_env_int("RATE_LIMIT_BURST", 0),
    )
    var measured = Metrics(limited^)
    var stack = CatchPanic(AppShell(measured^))

    var addr = SocketAddr.parse(host + ":" + String(port))

    # TLS termination (ADR-003 follow-up 4): when TLS_CERT_FILE /
    # TLS_KEY_FILE are set, bind over HTTPS via flare's reactor-native
    # TLS state machine (``HttpServer.bind_tls`` + ``serve_tls``).
    var tls_cert = getenv("TLS_CERT_FILE")
    var tls_key = getenv("TLS_KEY_FILE")
    var tls_enabled = tls_cert.byte_length() > 0 and tls_key.byte_length() > 0

    var server: HttpServer
    if tls_enabled:
        var alpn = List[String]()
        alpn.append("http/1.1")
        server = HttpServer.bind_tls(addr, tls_cert, tls_key, alpn=alpn^)
        print(
            "opengateway (mojo): HTTPS on",
            String(addr),
            "with",
            String(num_workers),
            "workers",
        )
        var tls_py = Python()
        with GILReleased(tls_py):
            server.serve_tls(stack^)
        return

    server = HttpServer.bind(addr)
    print(
        "opengateway (mojo): listening on",
        String(addr),
        "with",
        String(num_workers),
        "workers",
    )
    # Release the GIL for the reactor's lifetime. The Mojo runtime
    # initialises CPython with the calling thread holding the GIL; if
    # main never releases, the Python-side daemon threads spawned by
    # the bridge (streaming pump) cannot schedule. Worker threads
    # re-acquire the GIL per bridge call via the interop layer.
    with GILReleased(py):
        server.serve(stack^, num_workers=num_workers)


def main() raises:
    # Loopback unless ``HOST`` says otherwise, so a local run is not exposed
    # to the network by default. The container image sets ``HOST=0.0.0.0``.
    var host = getenv("HOST")
    if host.byte_length() == 0:
        host = String("127.0.0.1")
    var port = _env_int("PORT", 8080)
    var workers = _env_int("WORKERS", 1)
    serve(host=host, port=port, num_workers=workers)
