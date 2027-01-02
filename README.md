# proxemby

`proxemby` is a small Rust edge proxy for Emby servers, built on tokio and hyper.

It proxies client traffic to one or more upstream Emby servers and rewrites
`PlaybackInfo` resource URLs so media files can also flow through proxemby.
Routes share one listener and are selected by the request `Host`.

## Getting Started

```sh
PROXEMBY_ROUTE=https://us.emby.com,https://proxemby.example.com \
cargo run --release
```

Or pass routes as command-line flags:

```sh
cargo run --release -- --route https://us.emby.com,https://proxemby.example.com
```

Then point the Emby client at the route's `public_url`.

## Alpine Linux

Releases provide a native x86_64 Alpine package in addition to the existing
Debian package and standalone binary archive. The APK installs the static
musl binary at `/usr/bin/proxemby`, the default configuration at
`/etc/proxemby/proxemby.toml`, and an OpenRC service at
`/etc/init.d/proxemby`. Its dependencies include CA certificates and OpenRC.

Download `proxemby-VERSION-r0.apk` and its matching `.sha256` file from the
same GitHub Release. Verify the checksum before installing:

```sh
sha256sum -c proxemby-VERSION-r0.apk.sha256
apk add --allow-untrusted ./proxemby-VERSION-r0.apk
```

Replace VERSION with the release version (without the leading `v`). The
package is signed with an ephemeral build key rather than a trusted Alpine
repository key. Only use the trust exception for a package you have verified
from the official release. Do not change the system's global APK trust policy.

Edit `/etc/proxemby/proxemby.toml` before starting the service. Neither
installation nor upgrades start or restart the service automatically:

```sh
rc-update add proxemby default
rc-service proxemby start
# After an upgrade or configuration change:
rc-service proxemby restart
```

Alpine's protected /etc paths preserve locally modified configurations on
upgrade; compare any generated .apk-new file. The release workflow builds and
installs this package in a fresh Alpine 3.23 container without starting OpenRC.

## Docker

Release images are published to GitHub Container Registry:

```sh
docker run --rm \
  -p 8080:8080 \
  -e PROXEMBY_ROUTE=https://us.emby.com,https://proxemby.example.com \
  ghcr.io/kenxx/proxemby:latest
```

Or mount a config file:

```sh
docker run --rm \
  -p 8080:8080 \
  -v "$PWD/proxemby.toml:/etc/proxemby/proxemby.toml:ro" \
  ghcr.io/kenxx/proxemby:latest
```

Example Compose service:

```yaml
services:
  proxemby:
    image: ghcr.io/kenxx/proxemby:latest
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      PROXEMBY_ROUTE: "https://us.emby.com,https://proxemby.example.com"
```

## Configuration

Configuration is loaded in this order, with later sources overriding earlier ones:

```text
defaults < TOML config < PROXEMBY_* environment variables < command-line flags
```

By default proxemby reads `/etc/proxemby/proxemby.toml`. If the default config
file does not exist, proxemby continues without it. If `-c` or `--config` points
to a missing or invalid config file, startup fails.

Example TOML config:

```toml
# Required. Add one or more routes.
[[routes]]
# Required. The real Emby server proxemby forwards client traffic to.
upstream_url = "https://us.emby.com"

# Required. The URL Emby clients use to reach proxemby. Incoming requests are
# routed by this host, and rewritten media/resource URLs use this base URL.
public_url = "https://proxemby.example.com"

# Optional. Defaults to the public_url hostname. Used for ACME when TLS is enabled.
acme_domain = "proxemby.example.com"

[[routes]]
upstream_url = "https://us2.emby.com"
public_url = "https://proxemby2.example.com"

[server]
# Optional. Default: true. Set false to disable HTTP.
http_enable = true

# Optional. Default: ":8080".
http_addr = ":8080"

[tls]
# Optional. Default: false.
enable = false

# Optional. Default: ":443". Used when tls.servers is absent or empty.
addr = ":443"

# Optional. Set both to use a PEM certificate instead of ACME.
# cert_file = "/etc/proxemby/fullchain.pem"
# key_file = "/etc/proxemby/privkey.pem"

# Optional. Overrides ACME domains inferred from routes.
# domains = ["proxemby.example.com", "proxemby2.example.com"]

# Optional. Default: empty.
acme_email = ""

# Optional. Default: ".acme-cache". Relative paths are resolved from the
# proxemby process working directory.
# Use an absolute path in production, for example "/var/lib/proxemby/acme-cache".
acme_cache_dir = ".acme-cache"

[proxy]
# Optional. Default: [].
# Hosts discovered from rewritten PlaybackInfo responses are allowed automatically.
allowed_hosts = ["vod.us.emby.com", "cdn.example.com"]

# Optional. Default: 8388608.
playbackinfo_max_bytes = 8388608

# Optional. Default: 60. Seconds to wait for upstream response headers before
# answering 504. Streaming bodies are not limited. 0 disables the timeout.
response_header_timeout = 60

# Optional. Default: false.
hide_client = false

[clients]
# Optional. Default: [].
allowed = ["1.2.3.4", "192.168.0.0/24"]

# Optional. Default: false.
trust_proxy_headers = false

[auth]
# Optional. Default: [] (disabled).
# Upstream Emby usernames (case-insensitive) allowed to use this proxy.
allowed_users = ["ken"]

# Optional. Default: empty (sessions are kept in memory only).
# File used to persist accepted logins and the resource URL signing secret.
state_file = "/var/lib/proxemby/auth.json"

[stats]
# Optional. Default: false. Count traffic per route and kind. When false,
# nothing is counted and the options below are ignored.
enable = false

# Optional. Default: "127.0.0.1:9180". Admin listener for `proxemby stats`,
# /stats and /metrics. Keep it on localhost. Empty disables it.
addr = "127.0.0.1:9180"

# Optional. Default: empty (totals are kept in memory only).
# File that keeps per-day traffic totals across restarts.
file = "/var/lib/proxemby/stats.json"

[logging]
# Optional. Default: "info". Values: "debug", "info", "warn", "error".
level = "info"

# Optional. Default: "text". Values: "text", "json".
format = "text"

# Optional. Default: true. Set false to remove the time field from log lines.
time = true

# Optional legacy alias. If true, this is the same as level = "debug".
# If both debug and level are set, level wins.
# debug = false
```

Command-line flags:

| Flag | Description |
| --- | --- |
| `-c`, `--config` | Config file path. |
| `--route` | Route as `upstream_url,public_url[,acme_domain]`; may be repeated and may contain semicolon-separated routes. |
| `-h`, `--http-addr` | HTTP listen address. |
| `--http-enable=false` | Disable plain HTTP (default enabled). |
| `-a`, `--allowed-hosts` | Comma-separated initial resource proxy host allowlist. |
| `-d`, `--debug` | Legacy alias for `--log-level debug`. |
| `--tls-enable` | Enable built-in HTTPS (ACME or PEM files). |
| `--tls-addr` | HTTPS listen address when TLS is enabled. |
| `--tls-cert-file` | PEM certificate chain, paired with `--tls-key-file`. |
| `--tls-key-file` | Unencrypted PEM private key, paired with `--tls-cert-file`. |
| `--tls-domains` | Comma-separated explicit ACME domains. |
| `--acme-email` | ACME account email. |
| `--acme-cache-dir` | ACME certificate cache directory. Relative paths are resolved from the proxemby process working directory. |
| `--playbackinfo-max-bytes` | Maximum PlaybackInfo JSON body size to buffer for URL rewriting. |
| `--allowed-clients` | Comma-separated client IP/CIDR allowlist, for example `1.2.3.4,192.168.0.0/32`. Empty means unrestricted. |
| `--trust-proxy-headers` | Use `X-Forwarded-For`/`X-Real-IP` for client IP checks when proxemby is behind a trusted proxy. |
| `--hide-client` | Do not send `X-Forwarded-*` client/proxy headers to the upstream Emby server. |
| `--allowed-users` | Comma-separated upstream Emby usernames allowed to use the proxy. Empty means unrestricted. |
| `--auth-state-file` | File used to persist accepted logins and the resource URL signing secret. |
| `--stats-enable` | Count traffic per route and kind. |
| `--stats-addr` | Admin listener for traffic statistics; empty disables. |
| `--stats-file` | File that keeps per-day traffic totals. |
| `--log-level` | Log level: `debug`, `info`, `warn`, or `error`. |
| `--log-format` | Log format: `text` or `json`. |
| `--log-time` | Include time in log output. Use `--log-time=false` to disable. |
| `--response-header-timeout` | Seconds to wait for upstream response headers; `0` disables. |
| `--help` | Show command-line help. |
| `--version` | Show the version. |

Environment variables:

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `PROXEMBY_ROUTE` | yes | | Semicolon-separated routes as `upstream_url,public_url[,acme_domain]`. |
| `PROXEMBY_HTTP_ADDR` | no | `:8080` | HTTP listen address. |
| `PROXEMBY_HTTP_ENABLE` | no | `true` | Enable the plain HTTP listener. |
| `PROXEMBY_TLS_ENABLE` | no | `false` | Enable built-in HTTPS (ACME or PEM files). |
| `PROXEMBY_TLS_ADDR` | no | `:443` | HTTPS listen address when TLS is enabled. |
| `PROXEMBY_TLS_CERT_FILE` | no | | PEM certificate chain. |
| `PROXEMBY_TLS_KEY_FILE` | no | | Unencrypted PEM private key. |
| `PROXEMBY_TLS_DOMAINS` | no | | Comma-separated explicit ACME domains. |
| `PROXEMBY_ACME_EMAIL` | no | | ACME account email. |
| `PROXEMBY_ACME_CACHE_DIR` | no | `.acme-cache` | ACME certificate cache directory. Relative paths are resolved from the proxemby process working directory. |
| `PROXEMBY_ALLOWED_HOSTS` | no | | Comma-separated initial resource proxy host allowlist. |
| `PROXEMBY_PLAYBACKINFO_MAX_BYTES` | no | `8388608` | Maximum PlaybackInfo JSON body size to buffer for URL rewriting. |
| `PROXEMBY_RESPONSE_HEADER_TIMEOUT` | no | `60` | Seconds to wait for upstream response headers; `0` disables. |
| `PROXEMBY_ALLOWED_CLIENTS` | no | | Comma-separated client IP/CIDR allowlist, for example `1.2.3.4,192.168.0.0/32`. Empty means unrestricted. |
| `PROXEMBY_TRUST_PROXY_HEADERS` | no | `false` | Use `X-Forwarded-For`/`X-Real-IP` for client IP checks when proxemby is behind a trusted proxy. |
| `PROXEMBY_HIDE_CLIENT` | no | `false` | Do not send `X-Forwarded-*` client/proxy headers to the upstream Emby server. |
| `PROXEMBY_ALLOWED_USERS` | no | | Comma-separated upstream Emby usernames allowed to use the proxy. Empty means unrestricted. |
| `PROXEMBY_AUTH_STATE_FILE` | no | | File used to persist accepted logins and the resource URL signing secret. |
| `PROXEMBY_STATS_ENABLE` | no | `false` | Count traffic per route and kind. |
| `PROXEMBY_STATS_ADDR` | no | `127.0.0.1:9180` | Admin listener for traffic statistics; set it to an empty value to disable. |
| `PROXEMBY_STATS_FILE` | no | | File that keeps per-day traffic totals. |
| `PROXEMBY_LOG_LEVEL` | no | `info` | Log level: `debug`, `info`, `warn`, or `error`. |
| `PROXEMBY_LOG_FORMAT` | no | `text` | Log format: `text` or `json`. |
| `PROXEMBY_LOG_TIME` | no | `true` | Include time in log output. |
| `PROXEMBY_DEBUG` | no | `false` | Legacy alias for `PROXEMBY_LOG_LEVEL=debug`. |

## HTTPS with your own certificate

Set both certificate paths to serve HTTPS using an existing certificate (a
self-signed certificate, a private CA or a public CA):

```toml
[tls]
enable = true
addr = ":8443"
cert_file = "/etc/proxemby/fullchain.pem"
key_file = "/etc/proxemby/privkey.pem"
```

Set the route's `public_url` to its actual HTTPS URL, including a non-default
port when needed. The certificate chain must be PEM encoded with the leaf
first, followed by any intermediates; the private key must be unencrypted PEM
(PKCS#8, PKCS#1 or SEC1). Use one certificate with SANs covering all configured
public hostnames (or IP addresses). Clients must trust the issuing CA or the
self-signed certificate and verify the hostname as usual.

Both paths must be set together. If both are empty, the existing ACME mode is
used. With the files set, no ACME request or challenge is made. Invalid or
mismatched files cause startup to fail; the server never falls back to ACME.
Relative paths are resolved from the process working directory. Protect the
private key and restart proxemby after replacing certificate files. For Docker,
mount the files read-only and ensure the container user can read them; publish
the configured TLS port (for example `-p 8443:8443`).

## Multiple HTTPS listeners (including IP-only access)

Keep routes as resource mappings and put listening sockets and certificate
settings under TLS. For example, two unrelated Emby servers on one IP:

```toml
[[routes]]
upstream_url = "https://embya.example.com"
public_url = "https://192.168.11.100:1000"

[[routes]]
upstream_url = "https://embyb.example.com"
public_url = "https://192.168.11.100:2000"

[server]
http_enable = false

[tls]
enable = true
cert_file = "/etc/proxemby/default.pem"
key_file = "/etc/proxemby/default.key"

[[tls.servers]]
addr = ":1000"

[[tls.servers]]
addr = "192.168.11.100:2000"
cert_file = "/etc/proxemby/other.pem"
key_file = "/etc/proxemby/other.key"
```

- `tls.servers` is a TOML array of tables; each `addr` accepts the same
  addresses as `tls.addr`, including `:PORT` or `IP:PORT`. A nonempty
  array replaces `tls.addr`; the legacy socket is not opened. Omit the
  array to keep the original Host routing and certificate behavior.
- The actual **local HTTPS listener port** selects the routes with that
  effective `public_url` port (443 when omitted). If only one route matches,
  its upstream is used regardless of Host or HTTP/2 authority. If several
  domains share a port, the hostname selects among only that port's routes.
  The client cannot switch ports by changing its Host header. Public HTTPS
  ports must match local listener ports in this mode; port translation by
  an external proxy is not supported by this mode.
- The certificate pair of a listener overrides the global pair; if omitted,
  it inherits the global certificate or, if no PEM files are set, the
  shared ACME configuration. Partial pairs, duplicate addresses, duplicate
  public host/port combinations and unmatched listener/route ports fail
  configuration or startup. Certificate SANs must match the client URL.
- `tls.domains` optionally overrides the ACME domain list, or use
  `PROXEMBY_TLS_DOMAINS` / `--tls-domains`. Without an override, the legacy
  route `acme_domain` (otherwise the public hostname) is used. In multi-listener
  mode only HTTPS routes served by an ACME listener contribute to inference.
  ACME still requires public TCP 443 to reach an ACME listener; use PEM
  certificates for IP-only connections.
- `server.http_enable = false` closes the independent HTTP listener; both
  protocols cannot be disabled at once. When HTTP is enabled alongside
  multiple HTTPS listeners, HTTP uses the request authority (hostname and
  public port, 80 implied when omitted). In legacy mode it still uses Host.
- Statistics, allowed-user login tokens, and resource signatures are scoped
  by public host and effective port in multi-listener mode. Legacy Host
  mode preserves the original identifiers. Switching modes may require
  clients to log in again; old per-host statistics are not combined with
  per-port statistics.

## Behavior

- Normal Emby API traffic is routed by request `Host` in legacy mode, or by local listener port and hostname in multi-HTTPS mode, then proxied to the matching `upstream_url`.
- WebSocket upgrade requests use the same reverse proxy path.
- `PlaybackInfo` JSON responses are scanned for absolute `http` or `https` URL strings.
- Rewritten resource URLs use the matching route's `public_url` as `public_url/_proxy/{scheme}/{host}/{path}`.
- `/_proxy/` only allows hosts discovered from that route's rewritten `PlaybackInfo` URLs or explicitly listed in `PROXEMBY_ALLOWED_HOSTS`.
- Media/resource proxying is streamed without buffering; only PlaybackInfo (and, with allowed users set, login) JSON is buffered, with a size limit.
- TLS ACME certificate domains come from `tls.domains` when set, otherwise each applicable route's `acme_domain` or `public_url` hostname.
- Without PEM files, certificates are issued by Let's Encrypt with the TLS-ALPN-01 challenge, so the TLS listener must be reachable on port 443 of each domain. With PEM files, ACME is not used.
- HTTPS serves HTTP/2 and HTTP/1.1. Connections to upstream servers are pooled and negotiate HTTP/2 when the upstream supports it; WebSocket upgrades always use HTTP/1.1.
- Client IP allowlisting is disabled by default; set `PROXEMBY_ALLOWED_CLIENTS` to enable it.
- Set `PROXEMBY_ALLOWED_USERS` to keep the proxy to yourself. Only logins made through proxemby by those upstream users are accepted; any other request needs an access token from such a login and gets `401` otherwise. Logins by other users get `401` and their upstream session is logged out. Pre-login endpoints (`/System/Info/Public`, login, `/web/` static files) and `GET` image requests stay public, and `/Users/Public` returns an empty list.
- With allowed users set, rewritten resource URLs carry a signature as `public_url/_proxy/{signature}/{scheme}/{host}/{path}`, so `/_proxy/` only serves URLs handed out in an authorized `PlaybackInfo` response (or requests with a valid access token). Existing clients need to log in again after enabling it. Set `PROXEMBY_AUTH_STATE_FILE` so logins and signatures survive restarts.
- Set `PROXEMBY_HIDE_CLIENT=true` when the upstream should see requests as coming directly from the proxemby server.
- Set `PROXEMBY_LOG_LEVEL=debug` to inspect requests and rule decisions without logging common token query values.
- If an upstream does not send response headers within `response_header_timeout`, proxemby answers `504`. Once headers arrive, the body streams without a deadline.
- On `SIGTERM` or `SIGINT`, proxemby stops accepting connections and gives open requests up to 10 seconds to finish before exiting.
- Upgrading the Debian package reloads systemd and restarts the service if it is running. A fresh install is not started automatically.

## Traffic statistics

With `[stats] enable = true`, proxemby counts requests and bytes per route and
kind: `api`, `media` (proxied resources, video and audio streams, downloads)
and `image` (artwork). Counting is a per-thread atomic add per chunk, so it has
no measurable cost. Statistics are off by default; when off, the proxy path
skips counting entirely.

```toml
[stats]
enable = true
file = "/var/lib/proxemby/stats.json"
```

Show today's, this month's and since-start traffic sent to clients:

```sh
$ proxemby stats
ROUTE / KIND                              TODAY   THIS MONTH  SINCE START ACTIVE
v1.example.com                        12.43 GiB   183.20 GiB    20.10 GiB      1
  api                                210.50 MiB     3.10 GiB   350.00 MiB      0
  media                               12.20 GiB   180.00 GiB    19.70 GiB      1
  image                               20.10 MiB   100.30 MiB    50.20 MiB      0
```

`proxemby stats` reads the same config as the server (pass `-c` if it is not
at the default path) and asks the running server's admin listener.

The admin listener also serves:

- `GET /stats`: the same report as JSON, including request counts and bytes
  received from clients.
- `GET /metrics`: Prometheus metrics `proxemby_requests_total`,
  `proxemby_response_bytes_total`, `proxemby_request_bytes_total` and
  `proxemby_active_streams`, labelled by `route` and `kind`.

Days follow the server's local time zone. Set `[stats] file` so daily and
monthly totals survive restarts; they are written once a minute and on
shutdown, and the last 400 days are kept. WebSocket traffic is counted when the
connection closes.

## Development

```sh
cargo test
```

Release binaries are static musl builds:

```sh
rustup target add x86_64-unknown-linux-musl
cargo build --release --target x86_64-unknown-linux-musl
```

musl builds use mimalloc; `.cargo/config.toml` tunes it to commit memory on demand.

Releases are managed with [Changesets](https://github.com/changesets/changesets).
Add a changeset for each user-facing change:

```sh
npm ci
npx changeset
```

CI runs formatting, Clippy, version consistency and tests on source changes.
CI compilation and release builds pin Rust 1.101.0; update both workflow pins
explicitly when upgrading Rust. The runner's preinstalled compiler is reused
only when its version matches exactly.
A generated Version PR is eligible for the lightweight metadata check only
when its complete diff is limited to a synchronized version increase,
consumed changesets and an appended changelog entry. A version-only main
push also needs successful full validation on its exact first parent; otherwise
it runs full CI. An ordinary same-repository merge can reuse the successful
full PR validation only if the actual merged tree, main parent and PR head
match the synthetic merge tree recorded by that PR run's CI Gate and
confirmed by GitHub's Git commit API. This supports merge-commit and squash
merges. Script, workflow, dependency, unknown input, fork, multi-commit
rebase, missing proof or a newer non-green validation run trigger full CI. A validated main merge can provide inherited proof for the next
version bump. Require the `CI Gate` status check if protecting `main`.

Only a successful main CI Gate runs Changesets, which opens or updates a
versioned release pull request (for example, `chore: release v0.6.0`).
Merging it tags the exact validated commit and compiles one static musl
binary for the tarball, Debian package, Alpine APK (including a clean install
test) and Docker image. Rust, musl and Alpine builder preparation run in
parallel on that runner. Rust's existing release cache is restored across
version changes when the compiler and dependency fingerprints permit it.
No release packages are built during ordinary CI.

The release build passes checksummed artifacts to the publishing job. It
uploads and verifies assets in a draft while the existing Buildx container
driver initializes, then publishes the versioned Docker image; the GitHub Release becomes public only after both are ready.
`latest` is promoted only for the current newest stable GitHub Release.
If publication fails, re-run the failed job(s) to reuse the existing build
artifact (retained for 14 days). A complete re-run may rebuild a missing
artifact, but never moves an existing tag or overwrites published assets.
The Release workflow can also be dispatched for an existing tag created
with this release workflow; older tags do not contain the new release
helpers. New manual releases run their own tests before packaging.
