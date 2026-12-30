"""OpenGateway Mojo entry point — single static-binary deployment.

Hosts the OpenAI-compatible ``/v1/chat/completions`` endpoint on top of
flare v0.9. Transport, routing, request-id propagation, structured
logging, content negotiation, panic safety, and graceful drain are all
native to flare.

Provider HTTP calls, auth validation, and request-shape validation live
in the Python bridge (``opengateway.mojo_bridge``). The boundary is a
single synchronous function call (``bridge.handle_chat_completions``)
that authenticates, parses and dispatches, returning an envelope dict.
For ``stream: true`` the bridge spawns a background pump thread that
feeds OpenAI-shaped SSE frames into a bounded queue; the Mojo reactor
pulls one frame per writable edge through the ``PythonQueueSource``
``ChunkSource`` below, with the queue's maxsize coupling upstream reads
to downstream drain.

Run:

    pixi run -e mojo mojo run opengateway/mojo/main.mojo

or build a static binary for production:

    pixi run -e mojo mojo build opengateway/mojo/main.mojo \\
        -O3 -D ASSERT=none -o dist-mojo/opengateway-mojo
"""
from std.collections import Optional
from std.os import getenv
from std.time import perf_counter_ns

from flare.prelude import (
    CatchPanic,
    Compress,
    HttpServer,
    Request,
    RequestId,
    Response,
    Router,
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
from std.python._cpython import GILReleased


# ── Bridge (lazily imported Python module) ──────────────────────────────────


@always_inline
def _import_bridge() raises -> PythonObject:
    return Python.import_module("opengateway.mojo_bridge")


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
    """Give flare-generated errors the ADR-005 coded envelope.

    flare's ``RateLimit`` (429) and ``Router`` (404 / 405) answer before
    any bridge code runs, with an empty or plain-text body. Bridge
    errors are already JSON and pass through untouched. The bodies
    match ``opengateway.errors.openai_error_body``.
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
    """Coded 500 envelope for an exception raised inside the stack.

    ``CatchPanic`` sits outside ``AppShell`` and answers with plain text,
    which would skip both the error code and the request-id headers.
    Catching here first keeps the ADR-005 contract on panics too.
    """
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
        while True:
            if cancel.cancelled():
                try:
                    _ = self.handle.cancel()
                except:
                    pass
                return Optional[List[UInt8]]()
            var result = self.handle.next_chunk(0.5)
            var code = Int(py=result[0])
            if code == 2:
                return Optional[List[UInt8]]()
            var frame = String(py=result[1])
            if frame.byte_length() == 0:
                continue
            return Optional[List[UInt8]](_string_to_bytes(frame))


def _serve_bridge_envelope(req: Request, envelope: PythonObject) raises -> Response:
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


# ── App shell (/metrics interception + typed stack alias) ───────────────────


comptime AppInner = Metrics[
    RateLimit[StructuredLogger[Compress[RequestId[Router]]]]
]


struct AppShell(Copyable, Defaultable, Handler, Movable):
    """Outermost application handler.

    Intercepts ``GET /metrics`` before the middleware stack and renders
    the ``Metrics`` registry as Prometheus text exposition, then appends
    ``opengateway_tokens_total`` from the Python bridge. Everything
    else delegates to the wrapped stack.

    On the way out it stamps the three request-id headers on every
    response (ADR-005 §5) and gives flare-generated 404 / 405 / 429
    responses the coded error envelope.

    The registry is shared across worker copies (the middleware holds
    it as a heap address), so ``/metrics`` reports process-wide
    counters; increments are non-atomic under ``num_workers > 1``,
    which is acceptable for counters and documented in ADR-003.
    """

    var inner: AppInner

    def __init__(out self):
        self.inner = AppInner()

    def __init__(out self, var inner: AppInner):
        self.inner = inner^

    def serve(self, req: Request) raises -> Response:
        var resp = self._serve_safely(req)
        _code_framework_error(resp)
        _set_request_ids(req, resp)
        return resp^

    def _serve_safely(self, req: Request) raises -> Response:
        try:
            var resp = self._serve(req)
            return resp^
        except:
            return _internal_error_response()

    def _serve(self, req: Request) raises -> Response:
        var bridge = _import_bridge()
        if (
            req.url == "/dashboard"
            or req.url == "/dashboard?"
            or req.url.startswith("/dashboard/")
            or req.url == "/admin/v1"
            or req.url == "/admin/v1?"
            or req.url.startswith("/admin/v1/")
            or req.url == "/observability"
            or req.url == "/observability?"
            or req.url.startswith("/observability/")
        ):
            var dashboard_envelope = bridge.handle_dashboard_request(
                req.method,
                req.url,
                req.text(),
                req.headers.get("authorization"),
                req.headers.get("x-og-session"),
                req.headers.get("content-type"),
                req.headers.get("x-request-id"),
            )
            return _serve_bridge_envelope(req, dashboard_envelope)
        if req.url == "/v1/limits" or req.url.startswith("/v1/limits?"):
            var limits_envelope = bridge.handle_limits(
                req.headers.get("authorization")
            )
            var limits_status = Int(py=limits_envelope["status"])
            var limits_body = String(py=limits_envelope["body"])
            if limits_status == 200:
                var limits_ok = _ok_json_from_string(limits_body)
                _apply_headers(limits_ok, limits_envelope)
                return limits_ok^
            var limits_err = _build_error(limits_status, limits_body)
            _apply_headers(limits_err, limits_envelope)
            return limits_err^
        if (
            req.url == "/v1/responses"
            or req.url.startswith("/v1/responses/")
            or req.url == "/v1/messages"
            or req.url.startswith("/v1/messages/")
            or req.url.startswith("/v1/messages?")
            or req.url.startswith("/upload/")
            or req.url == "/v1/files"
            or req.url.startswith("/v1/files/")
            or req.url.startswith("/v1/files?")
            or (req.url.startswith("/v1/models/") and req.method != "GET")
            or (req.method != "GET" and (req.url == "/v1/models" or req.url.startswith("/v1/models?")))
        ):
            var envelope = bridge.handle_http_request_mojo(
                req.method,
                req.url,
                req.text(),
                req.headers.get("authorization"),
                req.headers.get("x-api-key"),
                req.headers.get("x-goog-api-key"),
                req.headers.get("anthropic-version"),
                req.headers.get("anthropic-beta"),
                req.headers.get("x-og-fidelity"),
                req.headers.get("content-type"),
                req.headers.get("x-request-id"),
                req.headers.get("x-og-trace"),
                req.headers.get("x-og-trace-text"),
                req.headers.get("x-og-session-id"),
                req.headers.get("x-og-project"),
                req.headers.get("x-og-tags"),
                req.headers.get("x-og-provider"),
                req.headers.get("x-og-provider-order"),
                req.headers.get("x-og-max-attempts"),
            )
            return _serve_bridge_envelope(req, envelope)
        if req.method == "GET" and (
            req.url == "/v1/models"
            or req.url.startswith("/v1/models/")
            or req.url.startswith("/v1/models?")
        ):
            var envelope = bridge.handle_models_request(
                req.url,
                req.headers.get("authorization"),
                req.headers.get("x-goog-api-key"),
            )
            return _serve_bridge_envelope(req, envelope)
        if req.url == "/metrics":
            var body = self.inner.render()
            # Token totals are recorded in the bridge so the unary and
            # streaming paths share one counter. A bridge failure must
            # not hide flare's HTTP series.
            try:
                var extra = String(py=_import_bridge().render_token_metrics())
                body += extra
            except:
                pass
            var resp = ok(body)
            resp.headers.set(
                "Content-Type", "text/plain; version=0.0.4; charset=utf-8"
            )
            return resp^
        return self.inner.serve(req)


def _set_request_ids(req: Request, mut resp: Response) raises:
    """Same id on ``x-request-id``, ``request-id`` and ``x-og-request-id``.

    Prefers the id flare's ``RequestId`` already set (an echoed inbound
    ``X-Request-Id`` or its generated ``req-<ns>``). Responses that never
    reached ``RequestId`` (``/metrics``, flare's 429) fall back to the
    inbound header, then a fresh ``req-<ns>``.
    """
    var id = resp.headers.get("x-request-id")
    if id.byte_length() == 0:
        id = req.headers.get("x-request-id")
    if id.byte_length() == 0:
        id = String("req-") + String(perf_counter_ns())
    resp.headers.set("X-Request-Id", id)
    resp.headers.set("Request-Id", id)
    resp.headers.set("X-OG-Request-Id", id)


# ── Routes ──────────────────────────────────────────────────────────────────


def health(req: Request) raises -> Response:
    var resp = ok('{"status":"ok"}\n')
    resp.headers.set("Content-Type", "application/json")
    return resp^


def chat_completions(req: Request) raises -> Response:
    """OpenAI-compatible chat completions — dispatch + SSE.

    The bridge owns the whole request pipeline in a fixed order:
    authenticate (before the body is parsed), parse, validate, resolve
    the model, then dispatch. It returns an envelope
    ``{"status", "body", "headers"}`` for JSON responses, or
    ``{"status": 200, "handle": StreamHandle, "headers"}`` for streams,
    so the Mojo layer never catches Python exceptions and both servers
    share one error taxonomy (ADR-005).
    """
    var auth_header = req.headers.get("authorization")
    var fidelity_header = req.headers.get("x-og-fidelity")
    var bridge = _import_bridge()
    var envelope = bridge.handle_chat_completions(
        req.text(),
        auth_header,
        fidelity_header,
        req.headers.get("x-request-id"),
        req.headers.get("x-og-trace"),
        req.headers.get("x-og-trace-text"),
        req.headers.get("x-og-session-id"),
        req.headers.get("x-og-project"),
        req.headers.get("x-og-tags"),
        req.headers.get("x-og-provider"),
        req.headers.get("x-og-provider-order"),
    )
    var status = Int(py=envelope["status"])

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


def _env_int(name: String, default: Int) -> Int:
    """Read an integer environment variable, falling back to ``default``."""
    var raw = getenv(name)
    if raw.byte_length() == 0:
        return default
    try:
        return Int(raw)
    except Exception:
        return default


# ── Server entry point ──────────────────────────────────────────────────────


def serve(
    host: String = "0.0.0.0",
    port: Int = 8080,
    num_workers: Int = 4,
) raises:
    """Bind the HTTP server and block until shutdown.

    Middleware ordering (outside-in):

    - CatchPanic: convert any raise in the inner stack to a sanitised 500.
    - AppShell: intercept ``GET /metrics`` and render the registry;
      everything else delegates inward.
    - Metrics: Prometheus counters / latency histogram for every
      request, including rate-limit 429s.
    - RateLimit: token-bucket admission gate, tuned by
      ``RATE_LIMIT_RPS`` / ``RATE_LIMIT_BURST`` (0 = disabled).
      Approximately global across workers (shared atomic cell).
    - StructuredLogger: one JSON-per-line log record per response.
    - Compress: gzip / brotli content negotiation on buffered bodies.
      Streaming responses pass through untouched (``len(resp.body)``
      is zero when ``body_stream`` is set, below the 1024-byte
      minimum).
    - RequestId: inject / propagate ``X-Request-Id``; close to the
      router so the id propagates through every header + log line.
    - Router: the application dispatcher.

    ``HTTP3_ENABLED=1`` was planned to bind a UDP/QUIC listener in
    addition to the TCP/TLS one, but the flare reactor-side h3 driver
    (the one ``tick_http3_once`` / ``pump_http3_handler_once`` /
    ``emit_http3_response`` test helpers expose) is not yet integrated
    into ``serve()`` at the pinned commit, so binding without driving
    the socket would silently accept no packets. We surface a clear
    error instead. See ADR-003 follow-up 6.
    """
    # Guard for ADR-003 #6: HTTP3_ENABLED was wired to bind_with_http3
    # in an earlier iteration, but at the pinned flare commit the
    # reactor's main ``serve()`` does not drive the h3 UDP loop
    # (``tick_http3_once`` / ``pump_http3_handler_once`` are test-only
    # entry points). The HTTP/3 listener exists on ``bind`` but never
    # processes datagrams. Refuse loudly rather than bind a port that
    # silently accepts nothing -- a flapping h3 path is worse than a
    # documented "pending upstream integration".
    if getenv("HTTP3_ENABLED").byte_length() > 0:
        raise Error(
            "opengateway: HTTP3_ENABLED is set but flare's reactor-"
            "side h3 driver is not yet integrated into serve() at the "
            "pinned commit. ADR-003 follow-up 6. Disable HTTP3_ENABLED "
            "(TLS over TCP still works) or upgrade opengateway's flare "
            "pin once the reactor integration lands upstream."
        )

    # Refuse to bind with the known default/weak ROOT_KEY unless the
    # operator explicitly opted into insecure local-development defaults.
    _import_bridge().validate_startup_config()

    var router = Router()
    router.get("/health", health)
    router.post("/v1/chat/completions", chat_completions)

    var app = StructuredLogger(Compress(RequestId(router^)))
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
    # TLS state machine (``HttpServer.bind_tls`` + ``serve_tls``). The
    # plain reactor remains the default for deployments that terminate
    # TLS at the edge LB.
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
    var py = Python()
    with GILReleased(py):
        server.serve(stack^, num_workers=num_workers)


def main() raises:
    var host = getenv("HOST")
    if host.byte_length() == 0:
        host = String("127.0.0.1")
    var port = _env_int("PORT", 8080)
    var workers = _env_int("WORKERS", 1)
    serve(host=host, port=port, num_workers=workers)
