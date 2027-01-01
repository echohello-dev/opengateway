# syntax=docker/dockerfile:1.7
#
# pixi.toml resolves Mojo for linux-64 only. On an arm64 host, build and run
# with ``--platform linux/amd64``.

ARG VERSION=0.1.0
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown


# ── Stage 1: build the Mojo static binary ────────────────────────────────────
# Same recipe as the CI Mojo job. pixi stays on 0.70.x because newer releases
# cannot solve the mojo environment at flare's build backend pin.
FROM ghcr.io/prefix-dev/pixi:0.70.2 AS builder

# git fetches the pinned flare source. gcc links the Mojo binary.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git gcc libc6-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src

# Resolve the environment first so a source change does not redo it.
COPY pixi.toml ./
RUN pixi install -e mojo \
    # Build flare's rustls QUIC cdylib while we have cargo in the env
    # (ADR-003 follow-up #6: HTTP/3 needs it).
    && pixi run -e mojo rustls-build

# Copy the Python source the binary needs at runtime (provider adapters,
# auth, settings) before building; the bridge imports them by package name.
COPY opengateway/ opengateway/
RUN pixi run -e mojo mojo build -I . opengateway/mojo/main.mojo \
        -O3 -D ASSERT=none -o /src/opengateway-mojo

# Strip Python bytecode caches from the bridge source so the runtime image is
# smaller (cpython will regenerate them on import).
RUN rm -rf /src/opengateway/__pycache__ \
    && find /src/opengateway -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true

# Collect the shared libraries the binary needs from the pixi environment,
# plus flare's TLS wrapper, which it loads at runtime.
RUN lib=/src/.pixi/envs/mojo/lib \
    && mkdir -p /out/mojo /out/flare/lib \
    && ldd opengateway-mojo \
        | awk -v prefix="$lib/" 'index($3, prefix) == 1 { print $3 }' \
        | xargs -I{} cp -L {} /out/mojo/ \
    && cp -L "$lib/libflare_tls.so" "$lib/libssl.so.3" "$lib/libcrypto.so.3" /out/flare/lib/

# ── Stage 2: minimal runtime image ───────────────────────────────────────────
# The binary loads this image's libpython at startup. ``python:3.12-slim`` is
# the smallest image that ships a libpython 3.12 the Mojo runtime can dlopen
# (the Mojo runtime was built against Python 3.12; 3.13+ breaks the symbol
# resolution).
FROM python:3.12-slim AS runtime

ARG VERSION
ARG VCS_REF
ARG BUILD_DATE
LABEL org.opencontainers.image.title="OpenGateway" \
      org.opencontainers.image.description="OpenAI-compatible AI gateway" \
      org.opencontainers.image.url="https://github.com/echohello-dev/opengateway" \
      org.opencontainers.image.source="https://github.com/echohello-dev/opengateway" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}"

WORKDIR /app

# Python dependencies the bridge imports at runtime. Installed before the
# source copy so the layer caches on this list alone.
RUN pip install --no-cache-dir --only-binary=:all: \
    fastapi "uvicorn[standard]" pydantic pydantic-settings \
    "httpx[http2]" structlog redis asyncpg prometheus-client python-dotenv \
    "cryptography>=43,<47" boto3

COPY --from=builder /out/mojo /opt/mojo/lib
# flare looks for its wrappers in ``$CONDA_PREFIX/lib``.
COPY --from=builder /out/flare /opt/flare
COPY --from=builder /src/opengateway-mojo /usr/local/bin/opengateway-mojo
COPY --from=builder /src/opengateway /app/opengateway

# HOST is 0.0.0.0 so a published port reaches the server. The binary itself
# defaults to loopback. SSL_CERT_FILE points whichever OpenSSL gets loaded at
# this image's CA bundle.
ENV LD_LIBRARY_PATH=/opt/mojo/lib \
    CONDA_PREFIX=/opt/flare \
    MOJO_PYTHON_LIBRARY=/usr/local/lib/libpython3.12.so.1.0 \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    HOST=0.0.0.0 \
    PORT=8080 \
    HOME=/tmp \
    TMPDIR=/tmp

# Match the non-root UID/GID the chart and ADR-012 expect (1000:1000).
RUN groupadd -g 1000 appgroup \
    && useradd -m -u 1000 -g 1000 -s /usr/sbin/nologin appuser \
    && chown -R 1000:1000 /app
USER 1000:1000

EXPOSE 8080

# Liveness hint for plain Docker/Compose. Kubernetes uses the chart's
# httpGet probes instead.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import json,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2); assert r.status == 200 and json.loads(r.read()).get('status') == 'ok'"

# The Mojo binary prints "listening on <addr>" then blocks in the reactor loop
# until SIGTERM. SIGINT also works (flare installs a graceful drain handler).
ENTRYPOINT ["/usr/local/bin/opengateway-mojo"]
CMD []
