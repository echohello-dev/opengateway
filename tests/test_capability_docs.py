"""Guards against README/docs overclaiming unimplemented features."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_readme_links_capability_matrix_and_scopes_sso_guardrails() -> None:
    readme = (ROOT / "README.md").read_text()
    assert "docs/capabilities.md" in readme
    assert "SAML is not implemented" in readme
    assert "IP ACLs and custom branding are not implemented" in readme
    assert "SSO / SAML" not in readme
    assert "Zero-config startup" not in readme


def test_capability_matrix_lists_not_implemented_features() -> None:
    caps = (ROOT / "docs/capabilities.md").read_text()
    assert "**Not implemented**" in caps
    assert "SAML" in caps
    assert "IP ACLs" in caps
    assert "custom branding" in caps.lower()
    assert "Bedrock" in caps


def test_guardrail_and_safeguard_settings_are_documented() -> None:
    config = (ROOT / "docs/configuration.md").read_text()
    for name in (
        "GUARDRAILS_JSON",
        "GUARDRAIL_EXECUTION",
        "MAX_DECOMPRESSED_BODY_BYTES",
        "MAX_COMPRESSION_RATIO",
        "OUTBOUND_ALLOW_PRIVATE_NETWORKS",
        "OUTBOUND_ALLOWED_HOSTS",
    ):
        assert name in config
    guardrails = (ROOT / "docs/guardrails.md").read_text()
    assert "Streaming output limitation" in guardrails
    assert "fail" in guardrails.lower()
