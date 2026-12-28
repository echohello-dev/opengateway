# syntax=docker/dockerfile:1.7
#
# pixi.toml resolves Mojo for linux-64 only. On an arm64 host, build and run
# with ``--platform linux/amd64``.

# ── Stage 1: build the Mojo binary ───────────────────────────────────────────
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
RUN pixi install -e mojo

COPY opengateway/ opengateway/
RUN pixi run -e mojo mojo build opengateway/mojo/main.mojo \
        -O3 -D ASSERT=none -o /src/opengateway-mojo

# Collect the shared libraries the binary needs from the pixi environment,
# plus flare's TLS wrapper, which it loads at runtime.
RUN lib=/src/.pixi/envs/mojo/lib \
    && mkdir -p /out/mojo /out/flare/lib \
    && ldd opengateway-mojo \
        | awk -v prefix="$lib/" 'index($3, prefix) == 1 { print $3 }' \
        | xargs -I{} cp -L {} /out/mojo/ \
    && cp -L "$lib/libflare_tls.so" "$lib/libssl.so.3" "$lib/libcrypto.so.3" /out/flare/lib/

# ── Stage 2: minimal runtime image ───────────────────────────────────────────
# The binary loads this image's libpython at startup.
FROM python:3.12-slim AS runtime

WORKDIR /app

# Python dependencies the bridge imports at runtime. Installed before the
# source copy so the layer caches on this list alone.
RUN pip install --no-cache-dir --only-binary=:all: \
    fastapi "uvicorn[standard]" pydantic pydantic-settings \
    "httpx[http2]" structlog redis asyncpg prometheus-client python-dotenv

COPY --from=builder /out/mojo /opt/mojo/lib
# flare looks for its wrappers in ``$CONDA_PREFIX/lib``.
COPY --from=builder /out/flare /opt/flare
COPY --from=builder /src/opengateway-mojo /usr/local/bin/opengateway-mojo
COPY opengateway/ /app/opengateway/

# HOST is 0.0.0.0 so a published port reaches the server. The binary itself
# defaults to loopback. SSL_CERT_FILE points whichever OpenSSL gets loaded at
# this image's CA bundle.
ENV LD_LIBRARY_PATH=/opt/mojo/lib \
    CONDA_PREFIX=/opt/flare \
    MOJO_PYTHON_LIBRARY=/usr/local/lib/libpython3.12.so.1.0 \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    HOST=0.0.0.0 \
    PORT=8080

RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

# The Mojo binary prints "listening on <addr>" then blocks in the reactor loop
# until SIGTERM. SIGINT also works (flare installs a graceful drain handler).
ENTRYPOINT ["/usr/local/bin/opengateway-mojo"]
