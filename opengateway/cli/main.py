"""The ``og`` CLI entry point (ADR-011 / issue #144)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import quote

import httpx

from opengateway.cli.client import (
    EXIT_AUTH,
    EXIT_CODES,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    ApiClient,
    CliError,
    UsageError,
    validate_base_url,
)
from opengateway.cli.guide import guide_payload
from opengateway.cli.masking import mask_data
from opengateway.cli.profile import (
    Profile,
    delete_profile,
    get_profile,
    list_profiles,
    save_profile,
)
from opengateway.cli.registry import COMMANDS, CommandSpec, OptionSpec

SCHEMA_VERSION = 1
DEFAULT_URL = "http://127.0.0.1:8080"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


def _parse_bool(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "y", "on"}:
        return True
    if lowered in {"0", "false", "no", "n", "off"}:
        return False
    raise argparse.ArgumentTypeError("expected true or false")


def _parse_json_arg(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc}") from exc


def _option_type(spec: OptionSpec) -> Any:
    if spec.kind == "int":
        return int
    if spec.kind == "float":
        return float
    if spec.kind == "bool":
        return _parse_bool
    if spec.kind == "json":
        return _parse_json_arg
    return str


def _add_options(parser: argparse.ArgumentParser, spec: CommandSpec) -> None:
    for option in spec.options:
        if option.flag is None:
            parser.add_argument(
                option.name,
                help=option.help,
                metavar=option.metavar or option.name.upper(),
            )
            continue
        kwargs: dict[str, Any] = {
            "dest": option.name,
            "help": option.help,
        }
        if option.kind == "flag":
            kwargs["action"] = "store_true"
            kwargs["default"] = bool(option.default) if option.default is not None else False
        elif option.kind == "append":
            kwargs["action"] = "append"
            kwargs["default"] = option.default
            kwargs["metavar"] = option.metavar
        else:
            kwargs["type"] = _option_type(option)
            kwargs["required"] = option.required
            kwargs["default"] = option.default
            if option.metavar:
                kwargs["metavar"] = option.metavar
        parser.add_argument(option.flag, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="og",
        description="OpenGateway control-plane CLI (versioned JSON output).",
    )
    parser.add_argument("--profile", help="Profile name (default: $OG_PROFILE or 'default').")
    parser.add_argument(
        "--url", help="Gateway base URL (default: profile URL, $OG_URL, or loopback)."
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")
    parser.add_argument("--compact", action="store_true", help="Print compact JSON.")
    parser.add_argument("--version", action="version", version="og 0.1.0 (schemaVersion 1)")

    nodes: dict[tuple[str, ...], Any] = {}
    subparsers: dict[tuple[str, ...], Any] = {}

    def ensure_node(parts: tuple[str, ...]) -> Any:
        if not parts:
            return parser
        if parts in nodes:
            return nodes[parts]
        parent = ensure_node(parts[:-1])
        parent_key = parts[:-1]
        if parent_key not in subparsers:
            subparsers[parent_key] = parent.add_subparsers(
                dest=f"__group_{'_'.join(parts)}",
                metavar="SUBCOMMAND",
            )
        child = subparsers[parent_key].add_parser(parts[-1], help=None)
        nodes[parts] = child
        return child

    # Build groups first, then attach command leaves in sorted order.
    for name in sorted(COMMANDS):
        parts = tuple(name.split("."))
        leaf = ensure_node(parts)
        spec = COMMANDS[name]
        leaf.set_defaults(spec=spec, command_name=spec.name)
        _add_options(leaf, spec)
    return parser


def _command_from_argv(argv: list[str]) -> str:
    tokens = [token for token in argv if not token.startswith("-")]
    if not tokens:
        return ""
    if tokens[0] == "api" and len(tokens) >= 3:
        return "api"
    for length in range(min(4, len(tokens)), 0, -1):
        candidate = ".".join(tokens[:length])
        if candidate in COMMANDS:
            return candidate
    return ".".join(tokens[:2]) if len(tokens) >= 2 else tokens[0]


def _emit(envelope: dict[str, Any], *, out: TextIO, compact: bool) -> None:
    if compact:
        payload = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
    else:
        payload = json.dumps(envelope, sort_keys=True, indent=2)
    # The CLI output contract intentionally prints the masked envelope to the
    # caller-provided stream; write through the descriptor so it behaves like
    # a normal command result rather than a log sink.
    os.write(out.fileno(), (payload + "\n").encode("utf-8"))


def _success_envelope(
    command: str,
    data: Any,
    *,
    pagination: dict[str, Any] | None,
    reveal_secret_fields: bool = False,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "command": command,
        "ok": True,
        "data": data,
        "pagination": pagination,
        "error": None,
    }
    return cast(dict[str, Any], mask_data(envelope, reveal_secret_fields=reveal_secret_fields))


def _error_envelope(command: str, error: CliError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "code": error.code,
        "message": error.message,
        "status": error.status,
        "retryable": error.retryable,
    }
    if error.details is not None:
        payload["details"] = error.details
    if error.review is not None:
        payload["review"] = error.review
    if error.digest is not None:
        payload["digest"] = error.digest
    envelope: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "command": command,
        "ok": False,
        "data": None,
        "pagination": None,
        "error": payload,
    }
    return cast(dict[str, Any], mask_data(envelope))


def _pagination_for(data: Any, *, paginated: bool) -> dict[str, Any] | None:
    if isinstance(data, dict) and "next_cursor" in data:
        next_cursor = data.get("next_cursor")
        return {"nextCursor": next_cursor, "hasMore": next_cursor is not None}
    if paginated:
        return {"nextCursor": None, "hasMore": False}
    return None


def _resolve_base_url(args: argparse.Namespace, profile: Profile) -> str:
    raw = args.url or profile.base_url or os.environ.get("OG_URL") or DEFAULT_URL
    return validate_base_url(raw)


def _resolve_token(profile: Profile) -> tuple[str | None, str]:
    env_token = os.environ.get("OG_TOKEN")
    if env_token and env_token.strip():
        return env_token.strip(), "env:OG_TOKEN"
    if profile.token:
        return profile.token, "profile"
    return None, "none"


def _make_client(
    base_url: str,
    token: str | None,
    *,
    timeout: float,
    transport: httpx.BaseTransport | None,
) -> ApiClient:
    return ApiClient(base_url, token=token, timeout=timeout, transport=transport)


def _read_json_file(path: str) -> Any:
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"could not read file {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise UsageError(f"file {path} is not valid JSON: {exc}") from exc


def _coerce_option_value(args: argparse.Namespace, option: OptionSpec) -> Any:
    value = getattr(args, option.name, None)
    if value is None:
        return None
    if option.kind == "csv":
        if isinstance(value, list):
            return value
        return [item.strip() for item in str(value).split(",") if item.strip()]
    if option.kind == "json":
        if isinstance(value, (dict, list, int, float, bool)):
            return value
        try:
            return json.loads(str(value))
        except json.JSONDecodeError as exc:
            raise UsageError(
                f"--{option.name.replace('_', '-')} must be valid JSON: {exc}"
            ) from exc
    if option.kind == "file":
        try:
            return Path(str(value)).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"could not read file {value}: {exc}") from exc
    return value


def _build_request(
    args: argparse.Namespace,
    spec: CommandSpec,
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    assert spec.path is not None
    path = spec.path
    path_values: dict[str, Any] = {}
    query: dict[str, Any] = {}
    body: dict[str, Any] = {}
    raw_body_given = False

    for option in spec.options:
        if option.location == "local":
            if option.name == "value_env":
                env_name = getattr(args, "value_env", None)
                if env_name:
                    if getattr(args, "value", None) is not None:
                        raise UsageError("use either --value or --value-env, not both")
                    env_value = os.environ.get(str(env_name))
                    if env_value is None:
                        raise UsageError(f"environment variable {env_name} is not set")
                    body["value"] = env_value
            continue
        if option.location == "path":
            value = getattr(args, option.name, None)
            if value is None:
                raise UsageError(f"missing required argument {option.name.upper()}")
            path_values[option.name] = value
            path = path.replace("{" + option.name + "}", quote(str(value), safe="/"))
        elif option.location == "query":
            value = getattr(args, option.name, None)
            if value is None:
                continue
            if option.kind == "flag":
                if value:
                    query[option.name] = "true"
            elif option.kind == "bool":
                query[option.name] = "true" if bool(value) else "false"
            else:
                query[option.name] = value
        elif option.location == "body":
            if option.name == "body":
                value = getattr(args, "body", None)
                if value is not None:
                    if not isinstance(value, dict):
                        raise UsageError("--body must be a JSON object")
                    body.update(value)
                    raw_body_given = True
                continue
            value = getattr(args, option.name, None)
            if value is None:
                if option.required:
                    raise UsageError(f"missing required option {option.flag or option.name}")
                continue
            body[option.name] = _coerce_option_value(args, option)

    if not path_values and "{" in path:
        raise UsageError("missing required path argument")
    # Ensure raw --body commands still produce an object.
    if spec.method in {"POST", "PUT", "PATCH"} and not raw_body_given and not body:
        body = {}
    return path, query, body, {"path": path_values}


def _execute_http(
    args: argparse.Namespace,
    spec: CommandSpec,
    *,
    base_url: str,
    token: str | None,
    timeout: float,
    transport: httpx.BaseTransport | None,
) -> tuple[Any, dict[str, Any] | None]:
    path, query, body, _ = _build_request(args, spec)
    client = _make_client(base_url, token, timeout=timeout, transport=transport)
    try:
        result = client.request(
            spec.method or "GET",
            path,
            query=query or None,
            body=body if spec.method in {"POST", "PUT", "PATCH"} else None,
            anonymous=not spec.auth,
            expect_text=spec.response_kind == "text",
        )
    finally:
        client.close()
    if spec.response_kind == "text":
        data: Any = {
            "content": result.data,
            "contentType": result.headers.get("content-type", "text/plain"),
        }
    else:
        data = result.data
    pagination = _pagination_for(data, paginated=spec.paginated)
    return data, pagination


def _command_schema(spec: CommandSpec) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": spec.name,
        "description": spec.description,
        "auth": spec.auth,
        "mutating": spec.mutating,
        "pagination": spec.paginated,
        "responseKind": spec.response_kind,
        "http": ({"method": spec.method, "path": spec.path} if spec.method and spec.path else None),
        "options": [
            {
                "name": option.name,
                "flag": option.flag,
                "kind": option.kind,
                "location": option.location,
                "required": option.required,
                "default": option.default,
                "help": option.help,
            }
            for option in spec.options
        ],
    }
    if spec.show_secret_option:
        entry["showSecretOption"] = True
    if spec.notes:
        entry["notes"] = spec.notes
    return entry


def _schema_payload(command_filter: str | None) -> dict[str, Any]:
    commands = [
        _command_schema(COMMANDS[name])
        for name in sorted(COMMANDS)
        if command_filter is None or name == command_filter
    ]
    if command_filter is not None and not commands:
        raise UsageError(f"unknown command in schema: {command_filter}")
    return {
        "cliVersion": "0.1.0",
        "apiVersion": "v1",
        "envelope": {
            "schemaVersion": SCHEMA_VERSION,
            "success": {
                "schemaVersion": "number (1)",
                "command": "string dotted command name",
                "ok": True,
                "data": "masked endpoint result or local command data",
                "pagination": "{nextCursor: string|null, hasMore: boolean}|null",
                "error": None,
            },
            "error": {
                "schemaVersion": "number (1)",
                "command": "string",
                "ok": False,
                "data": None,
                "pagination": None,
                "error": {
                    "code": "stable snake_case code",
                    "message": "string",
                    "status": "HTTP status or null",
                    "retryable": "boolean",
                    "details": "optional masked server body",
                    "review": "optional review payload for 409 review_required",
                    "digest": "optional review digest for use with --ack",
                },
            },
        },
        "exitCodes": EXIT_CODES,
        "environment": {
            "OG_URL": "Gateway base URL (HTTPS required except loopback).",
            "OG_TOKEN": "One-off bearer token; overrides the profile token without storing it.",
            "OG_PROFILE": "Profile name (default 'default').",
            "OG_CONFIG_DIR": "Profile directory (default ~/.config/opengateway).",
        },
        "masking": {
            "failClosed": True,
            "apiCommand": "Always masks sensitive fields and key-like values; no reveal option.",
            "showSecret": "Dedicated key/rotate/invite commands mask by default; --show-secret reveals only the one-time secret/token field.",
            "fields": "Sensitive field names and key-like values are replaced with *** at any depth.",
        },
        "commands": commands,
    }


def _device_login(
    args: argparse.Namespace,
    *,
    profile: Profile,
    profile_name: str,
    base_url: str,
    timeout: float,
    transport: httpx.BaseTransport | None,
    sleep: Any,
    err: TextIO,
) -> tuple[str, dict[str, Any], int]:
    client = _make_client(base_url, None, timeout=timeout, transport=transport)
    try:
        body: dict[str, Any] = {"client_name": args.client_name or "og CLI"}
        if args.preset:
            body["preset"] = args.preset
        start = client.request("POST", "/admin/v1/device/codes", body=body)
        if not isinstance(start.data, dict):
            raise CliError(
                "device endpoint returned an unexpected response", code="invalid_response"
            )
        data = start.data
        device_code = str(data.get("device_code") or "")
        if not device_code:
            raise CliError("device endpoint did not return a device_code", code="invalid_response")
        user_code = str(data.get("user_code") or "")
        verification_uri = str(data.get("verification_uri") or "")
        verification_uri_complete = str(data.get("verification_uri_complete") or verification_uri)
        if verification_uri_complete:
            err.write(
                f"Open {verification_uri_complete} in your browser and approve code {user_code}\n"
            )
            err.write(
                "The browser approval uses your own master key or dashboard session; "
                "the CLI never reads it.\n"
            )
        interval = float(data.get("interval") or 2.0)
        expires_in = float(data.get("expires_in") or 600.0)
        deadline = time.monotonic() + min(float(args.max_wait or 600.0), expires_in)
        status = "pending"
        final: dict[str, Any] = {}
        while True:
            poll = client.request(
                "POST",
                "/admin/v1/device/token",
                body={"device_code": device_code},
            )
            if not isinstance(poll.data, dict):
                raise CliError("device token endpoint returned an unexpected response")
            final = poll.data
            status = str(final.get("status") or "pending")
            if status != "pending":
                break
            if time.monotonic() >= deadline:
                raise CliError(
                    "timed out waiting for device approval",
                    code="device_timeout",
                    exit_code=EXIT_AUTH,
                )
            sleep(min(max(0.05, interval), max(0.05, deadline - time.monotonic())))
        if status != "approved":
            raise CliError(
                f"device login {status}",
                code=f"device_{status}",
                exit_code=EXIT_AUTH,
            )
        token = final.get("token")
        if not isinstance(token, str) or not token:
            raise CliError("device approval did not return a token", code="invalid_response")
        raw_admin_key = final.get("admin_key")
        admin_key: dict[str, Any] = raw_admin_key if isinstance(raw_admin_key, dict) else {}
        saved = Profile(
            name=profile_name,
            base_url=base_url,
            token=token,
            preset=str(final.get("preset") or admin_key.get("preset") or args.preset or "operator"),
            user=None,
            admin_key_id=str(admin_key.get("id")) if admin_key.get("id") else None,
        )
        if not args.preset and profile.preset:
            saved.preset = profile.preset
        path = save_profile(saved)
        payload = {
            "status": "approved",
            "profile": profile_name,
            "baseUrl": base_url,
            "preset": saved.preset,
            "adminKeyId": saved.admin_key_id,
            "userCode": user_code,
            "tokenStored": True,
            "profilePath": str(path),
            "verificationUri": verification_uri,
        }
        return "auth.login", payload, EXIT_OK
    finally:
        client.close()


def _run_doctor(
    args: argparse.Namespace,
    *,
    profile: Profile,
    profile_name: str,
    base_url_raw: str,
    token: str | None,
    token_source: str,
    timeout: float,
    transport: httpx.BaseTransport | None,
) -> tuple[dict[str, Any], int]:
    checks: list[dict[str, Any]] = []
    exit_code = EXIT_OK
    try:
        base_url = validate_base_url(base_url_raw)
        checks.append({"name": "baseUrl", "ok": True, "detail": base_url})
    except CliError as exc:
        checks.append({"name": "baseUrl", "ok": False, "detail": exc.message})
        return {
            "profile": profile_name,
            "checks": checks,
            "ok": False,
        }, EXIT_USAGE
    checks.append(
        {
            "name": "token",
            "ok": bool(token),
            "detail": f"present ({token_source})"
            if token
            else "missing (run og auth login or set OG_TOKEN)",
        }
    )
    client = _make_client(base_url, token, timeout=timeout, transport=transport)
    try:
        try:
            health = client.request("GET", "/health", anonymous=True)
            checks.append(
                {
                    "name": "health",
                    "ok": health.status == 200,
                    "status": health.status,
                }
            )
        except CliError as exc:
            checks.append({"name": "health", "ok": False, "detail": exc.message})
            exit_code = exc.exit_code
            return {"profile": profile_name, "checks": checks, "ok": False}, exit_code
        if not args.skip_auth:
            if not token:
                checks.append({"name": "auth", "ok": False, "detail": "no token to verify"})
                exit_code = EXIT_AUTH
            else:
                try:
                    probe = client.request("GET", "/admin/v1/workspaces", query={"limit": 1})
                    checks.append(
                        {"name": "auth", "ok": probe.status == 200, "status": probe.status}
                    )
                except CliError as exc:
                    checks.append(
                        {
                            "name": "auth",
                            "ok": False,
                            "status": exc.status,
                            "code": exc.code,
                            "detail": exc.message,
                        }
                    )
                    exit_code = exc.exit_code
    finally:
        client.close()
    ok = all(
        bool(check.get("ok")) for check in checks if check["name"] != "token" or not args.skip_auth
    )
    if not args.skip_auth:
        ok = all(bool(check.get("ok")) for check in checks)
    if not ok and exit_code == EXIT_OK:
        exit_code = EXIT_ERROR
    return {
        "profile": profile_name,
        "baseUrl": base_url,
        "tokenSource": token_source,
        "checks": checks,
        "ok": ok,
    }, exit_code


def _run_api(
    args: argparse.Namespace,
    *,
    base_url: str,
    token: str | None,
    timeout: float,
    transport: httpx.BaseTransport | None,
) -> tuple[str, dict[str, Any], dict[str, Any] | None, bool, int]:
    method = str(args.method).upper()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        raise UsageError("method must be GET, POST, PUT, PATCH or DELETE")
    path = str(args.path)
    if not path.startswith("/") or path.startswith("//") or "://" in path:
        raise UsageError("path must be an in-gateway path starting with /")
    if not args.anonymous and not token:
        raise CliError(
            "authentication required: run og auth login or set OG_TOKEN (or use --anonymous)",
            code="auth_required",
            exit_code=EXIT_AUTH,
        )
    query: dict[str, Any] = {}
    for item in args.query or []:
        if "=" not in item:
            raise UsageError("--query values must be key=value")
        key, value = item.split("=", 1)
        if not key:
            raise UsageError("--query key must not be empty")
        query[key] = value
    body: Any = None
    if args.body is not None and args.body_file:
        raise UsageError("use either --body or --body-file, not both")
    if args.body is not None:
        if not isinstance(args.body, dict):
            raise UsageError("--body must be a JSON object")
        body = args.body
    elif args.body_file:
        body = _read_json_file(args.body_file)
        if not isinstance(body, dict):
            raise UsageError("--body-file must contain a JSON object")
    client = _make_client(base_url, token, timeout=timeout, transport=transport)
    try:
        result = client.request(
            method,
            path,
            query=query or None,
            body=body,
            anonymous=bool(args.anonymous),
        )
    finally:
        client.close()
    data = result.data
    pagination = _pagination_for(data, paginated=False)
    return "api", data, pagination, False, EXIT_OK


def _run_local_command(
    args: argparse.Namespace,
    spec: CommandSpec,
    *,
    profile: Profile,
    profile_name: str,
    base_url_raw: str,
    token: str | None,
    token_source: str,
    timeout: float,
    transport: httpx.BaseTransport | None,
    sleep: Any,
    err: TextIO,
) -> tuple[str, dict[str, Any], dict[str, Any] | None, bool, int]:
    special = spec.special
    if special == "guide":
        return "guide", guide_payload(), None, False, EXIT_OK
    if special == "schema":
        return "schema", _schema_payload(args.command), None, False, EXIT_OK
    if special == "version":
        return (
            "version",
            {"cliVersion": "0.1.0", "schemaVersion": SCHEMA_VERSION, "apiVersion": "v1"},
            None,
            False,
            EXIT_OK,
        )
    if special == "auth_status":
        env_token_set = bool(os.environ.get("OG_TOKEN"))
        data = profile.public_dict()
        data.update(
            {
                "effectiveBaseUrl": base_url_raw,
                "tokenSource": token_source,
                "profileExists": profile_name in list_profiles(),
                "envTokenSet": env_token_set,
            }
        )
        return "auth.status", data, None, False, EXIT_OK
    if special == "auth_logout":
        if args.all:
            removed: list[str] = []
            for name in list_profiles():
                if delete_profile(name):
                    removed.append(name)
            return "auth.logout", {"removed": removed, "all": True}, None, False, EXIT_OK
        removed_flag = delete_profile(profile_name)
        return (
            "auth.logout",
            {"profile": profile_name, "removed": removed_flag},
            None,
            False,
            EXIT_OK,
        )
    if special == "auth_login":
        command, payload, code = _device_login(
            args,
            profile=profile,
            profile_name=profile_name,
            base_url=validate_base_url(base_url_raw),
            timeout=timeout,
            transport=transport,
            sleep=sleep,
            err=err,
        )
        return command, payload, None, False, code
    if special == "doctor":
        try:
            payload, code = _run_doctor(
                args,
                profile=profile,
                profile_name=profile_name,
                base_url_raw=base_url_raw,
                token=token,
                token_source=token_source,
                timeout=timeout,
                transport=transport,
            )
        except CliError as exc:
            return "doctor", {}, None, False, exc.exit_code
        return "doctor", payload, None, False, code
    if special == "api":
        command, data, pag, reveal, code = _run_api(
            args,
            base_url=validate_base_url(base_url_raw),
            token=token,
            timeout=timeout,
            transport=transport,
        )
        return command, data, pag, reveal, code
    if special == "gateway_run":
        if args.env_file:
            try:
                from dotenv import load_dotenv

                load_dotenv(Path(args.env_file).expanduser(), override=False)
            except Exception as exc:
                raise UsageError(f"could not load env file: {exc}") from exc
            from opengateway.config import get_settings

            get_settings.cache_clear()
        import uvicorn

        from opengateway.config import get_settings

        settings = get_settings()
        uvicorn.run(
            "opengateway.main:app",
            host=args.host or settings.host,
            port=args.port or settings.port,
            workers=args.workers or settings.workers,
            reload=bool(args.reload or settings.debug),
        )
        return "gateway.run", {"status": "stopped"}, None, False, EXIT_OK
    raise UsageError(f"unknown local command: {special}")


def main(
    argv: list[str] | None = None,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Any = time.sleep,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    out = out or sys.stdout
    err = err or sys.stderr
    parser = build_parser()
    command = _command_from_argv(argv)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    except CliError as exc:
        _emit(_error_envelope(command, exc), out=out, compact="--compact" in argv)
        return exc.exit_code

    spec = getattr(args, "spec", None)
    if spec is None:
        err.write("og: missing command; run `og --help` or `og guide`\n")
        return EXIT_USAGE
    command = spec.name
    if args.url is not None:
        try:
            validate_base_url(args.url)
        except CliError as exc:
            _emit(_error_envelope(command, exc), out=out, compact=args.compact)
            return exc.exit_code
    profile_name = args.profile or os.environ.get("OG_PROFILE") or "default"
    profile = get_profile(profile_name)
    token, token_source = _resolve_token(profile)
    base_url_raw = args.url or profile.base_url or os.environ.get("OG_URL") or DEFAULT_URL

    try:
        if spec.special:
            cmd_name, data, pagination, reveal, exit_code = _run_local_command(
                args,
                spec,
                profile=profile,
                profile_name=profile_name,
                base_url_raw=base_url_raw,
                token=token,
                token_source=token_source,
                timeout=args.timeout,
                transport=transport,
                sleep=sleep,
                err=err,
            )
            if spec.special == "gateway_run":
                return exit_code
            envelope = _success_envelope(
                cmd_name,
                data,
                pagination=pagination,
                reveal_secret_fields=reveal,
            )
            _emit(envelope, out=out, compact=args.compact)
            return exit_code

        base_url = validate_base_url(base_url_raw)
        if spec.auth and not token:
            raise CliError(
                "authentication required: run `og auth login` or set OG_TOKEN for a one-off run",
                code="auth_required",
                exit_code=EXIT_AUTH,
            )
        data, pagination = _execute_http(
            args,
            spec,
            base_url=base_url,
            token=token,
            timeout=args.timeout,
            transport=transport,
        )
        reveal = bool(spec.show_secret_option and getattr(args, "show_secret", False))
        envelope = _success_envelope(
            spec.name,
            data,
            pagination=pagination,
            reveal_secret_fields=reveal,
        )
        _emit(envelope, out=out, compact=args.compact)
        return EXIT_OK
    except CliError as exc:
        _emit(_error_envelope(command, exc), out=out, compact=args.compact)
        return exc.exit_code
    except Exception as exc:  # pragma: no cover - defensive catch-all
        error = CliError(str(exc), code="internal_error", exit_code=EXIT_ERROR)
        _emit(_error_envelope(command, error), out=out, compact=args.compact)
        return EXIT_ERROR


def cli() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    cli()
