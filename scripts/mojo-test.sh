#!/usr/bin/env bash
# Run every opengateway/mojo/test_*.mojo file with the pinned Mojo CLI.
#
# Mojo 1.0.0b2 has no `mojo test` subcommand (the `test` command landed
# after b2), so each test file is a self-contained executable run with
# `mojo run`. Tests import the production modules from the repo root.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

shopt -s nullglob
tests=(opengateway/mojo/test_*.mojo)
if [ "${#tests[@]}" -eq 0 ]; then
  echo "no opengateway/mojo/test_*.mojo files found" >&2
  exit 1
fi

for test_file in "${tests[@]}"; do
  echo "==> ${test_file}"
  mojo -I . "${test_file}"
done
