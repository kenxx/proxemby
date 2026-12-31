#!/bin/sh
# Run in an isolated Alpine builder with alpine-sdk installed.
set -eu

version="${1:-}"
binary="${2:-}"
out="${3:-}"
if ! printf '%s\n' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' ||
    [ ! -f "$binary" ] || [ ! -d "$out" ]; then
    echo "usage: $0 VERSION MUSL_BINARY OUTPUT_DIRECTORY (stable version, existing paths)" >&2
    exit 2
fi
if [ "$(apk --print-arch)" != x86_64 ]; then
    echo "the current APK build supports x86_64 only" >&2
    exit 2
fi
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
binary=$(readlink -f "$binary")
out=$(readlink -f "$out")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT HUP INT TERM
umask 022
mkdir -p "$work/local/proxemby" "$work/distfiles" "$work/packages"
export SRCDEST="$work/distfiles"
export REPODEST="$work/packages"
cd "$work/local/proxemby"
sed "s/@VERSION@/$version/" "$repo/packaging/alpine/APKBUILD" > APKBUILD
cp "$binary" proxemby-bin
cp "$repo/examples/proxemby.toml" proxemby.toml
cp "$repo/packaging/alpine/proxemby.initd" proxemby.initd

# Use an ephemeral signing key inside the disposable builder only.
# The private key never leaves the container.
abuild-keygen -a -n
# Trust only the generated public key inside this disposable builder.
cp "$HOME"/.abuild/*.rsa.pub /etc/apk/keys/
abuild -F checksum
abuild -F -r

name="proxemby-$version-r0.apk"
package="$REPODEST/local/x86_64/$name"
test -f "$package"
install -m 0644 "$package" "$out/$name"
cd "$out"
sha256sum "$name" > "$name.sha256"
