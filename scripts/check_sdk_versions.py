#!/usr/bin/env python3
"""Verify the gateway and all client SDK package versions stay aligned.

Usage: python scripts/check_sdk_versions.py [--tag vX.Y.Z]

The SDK manifests (Python pyproject, TypeScript package.json, Rust Cargo.toml
and __version__/VERSION constants) must match the gateway version in the root
pyproject.toml. When --tag is supplied, the release tag must match too.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def pyproject_version(path: Path) -> str:
    text = read_text(path)
    project = text.split("[project]", 1)[1]
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', project)
    if not match:
        raise SystemExit(f"version not found in {path}")
    return match.group(1)


def rust_version(path: Path) -> str:
    text = read_text(path)
    package = text.split("[package]", 1)[1].split("[", 1)[0]
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', package)
    if not match:
        raise SystemExit(f"version not found in {path}")
    return match.group(1)


def python_sdk_version(path: Path) -> str:
    match = re.search(r'(?m)^__version__\s*=\s*"([^"]+)"', read_text(path))
    if not match:
        raise SystemExit(f"version not found in {path}")
    return match.group(1)


def ts_sdk_version(path: Path) -> str:
    match = re.search(r'(?m)export const VERSION = "([^"]+)"', read_text(path))
    if not match:
        raise SystemExit(f"version not found in {path}")
    return match.group(1)


def rust_sdk_version(path: Path) -> str:
    match = re.search(r'(?m)pub const VERSION: &str = "([^"]+)"', read_text(path))
    if not match:
        raise SystemExit(f"version not found in {path}")
    return match.group(1)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", default=None, help="release tag (e.g. v0.1.0)")
    args = parser.parse_args()

    versions = {
        "gateway": pyproject_version(ROOT / "pyproject.toml"),
        "python sdk pyproject": pyproject_version(ROOT / "sdk/python/pyproject.toml"),
        "python sdk __version__": python_sdk_version(
            ROOT / "sdk/python/src/opengateway_sdk/__init__.py"
        ),
        "typescript sdk package.json": json.loads(
            read_text(ROOT / "sdk/typescript/package.json")
        )["version"],
        "typescript sdk VERSION": ts_sdk_version(ROOT / "sdk/typescript/src/index.ts"),
        "rust sdk Cargo.toml": rust_version(ROOT / "sdk/rust/Cargo.toml"),
        "rust sdk VERSION": rust_sdk_version(ROOT / "sdk/rust/src/lib.rs"),
    }
    distinct = set(versions.values())
    for name, version in versions.items():
        print(f"{name}: {version}")
    if len(distinct) != 1:
        print("error: SDK versions are not aligned", file=sys.stderr)
        return 1
    version = next(iter(distinct))
    if args.tag is not None:
        tag_version = args.tag.lstrip("v")
        if tag_version != version:
            print(
                f"error: tag {args.tag} does not match package version {version}",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
