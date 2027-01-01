# Contributing to OpenGateway

Thank you for considering contributing to OpenGateway. This project is MIT-licensed and all contributions are welcome.

## Getting Started

```bash
# Clone the repository
git clone https://github.com/echohello-dev/opengateway.git
cd opengateway

# Install Python dependencies
uv pip install -e ".[dev]"

# (Optional) Install pixi for the Mojo (flare) variant
curl -fsSL https://pixi.sh/install.sh | sh
pixi install -e mojo

# Run Python tests
pytest

# Run Mojo tests
pixi run -e mojo bash scripts/mojo-test.sh
# (Mojo 1.0.0b2 has no `mojo test` subcommand; each test file is runnable)

# Lint everything
ruff check .
ruff format .
mypy opengateway/

# Start the FastAPI gateway
opengateway

# Start the Mojo (flare) gateway
pixi run -e mojo mojo run opengateway/mojo/main.mojo
```

### Workspace checks

Use Node.js 24 and Python 3 to run the workspace lint and browser tests.

```bash
npm ci
npm run lint:workspace
npx playwright install --only-shell chromium
npm run test:workspace
```

GitHub runs these checks alongside the Python matrix as part of the required `CI` check on `main`.

## Code Style

- Python 3.11+ with type hints
- Mojo nightly + pixi for the Mojo (flare) variant
- Formatting with `ruff format` (Python) and `mojo format` (Mojo)
- Type checking with `mypy` (Python) — Mojo types are compiler-checked
- Maximum line length: 100 characters

## Architecture

OpenGateway ships **two HTTP servers** that implement the same OpenAI-compatible contract:

1. **Mojo + flare server** (`opengateway/mojo/main.mojo`), default, Mojo, static binary.
2. **FastAPI server** (`opengateway/main.py`), opt-in dev path, Python, asyncio.

Both delegate provider calls to the same Python adapters
(`opengateway/providers/`). The Mojo server uses the PythonObject
bridge (`opengateway/mojo_bridge/`) to call into Python for auth,
validation, and upstream dispatch.

When adding a new feature:

- **Provider adapters, DB access, observability** → Python (shared between both servers).
- **HTTP routes, middleware, response shapes** → both servers, kept thin and delegating.
- **Pure hot-path logic that benefits from Mojo** (token counting, routing scores) → Mojo, with the Python side as a fallback.

See [docs/architecture.md](docs/architecture.md) and
[ADR-002](adr/002-mojo-api-surface.md) for the full layering
rationale.

### Repository layout

```
opengateway/
├── opengateway/
│   ├── main.py              # FastAPI server (opt-in dev path)
│   ├── metrics.py           # FastAPI Prometheus scrape
│   ├── auth.py              # Virtual key + root key auth
│   ├── config.py            # Settings via pydantic-settings (RouteRule, ROUTES_JSON)
│   ├── keys.py              # API key generator (sk-og-{token})
│   ├── router.py            # Model-to-provider routing (Python)
│   ├── providers/           # Provider adapters (called by the bridge)
│   │   ├── base.py
│   │   ├── openai.py
│   │   └── anthropic.py     # native Anthropic Messages adapter
│   ├── mojo/                # Mojo server on flare, default deployment
│   │   ├── main.mojo        # flare HTTP server + middleware stack
│   │   ├── routes.mojo      # Route classifier (transport routing)
│   │   ├── test_routes.mojo # Mojo-side classifier tests
│   │   └── __init__.mojo
│   └── mojo_bridge/         # Python side of the Mojo bridge
│       ├── auth.py
│       ├── chat.py
│       ├── stream.py
│       ├── db.py            # Postgres virtual key store
│       ├── ratelimit.py     # Redis sliding-window rate limiter
│       └── routing.py       # ROUTES_JSON resolution + fallback orchestration
├── tests/                   # pytest suite + mock_upstream.py
├── docs/                    # architecture.md, configuration.md, release-process.md
├── adr/                     # Architecture Decision Records
├── pyproject.toml           # Python package config
├── pixi.toml                # Mojo environment config
├── Dockerfile               # Container build
└── docker-compose.yml       # Local dev stack (Postgres + Redis + gateway)
```

## Pull Request Process

1. Ensure your code passes all tests and linting (`ruff`, `mypy`,
   `pytest`, `bash scripts/mojo-test.sh`)
2. Update documentation if needed (`docs/`, `README.md`, `adr/`)
3. Open a pull request with a clear description
4. Use [Conventional Commits](https://www.conventionalcommits.org/)
   for commit messages — release-please uses them to drive versioning
   and changelogs. See [docs/release-process.md](docs/release-process.md).

## Commit Message Format

```
<type>(<scope>): <description>

[optional body]

[optional footer(s)]
```

Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`,
`build`, `ci`, `chore`, `revert`. Breaking changes add a `!` after
the type/scope and a `BREAKING CHANGE:` footer.


## Mojo build environment notes

- Use `pixi install -e mojo` once. The pinned toolchain is Mojo `1.0.0b2`,
  which predates the `mojo test` command; run tests with
  `pixi run -e mojo bash scripts/mojo-test.sh` or
  `mojo -I . opengateway/mojo/test_routes.mojo`.
- Build the default production server with
  `pixi run -e mojo mojo build -I . opengateway/mojo/main.mojo -O3 -D ASSERT=none -o dist-mojo/opengateway-mojo`.
  A warm `.pixi/envs/mojo` that already has the flare package (and its
  prebuilt `libsimdjson_wrapper.so`) compiles without rebuilding flare.
- If a cold `pixi install` fails while compiling flare's Rust/simdjson
  wrapper with `simdjson.h: std::inserter` missing, the env likely picked
  an older simdjson header that did not include `<iterator>` before using
  `std::inserter` (simdjson 4.6.6 includes it) or the wrapper is stale.
  Re-run `.pixi/envs/mojo/lib/mojo/json/cpu/simdjson_ffi/build.sh`, or
  add `-include iterator` to the `clang++`/`g++` invocation in that
  script, then rebuild. Do not check in `.pixi/`; it is gitignored.
