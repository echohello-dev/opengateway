# Hot-path caching and performance notes

Request handling used to rebuild the model catalogue and router definitions
from settings on every `resolve_route` call and re-read/re-parse key-pool
configuration on each provider credential resolution. These are now cached
per process:

- **Settings** (`get_settings`) remain an `lru_cache` snapshot; call
  `reload_settings()` to clear it and all derived caches atomically.
- **Catalogue** (`get_catalogue`) is cached by settings identity and a
  monotonic hot-path generation. `build_catalogue` remains available when a
  fresh uncached snapshot is explicitly wanted.
- **Router/strategy definitions** (`load_router_definitions`,
  `load_strategy_definitions`) are cached the same way; runtime control-plane
  mutations (`create_*`, `update_*`, `delete_*`, built-in state, provider
  order overrides, workspace policy/transition hooks) bump the generation.
- **Route resolution** (`resolve_route`) caches the resolved `RouteRule` and
  provider module per model/default-module/settings/generation.
- **Parsed key pools** are cached on the credential service path and cleared
  on credential create/delete or explicit invalidation.

Cache entries hold a strong reference to the settings snapshot they were built
from, so `get_settings.cache_clear()` cannot cause stale hits through Python
object-id reuse. Invalidation swaps the generation; readers either obtain the
previous complete snapshot or rebuild the next one, never a half-updated
combined snapshot. A concurrent reader/invalidator regression test covers this
contract.

## Benchmark

Run `PYTHONPATH=. pixi run python scripts/bench_hotpath.py` for indicative local numbers
(10 configured routes, 2000 loops). Typical development-laptop results are
roughly:

| Operation | Uncached | Cached |
|---|---|---|
| `build_catalogue` / `get_catalogue` | ~137 µs | ~1.9 µs |
| `load_router_definitions` | ~272 µs | ~0.4 µs |
| `get_settings` | n/a | ~0.02 µs |
| `resolve_route` | fresh catalogue + router eval | ~0.5 µs |

Numbers vary by machine and route count; treat the order-of-magnitude gap as
the point and use the tests, not timing assertions, for CI.

## Invalidation hooks

- `opengateway.hotpath.invalidate_hotpath_caches()` bumps the generation and
  runs registered invalidators (for example the parsed key-pool cache).
- `opengateway.config.reload_settings()` clears the settings cache and calls
  the invalidation hook.
- Control-plane strategy/router mutation helpers and workspace policy
  update/pause/archive/restore call the hook; provider credential
  save/delete call it through the credential service.
- Deployment-wide config changes (environment/file reload) should call
  `reload_settings()` in the process serving traffic.
