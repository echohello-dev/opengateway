"""Request body size, media type and bounded decompression safeguards."""

from __future__ import annotations

import gzip
import json
import zlib

import brotli
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.mojo_bridge import handle_chat_completions
from opengateway.request_validation import decode_body_bytes, decode_json_bytes
from tests.dialect_utils import configure_route, install_fake_provider

ROOT_KEY = "sk-root-request-safeguard-1234"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
CHAT_BODY = {
    "model": "local-writer",
    "messages": [{"role": "user", "content": "hello"}],
}


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    configure_route(
        monkeypatch,
        model="local-writer",
        module_name="opengateway.providers.requestsafe",
    )
    install_fake_provider(monkeypatch, "opengateway.providers.requestsafe", content="ok")
    get_settings.cache_clear()


def test_json_content_type_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    with TestClient(bootstrap_app()) as client:
        missing = client.post(
            "/v1/chat/completions",
            content=json.dumps(CHAT_BODY).encode(),
            headers=ROOT,
        )
        assert missing.status_code == 400
        assert missing.json()["error"]["code"] == "invalid_request"
        assert "missing content type" in missing.json()["error"]["message"]

        wrong = client.post(
            "/v1/chat/completions",
            content=json.dumps(CHAT_BODY).encode(),
            headers={**ROOT, "Content-Type": "text/plain"},
        )
        assert wrong.status_code == 400
        assert "unsupported content type" in wrong.json()["error"]["message"]

        vendor = client.post(
            "/v1/chat/completions",
            content=json.dumps(CHAT_BODY).encode(),
            headers={**ROOT, "Content-Type": "application/vnd.og+json; charset=utf-8"},
        )
        assert vendor.status_code == 200


def bootstrap_app():
    from opengateway.main import app

    return app


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br"])
def test_compressed_json_body_is_decoded_for_fastapi(
    monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    _configure(monkeypatch)
    raw = json.dumps(CHAT_BODY).encode()
    if encoding == "gzip":
        body = gzip.compress(raw)
    elif encoding == "deflate":
        body = zlib.compress(raw)
    else:
        body = brotli.compress(raw)
    with TestClient(bootstrap_app()) as client:
        response = client.post(
            "/v1/chat/completions",
            content=body,
            headers={
                **ROOT,
                "Content-Type": "application/json",
                "Content-Encoding": encoding,
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "ok"


def test_compressed_body_works_on_control_plane_and_dialect_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    with TestClient(bootstrap_app()) as client:
        workspace = client.post(
            "/admin/v1/workspaces",
            content=gzip.compress(json.dumps({"slug": "zip-ws", "name": "Zip"}).encode()),
            headers={**ROOT, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        assert workspace.status_code == 201, workspace.text

        responses = client.post(
            "/v1/responses",
            content=gzip.compress(json.dumps({"model": "local-writer", "input": "hi"}).encode()),
            headers={**ROOT, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        assert responses.status_code == 200, responses.text


def test_decompressed_size_limit_rejects_zip_bomb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    monkeypatch.setenv("MAX_DECOMPRESSED_BODY_BYTES", "512")
    get_settings.cache_clear()
    body = json.dumps(
        {"model": "local-writer", "messages": [{"role": "user", "content": "x" * 4000}]}
    ).encode()
    with TestClient(bootstrap_app()) as client:
        response = client.post(
            "/v1/chat/completions",
            content=gzip.compress(body),
            headers={**ROOT, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
    assert response.status_code == 400
    assert "decompressed request body" in response.json()["error"]["message"]


def test_compression_ratio_limit_rejects_zip_bomb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    monkeypatch.setenv("MAX_DECOMPRESSED_BODY_BYTES", str(1024 * 1024))
    monkeypatch.setenv("MAX_COMPRESSION_RATIO", "5")
    get_settings.cache_clear()
    body = json.dumps(
        {"model": "local-writer", "messages": [{"role": "user", "content": "a" * 20_000}]}
    ).encode()
    compressed = gzip.compress(body)
    with TestClient(bootstrap_app()) as client:
        response = client.post(
            "/v1/chat/completions",
            content=compressed,
            headers={**ROOT, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
    assert response.status_code == 400
    assert "compression ratio" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    ("raw", "headers", "needle"),
    [
        (
            b"{}",
            {"content-type": "application/json", "content-encoding": "zstd"},
            "unsupported content encoding",
        ),
        (
            b"{}",
            {"content-type": "application/json", "content-encoding": "gzip, gzip"},
            "too many content-encoding layers",
        ),
        (
            b"not-gzip",
            {"content-type": "application/json", "content-encoding": "gzip"},
            "invalid",
        ),
    ],
)
def test_bad_content_encodings_fail_closed(
    raw: bytes, headers: dict[str, str], needle: str
) -> None:
    from opengateway.errors import InvalidRequestError

    with pytest.raises(InvalidRequestError) as info:
        decode_body_bytes(
            raw,
            content_type=headers["content-type"],
            content_encoding=headers["content-encoding"],
            allowed_content_types=("application/json",),
        )
    assert needle in info.value.message


def test_mojo_bridge_enforces_content_type_encoding_and_bomb_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch)
    raw = json.dumps(CHAT_BODY).encode()
    compressed = gzip.compress(raw)
    envelope = handle_chat_completions(
        compressed,
        f"Bearer {ROOT_KEY}",
        None,
        "req-zip",
        content_type="application/json",
        content_encoding="gzip",
    )
    assert envelope["status"] == 200, envelope

    wrong_type = handle_chat_completions(
        raw,
        f"Bearer {ROOT_KEY}",
        None,
        "req-type",
        content_type="text/plain",
    )
    assert wrong_type["status"] == 400
    assert "unsupported content type" in wrong_type["body"]

    missing_encoding = handle_chat_completions(
        compressed,
        f"Bearer {ROOT_KEY}",
        None,
        "req-missing-encoding",
        content_type="application/json",
    )
    assert missing_encoding["status"] == 400

    monkeypatch.setenv("MAX_DECOMPRESSED_BODY_BYTES", "512")
    get_settings.cache_clear()
    bomb_body = json.dumps(
        {"model": "local-writer", "messages": [{"content": "x" * 10000}]}
    ).encode()
    bomb = handle_chat_completions(
        gzip.compress(bomb_body),
        f"Bearer {ROOT_KEY}",
        None,
        "req-bomb",
        content_type="application/json",
        content_encoding="gzip",
    )
    assert bomb["status"] == 400
    assert "decompressed request body" in bomb["body"]


def test_decode_json_bytes_rejects_wrong_type_and_bad_json() -> None:
    from opengateway.errors import InvalidJsonError, InvalidRequestError

    with pytest.raises(InvalidRequestError):
        decode_json_bytes(b"{}", content_type="text/plain", enforce_content_type=True)
    with pytest.raises(InvalidJsonError):
        decode_json_bytes(b"[]", content_type="application/json")
