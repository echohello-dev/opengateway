"""OpenGateway Mojo entry point — single static-binary deployment.

Hosts the OpenAI-compatible ``/v1/chat/completions`` endpoint on top of
flare v0.9. Transport, routing, request-id propagation, structured
logging, content negotiation, panic safety, and graceful drain are all
native to flare.

Provider HTTP calls, auth validation, and request-shape validation live
in the Python bridge (``opengateway.mojo_bridge``). The boundary for the
non-streaming path is a single synchronous function call
(``bridge.handle_chat``) that returns an envelope dict. The streaming
path (``stream: true``) calls ``bridge.handle_chat_stream``, which
spawns a background pump thread that feeds OpenAI-shaped SSE frames
into a bounded queue; the Mojo reactor pulls one frame per writable
edge through the ``PythonQueueSource`` ``ChunkSource`` below, with the
queue's maxsize coupling upstream reads to downstream drain.

Run:

    pixi run -e mojo mojo run opengateway/mojo/main.mojo

or build a static binary for production:

    pixi run -e mojo mojo build opengateway/mojo/main.mojo \\
        -O3 -D ASSERT=none -o dist-mojo/opengateway-mojo
"""
from std.collections import Optional
from std.os import getenv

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
from std.python._cpython import GILAcquired, GILReleased


# ── GIL ─────────────────────────────────────────────────────────────────────
#
# ``serve`` releases the GIL, so every handler path that touches Python has to
# take it with ``GILAcquired``. Calling CPython without it segfaults.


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


@always_inline
def _json_loads(text: String) raises -> PythonObject:
    return Python.import_module("json").loads(text)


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


def _json_error(status: Int, kind: String, message: String) raises -> Response:
    var py_json = Python.import_module("json")
    var body = py_json.dumps(
        Python.dict(error=Python.dict(message=message, type=kind))
    )
    return _build_error(status, String(body))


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
        with GILAcquired(Python()):
            return self._next_locked(cancel)

    def _next_locked(
        mut self, cancel: Cancel
    ) raises -> Optional[List[UInt8]]:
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
        if req.url == "/metrics":
            var body = self.inner.render()
            # Token totals are recorded in the bridge so the unary and
            # streaming paths share one counter. A bridge failure must
            # not hide flare's HTTP series.
            try:
                with GILAcquired(Python()):
                    var extra = String(
                        py=_import_bridge().render_token_metrics()
                    )
                    body += extra
            except:
                pass
            var resp = ok(body)
            resp.headers.set(
                "Content-Type", "text/plain; version=0.0.4; charset=utf-8"
            )
            return resp^
        return self.inner.serve(req)


# ── Routes ──────────────────────────────────────────────────────────────────


def health(req: Request) raises -> Response:
    var resp = ok('{"status":"ok"}\n')
    resp.headers.set("Content-Type", "application/json")
    return resp^


def chat_completions(req: Request) raises -> Response:
    """Hold the GIL while the handler runs.

    The work is in a separate function so that its Python objects are all
    dropped before the GIL is released.
    """
    with GILAcquired(Python()):
        return _chat_completions_locked(req)


def _chat_completions_locked(req: Request) raises -> Response:
    """OpenAI-compatible chat completions — dispatch + SSE.

    Auth runs before the body is read, so an unauthenticated caller gets
    401 whatever it sent and cannot probe which models are routed.

    Both variants share the same auth / validation path. Non-streaming
    returns the bridge envelope mapped onto an HTTP response; streaming
    (``stream: true``) starts the bridge pump thread and serves the
    queue through ``stream_response`` with the canonical SSE headers.

    The Mojo layer never catches Python exceptions: the bridge returns
    an envelope ``{"status": <int>, "body": <json str>}`` (or
    ``{"status": 200, "handle": StreamHandle}`` for streaming) that maps
    cleanly onto an HTTP response.
    """
    var auth_header = req.headers.get("authorization")
    var bridge = _import_bridge()
    var gate = bridge.check_authorization(auth_header)
    var gate_status = Int(py=gate["status"])
    if gate_status != 200:
        return _build_error(gate_status, String(py=gate["body"]))

    var body_text = req.text()
    if body_text.byte_length() == 0:
        return _json_error(400, "invalid_request_error", "empty request body")

    # An exception left to escape here takes the whole process down.
    var payload: PythonObject
    try:
        # Decode strictly: ``req.text()`` lets invalid UTF-8 through, which
        # FastAPI rejects.
        payload = _json_loads(String(from_utf8=Span(req.body)))
    except:
        return _json_error(
            400, "invalid_request_error", "request body must be a JSON object"
        )
    if not _has_key(payload, "model"):
        return _json_error(400, "invalid_request_error", "missing field: model")
    if not _has_key(payload, "messages"):
        return _json_error(
            400, "invalid_request_error", "missing field: messages"
        )

    var model = String(py=payload["model"])
    # Ask the bridge so ROUTES_JSON is applied before the prefix table.
    # A routed model with no legacy prefix used to die here as
    # "unknown model".
    var provider_module = String(py=bridge.resolve_provider_module(model))
    if provider_module == "":
        return _json_error(
            400, "invalid_request_error", "unknown model: " + model
        )

    if _wants_stream(payload):
        var stream_env = bridge.handle_chat_stream(
            payload, auth_header, provider_module
        )
        var stream_status = Int(py=stream_env["status"])
        if stream_status != 200:
            return _build_error(
                stream_status, String(py=stream_env["body"])
            )
        var source = PythonQueueSource(stream_env["handle"])
        var resp = stream_response[PythonQueueSource](source^, 200)
        resp.headers.set("Content-Type", "text/event-stream")
        resp.headers.set("Cache-Control", "no-cache")
        resp.headers.set("X-Accel-Buffering", "no")
        return resp^

    var envelope = bridge.handle_chat(payload, auth_header, provider_module)

    var status = Int(py=envelope["status"])
    var body_json = String(py=envelope["body"])
    if status == 200:
        return _ok_json_from_string(body_json)
    return _build_error(status, body_json)


@always_inline
def _wants_stream(payload: PythonObject) raises -> Bool:
    if not _has_key(payload, "stream"):
        return False
    var s = String(py=payload["stream"])
    return s == "True" or s == "true"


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
    # the bridge (streaming pump) cannot schedule. Handlers take it
    # back with ``GILAcquired``.
    var py = Python()
    with GILReleased(py):
        server.serve(stack^, num_workers=num_workers)


def main() raises:
    # Loopback unless ``HOST`` says otherwise, so a local run is not exposed
    # to the network by default. The container image sets ``HOST=0.0.0.0``.
    var host = getenv("HOST")
    if host.byte_length() == 0:
        host = "127.0.0.1"
    serve(host=host, port=_env_int("PORT", 8080), num_workers=1)