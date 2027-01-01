#!/usr/bin/env bash
# Install archivey-speedups from this checkout into the uv environment, built for the
# Atheris harness (dev-docs/fuzzing.md):
#   - with libFuzzer's coverage counters, so Atheris sees which Rust code an input runs;
#   - with overflow checks and debug assertions, which panic where a release build would
#     go on with a wrong number.
# The flags are the ones cargo-fuzz uses, less the sanitizer, which needs nightly Rust.
# Undo it with `uv sync --reinstall-package archivey-speedups` and the groups and extras
# you use.
set -euo pipefail
cd "$(dirname "$0")/../.."

# The counters call libFuzzer, which is inside an Atheris module that Python loads with
# its symbols private. Linked to that file, the package finds them, and it also loads in
# a process that has not loaded Atheris (a decoder child).
LIBFUZZER="$(uv run --no-sync python -c \
  'import importlib.util as u; print(u.find_spec("atheris.core_with_libfuzzer").origin)')"

export RUSTFLAGS="-Cpasses=sancov-module \
  -Cllvm-args=-sanitizer-coverage-level=4 \
  -Cllvm-args=-sanitizer-coverage-inline-8bit-counters \
  -Cllvm-args=-sanitizer-coverage-pc-table \
  -Cllvm-args=-sanitizer-coverage-trace-compares \
  -Clink-arg=$LIBFUZZER \
  -Ccodegen-units=1"
# With a target named, cargo builds the build scripts and macros without RUSTFLAGS:
# with the counters they would not link.
CARGO_BUILD_TARGET="$(rustc -vV | sed -n 's/^host: //p')"
export CARGO_BUILD_TARGET
export CARGO_PROFILE_RELEASE_LTO=off
export CARGO_PROFILE_RELEASE_OVERFLOW_CHECKS=true
export CARGO_PROFILE_RELEASE_DEBUG_ASSERTIONS=true

uv pip install --no-cache --reinstall-package archivey-speedups --no-deps \
  ./packages/archivey-speedups
