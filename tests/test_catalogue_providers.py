"""Catalogue defaults through both gateway paths, against an offline upstream.

``API_ROOTS`` is copied from each provider's official documentation (linked in
docs/providers.md), not read from the registry, so a wrong default fails here.
"""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway import main
from opengateway.config import get_settings
from opengateway.mojo_bridge import handle_chat, handle_chat_stream

API_ROOTS = {
    "abliteration": "https://api.abliteration.ai/v1",
    "apertis": "https://api.apertis.ai/v1",
    "boundless": "https://api.inference.boundless.network/v1",
    "volcengine": "https://ark.cn-beijing.volces.com/api/v3",
    "bytez": "https://api.bytez.com/models/v2/openai/v1",
    "clf": "https://api.clfaigateway.dev/v1",
    "compactifai": "https://api.compactif.ai/v1",
    "coralbricks": "https://inference.coralbricks.ai/v1",
    "coreweave": "https://api.inference.wandb.ai/v1",
    "crusoe": "https://api.inference.crusoecloud.com/v1",
    "cysuo": "https://api.cysuo.com/v1",
    "edenai": "https://api.edenai.run/v3",
    "elorian": "https://api.elorian.ai/v1",
    "empiriolabs": "https://api.empiriolabs.ai/v1",
    "gmi": "https://api.gmi-serving.com/v1",
    "hostinger": "https://router.hostinger.com/v1",
    "hyperbolic": "https://api.hyperbolic.ai/inference/v1",
    "inferenceapis": "https://api.inferenceapis.com/v1",
    "interfaze": "https://api.interfaze.ai/v1",
    "ionet": "https://api.intelligence.io.solutions/api/v1",
    "kimchi": "https://llm.kimchi.dev/openai/v1",
    "liquid": "https://api.liquid.ai/openai/v1",
    "lyceum": "https://api.lyceum.technology/openai/v1",
    "longcat": "https://api.longcat.chat/openai/v1",
    "meta": "https://api.meta.ai/v1",
    "nadir": "https://api.getnadir.com/v1",
    "neosantara": "https://api.neosantara.xyz/v1",
    "nscale": "https://inference.api.nscale.com/v1",
    "oathbreaker": "https://oathbreaker.ai/v1",
    "opencode": "https://opencode.ai/inference/openai/v1",
    "openinfer": "https://api.openinfer.ai/v1",
    "parasail": "https://api.parasail.io/v1",
    "particle": "https://api.particle.ai/v1",
    "pipeshift": "https://api.pipeshift.com/api/v0",
    "pirislabs": "https://api.pirislabs.io/v1",
    "prism": "https://api.prisminference.com/v1",
    "publicai": "https://api.publicai.co/v1",
    "qwencloud": "https://ap-southeast-1.maas.qwencloudapi.com/compatible-mode/v1",
    "reflection": "https://api.reflection.ai/openai/v1",
    "refuseless": "https://api.refuseless.com/v1",
    "reka": "https://api.reka.ai/v1",
    "relace": "https://models.relace.ai/v1",
    "resetdata": "https://api.resetdata.ai/api/v1",
    "sail": "https://api.sailresearch.com/v1",
    "sakana": "https://api.sakana.ai/v1",
    "scx": "https://api.scx.ai/v1",
    "streamlake": "https://vanchin.streamlake.ai/api/gateway/v1/endpoints",
    "subconscious": "https://api.subconscious.dev/v1",
    "subq": "https://api.subq.ai/v1",
    "tencent": "https://tokenhub-intl.tencentcloudmaas.com/v1",
    "tensormesh": "https://serverless.tensormesh.ai/v1",
    "thinking_machines": "https://serving.thinkingmachines.dev/prod/oai/api/v1",
    "upstage": "https://api.upstage.ai/v1",
    "wally": "https://inference.runanywhere.ai/v1",
    "xiaomi": "https://api.xiaomimimo.com/v1",
    "zerogpu": "https://api.herogpu.com/v1",
}

PEER = "groq"
PEER_ROOT = "https://api.groq.com/openai/v1"
MODEL = "org/model:free"
CHUNK = '{"choices":[{"delta":{"content":"ok"}}]}'
AUTH = "Bearer test-root"


def _key(name: str) -> str:
    return f"secret-{name}-only"


class Upstream:
    """Every provider host at once. ``failing`` hosts answer with ``status``."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.failing: set[str] = set()
        self.status = 500

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if any(str(request.url).startswith(root) for root in self.failing):
            return httpx.Response(self.status, json={"error": {"message": "upstream says no"}})
        if json.loads(request.content)["stream"]:
            return httpx.Response(200, text=f"data: {CHUNK}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    fake = Upstream()
    original = httpx.AsyncClient.__init__

    def init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(fake)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setenv("ROOT_KEY", "test-root")
    monkeypatch.setenv("OPENAI_API_KEY", _key("openai"))
    yield fake


def _configure(monkeypatch: pytest.MonkeyPatch, primary: str, fallback: str | None = None) -> None:
    keys = {name: {"api_key": _key(name)} for name in [*API_ROOTS, PEER]}
    monkeypatch.setenv("HOSTED_PROVIDERS", json.dumps(keys))
    route = {"model": MODEL, "primary": primary, "fallback": fallback}
    monkeypatch.setenv("ROUTES_JSON", json.dumps([route]))
    get_settings.cache_clear()


def _body(stream: bool) -> dict[str, Any]:
    return {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": stream}


def _fastapi(stream: bool) -> tuple[int, str]:
    client = TestClient(main.app)
    response = client.post(
        "/v1/chat/completions", json=_body(stream), headers={"Authorization": AUTH}
    )
    return response.status_code, response.text


def _bridge(stream: bool) -> tuple[int, str]:
    if not stream:
        result = handle_chat(_body(False), AUTH, "")
        return result["status"], str(result)
    result = handle_chat_stream(_body(True), AUTH, "")
    if result["status"] != 200:
        return result["status"], str(result)
    frames = []
    while (item := result["handle"].next_chunk(5.0))[0] == 0:
        frames.append(item[1])
    return 200, "".join(frames)


def _assert_only_own_key(request: httpx.Request, name: str) -> None:
    assert request.headers["Authorization"] == f"Bearer {_key(name)}"
    sent = str(request.url) + str(dict(request.headers)) + request.content.decode()
    others = [n for n in [*API_ROOTS, PEER, "openai"] if n != name]
    assert not [n for n in others if _key(n) in sent]
    assert "test-root" not in sent
    assert request.headers["User-Agent"]  # PublicAI rejects requests without one


PATHS = pytest.mark.parametrize("send", [_fastapi, _bridge], ids=["fastapi", "bridge"])
STREAMING = pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])
PROVIDERS = pytest.mark.parametrize("name", API_ROOTS)


@PATHS
@STREAMING
@PROVIDERS
@pytest.mark.parametrize("alias", ["{}", "opengateway.providers.{}"], ids=["id", "module"])
def test_request_reaches_documented_endpoint(
    name: str,
    alias: str,
    stream: bool,
    send: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, alias.format(name))
    status, text = send(stream)
    assert status == 200, text
    assert "ok" in text
    if stream:
        assert "data: [DONE]" in text
    [request] = upstream.seen
    assert str(request.url) == f"{API_ROOTS[name]}/chat/completions"
    payload = json.loads(request.content)
    assert payload["model"] == MODEL
    assert payload["stream"] is stream
    _assert_only_own_key(request, name)


@PATHS
@STREAMING
@PROVIDERS
def test_upstream_auth_failure_is_502_without_key_or_fallback(
    name: str,
    stream: bool,
    send: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, name, PEER)
    upstream.failing = {API_ROOTS[name]}
    upstream.status = 401
    status, text = send(stream)
    # The bridge has already committed to SSE when the upstream answers.
    if send is _bridge and stream:
        assert (status, text) == (200, "data: [DONE]\n\n")
    else:
        assert status == 502, text
    assert _key(name) not in text
    assert len(upstream.seen) == 1


@PATHS
@STREAMING
@PROVIDERS
@pytest.mark.parametrize("failing", ["primary", "fallback"])
def test_fallback_uses_the_other_providers_key(
    name: str,
    failing: str,
    stream: bool,
    send: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider under test takes each side of a failover with PEER."""
    first, second = (name, PEER) if failing == "primary" else (PEER, name)
    roots = {**API_ROOTS, PEER: PEER_ROOT}
    _configure(monkeypatch, first, second)
    upstream.failing = {roots[first]}
    status, text = send(stream)
    assert status == 200, text
    assert "ok" in text
    one, two = upstream.seen
    assert str(one.url) == f"{roots[first]}/chat/completions"
    assert str(two.url) == f"{roots[second]}/chat/completions"
    _assert_only_own_key(one, first)
    _assert_only_own_key(two, second)


@PATHS
@STREAMING
@PROVIDERS
def test_missing_key_is_503_before_any_upstream_call(
    name: str,
    stream: bool,
    send: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, name)
    monkeypatch.setenv("HOSTED_PROVIDERS", "{}")
    get_settings.cache_clear()
    status, text = send(stream)
    assert status == 503, text
    assert upstream.seen == []
