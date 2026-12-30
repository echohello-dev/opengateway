# syntax=docker/dockerfile:1.7

ARG VERSION=0.1.0
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown


# ── Stage 1: build the Mojo static binary ────────────────────────────────────
# `max-nightly` provides the Mojo toolchain. flare is built from a pinned
# git tag via pixi-build so the image is reproducible.
FROM mambaorg/micromamba:2.0.5-ubuntu22.04 AS builder

USER root

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        git \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src

# Copy only what pixi needs to resolve the environment, then build.
COPY pixi.toml pixi.lock* ./
RUN micromamba install -y -n base -c https://conda.modular.com/max-nightly -c conda-forge pixi \
    && pixi install -e mojo \
    # Build flare's rustls QUIC cdylib while we have cargo in the env
    # (ADR-003 follow-up #6: HTTP/3 needs it). Cheap on repeat builds —
    # cargo's incremental + the script's atomic install only touch the
    # image when flare's rustls source or Cargo.lock changes.
    && pixi run -e mojo rustls-build \
    && pixi run -e mojo mojo build opengateway/mojo/main.mojo \
        -O3 -D ASSERT=none \
        -o /src/opengateway-mojo

# Copy the Python source the binary needs at runtime (provider
# adapters, auth, settings). The bridge imports them by package name.
COPY opengateway/ /src/opengateway/

# Strip Python bytecode caches from the bridge source so the runtime
# image is smaller (cpython will regenerate them on import).
RUN rm -rf /src/opengateway/__pycache__ \
    && find /src/opengateway -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true

# ── Stage 2: minimal runtime image ───────────────────────────────────────────
# The Python interpreter is the heaviest dep. ``python:3.12-slim`` is the
# smallest image that ships a libpython 3.12 the Mojo runtime can dlopen
# (the Mojo runtime was built against Python 3.12; 3.13+ renamed
# Py_NewRef → _Py_NewRef and breaks the symbol resolution).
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

# Install the Python dependencies the bridge imports at runtime
# (httpx / pydantic / asyncpg / redis / structlog / ...). Done before
# the source copy so the layer caches on pyproject.toml alone.
COPY pyproject.toml ./
RUN pip install --no-cache-dir --only-binary=:all: \
    fastapi "uvicorn[standard]" pydantic pydantic-settings \
    "httpx[http2]" structlog redis asyncpg prometheus-client python-dotenv \
    "cryptography>=43,<47" boto3

COPY --from=builder /src/opengateway /app/opengateway
COPY --from=builder /src/opengateway-mojo /usr/local/bin/opengateway-mojo
# Ship flare's TLS + rustls QUIC FFI cdylibs alongside the binary so
# both the cleartext-on-loopback default and a future HTTP/3 deploy
# have the right libs findable without rebuilding the image.
COPY --from=builder /opt/conda/lib/libflare_tls.so /usr/local/lib/ 2>/dev/null || \
    cp $(find /opt/conda -name libflare_tls.so -print -quit) /usr/local/lib/ 2>/dev/null || \
    echo "libflare_tls.so not found at expected path; image stays smaller"
COPY --from=builder $(find /opt/conda -name libflare_rustls_quic.so -print -quit) /usr/local/lib/ 2>/dev/null || \
    echo "libflare_rustls_quic.so not found; HTTP/3 deploys will need to install it"

# The Mojo binary locates the FFI .so's by canonical name (``libflare_tls``,
# ``libflare_rustls_quic``) and dlopens them lazily; ``/usr/local/lib`` is
# already on the default loader path so no extra LD_LIBRARY_PATH is
# needed. The Python bridge lives in /app/opengateway; the binary
# imports ``opengateway.mojo_bridge`` which transitively imports
# ``opengateway.providers.*`` — so PYTHONPATH must include /app.
ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    PYTHONDONTWRITEBYTECODE=1 \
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

# The Mojo binary prints "listening on <addr>" then blocks in the
# reactor loop until SIGTERM. SIGINT also works (flare installs a
# graceful drain handler).
ENTRYPOINT ["/usr/local/bin/opengateway-mojo"]
CMD []