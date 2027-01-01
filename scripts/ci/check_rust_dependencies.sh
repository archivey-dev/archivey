#!/usr/bin/env bash
# Check the Rust crates archivey-speedups is built from with cargo-deny: known
# vulnerabilities, withdrawn versions, licences and where they come from. The rules are
# in packages/archivey-speedups/deny.toml. Needs `cargo install --locked cargo-deny`.
set -euo pipefail
cd "$(dirname "$0")/../../packages/archivey-speedups"

cargo deny check

# cargo-deny looks up advisories for crates from a registry only, so it never looks up a
# vendored one. For each of those, check an empty crate that depends on the same version
# from crates.io.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for manifest in vendor/*/Cargo.toml; do
  name="$(sed -n 's/^name = "\(.*\)"$/\1/p' "$manifest" | head -n 1)"
  version="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$manifest" | head -n 1)"
  # A manifest this cannot read must fail, not pass unchecked.
  [ -n "$name" ] && [ -n "$version" ]
  echo "vendored: $name $version"
  mkdir -p "$work/$name/src"
  touch "$work/$name/src/lib.rs"
  cat > "$work/$name/Cargo.toml" <<TOML
[package]
name = "vendored-$name"
version = "0.0.0"
edition = "2021"
publish = false

[dependencies]
$name = "=$version"
TOML
  cargo deny --manifest-path "$work/$name/Cargo.toml" --config deny.toml \
    check advisories
done
