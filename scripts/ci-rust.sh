#!/usr/bin/env bash
set -euo pipefail

version="${CI_TOOLCHAIN_VERSION:?CI_TOOLCHAIN_VERSION is required}"
mode="${1:?Usage: ci-rust.sh lint|test|release}"
case "$mode" in
  lint|test|release) ;;
  *) exit 2 ;;
esac

# Reuse an image's exact installed stable compiler, without downloading an
# alias or updating it. If the runner image changes, install the pinned one.
toolchain="$version"
if rustup toolchain list --quiet | grep -q '^stable-'; then
  if [ "$(rustc +stable --version | cut -d' ' -f2)" = "$version" ]; then
    toolchain=stable
  fi
fi
if [ "$toolchain" != stable ]; then
  rustup toolchain install "$version" --profile minimal
fi
case "$mode" in
  lint) rustup component add --toolchain "$toolchain" rustfmt clippy ;;
  release) rustup target add --toolchain "$toolchain" x86_64-unknown-linux-musl ;;
esac
rustup default "$toolchain"
test "$(rustc --version | cut -d' ' -f2)" = "$version"
