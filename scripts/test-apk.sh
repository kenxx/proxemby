#!/bin/sh
# Run in a fresh Alpine image, not the package builder.
set -eu

version="$1"
package_dir="$2"
cd "$package_dir"
name="proxemby-$version-r0.apk"
sha256sum -c "$name.sha256"
# The release currently has no persistent signing key. Scope the trust
# exception to this verified local package installation.
apk add --no-cache --allow-untrusted "./$name"
apk info -e proxemby
apk info -e ca-certificates
apk info -e openrc
test "$(proxemby --version)" = "proxemby $version"
test -x /usr/bin/proxemby
test -r /etc/proxemby/proxemby.toml
test -x /etc/init.d/proxemby
test -d /var/lib/proxemby
sh -n /etc/init.d/proxemby
test ! -e /etc/runlevels/default/proxemby
apk info -L proxemby
