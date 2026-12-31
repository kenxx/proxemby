//! The HTTP side of proxemby: host routing, connection serving and the shared
//! upstream clients.

mod admin;
mod auth_gate;
mod body;
mod client_filter;
mod route;
mod shutdown;
mod tls;

use std::collections::HashMap;
use std::convert::Infallible;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use http::header::{self, HeaderMap, HeaderName, HeaderValue};
use http::{Request, Response, StatusCode};
use hyper::body::Incoming;
use hyper::service::service_fn;
use hyper_rustls::HttpsConnector;
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::{TokioExecutor, TokioIo, TokioTimer};
use hyper_util::server::conn::auto;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::net::{TcpListener, TcpStream};

pub use admin::serve_admin;
pub use body::ProxyBody;
pub use shutdown::{Shutdown, ShutdownSignal};
pub use tls::{client_config, pem_server_config, serve_tls, server_config};

use crate::auth::Store;
use crate::config::Config;
use crate::logging::Logger;
use crate::stats::Stats;
use crate::util::{hostname, sanitize_request_uri, unmap};
use route::RouteProxy;

pub(crate) const RESOURCE_PREFIX: &str = "/_proxy/";

type HttpClient = Client<HttpsConnector<HttpConnector>, ProxyBody>;

/// Upstream HTTP clients shared by every route so connections are pooled.
pub(crate) struct Clients {
    /// Negotiates HTTP/2 or HTTP/1.1 via ALPN.
    pub default: HttpClient,
    /// HTTP/1.1 only, for protocol upgrades such as WebSocket.
    pub http1: HttpClient,
}

impl Clients {
    fn new() -> Clients {
        let _ = rustls::crypto::ring::default_provider().install_default();
        Clients {
            default: build_client(true),
            http1: build_client(false),
        }
    }
}

fn build_client(http2: bool) -> HttpClient {
    let mut http = HttpConnector::new();
    http.enforce_http(false);
    http.set_nodelay(true);
    http.set_keepalive(Some(Duration::from_secs(60)));
    http.set_connect_timeout(Some(Duration::from_secs(30)));

    let builder = hyper_rustls::HttpsConnectorBuilder::new()
        .with_tls_config(client_config())
        .https_or_http()
        .enable_http1();
    let connector = if http2 {
        builder.enable_http2().wrap_connector(http)
    } else {
        builder.wrap_connector(http)
    };

    Client::builder(TokioExecutor::new())
        .pool_timer(TokioTimer::new())
        .timer(TokioTimer::new())
        .pool_idle_timeout(Duration::from_secs(90))
        .http2_adaptive_window(true)
        .build(connector)
}

/// Information about the client connection a request arrived on.
#[derive(Clone, Copy, Debug)]
pub struct ConnInfo {
    pub remote: SocketAddr,
    pub tls: bool,
    pub local_port: Option<u16>,
}

pub struct Server {
    routes: HashMap<String, Arc<RouteProxy>>,
    tls_routes: HashMap<u16, HashMap<String, Arc<RouteProxy>>>,
    multi_tls: bool,
    stats: Option<Arc<Stats>>,
    logger: Logger,
}

/// The statistics name of each route: legacy hostname or public host and port.
pub fn route_names(cfg: &Config) -> Vec<String> {
    cfg.routes
        .iter()
        .map(|route| route.key(cfg.multi_tls()))
        .collect()
}

impl Server {
    /// Builds the server. `store` keeps sessions for the allowed-users check
    /// and is ignored when `cfg.allowed_users` is empty.
    /// Traffic is counted in memory when `cfg.stats_enable` is set.
    pub fn new(cfg: &Config, logger: Logger, store: Option<Arc<Store>>) -> Arc<Server> {
        let stats = cfg
            .stats_enable
            .then(|| Arc::new(Stats::memory(&route_names(cfg))));
        Server::with_stats(cfg, logger, store, stats)
    }

    /// Like [`Server::new`], recording traffic in `stats`, which must have
    /// been created with [`route_names`] of the same config. `None` disables
    /// traffic statistics.
    pub fn with_stats(
        cfg: &Config,
        logger: Logger,
        store: Option<Arc<Store>>,
        stats: Option<Arc<Stats>>,
    ) -> Arc<Server> {
        let store = if cfg.allowed_users.is_empty() {
            None
        } else {
            Some(store.unwrap_or_else(|| Arc::new(Store::memory())))
        };
        let cfg = Arc::new(cfg.clone());
        let clients = Arc::new(Clients::new());
        let multi_tls = cfg.multi_tls();
        let mut routes = HashMap::new();
        let mut tls_routes: HashMap<u16, HashMap<String, Arc<RouteProxy>>> = HashMap::new();
        for route in &cfg.routes {
            let name = route.key(multi_tls);
            let route_logger = logger.with(vec![
                ("route", name.clone().into()),
                ("public_url", route.public_url.to_string().into()),
                ("upstream_url", route.upstream_url.to_string().into()),
            ]);
            let route_stats = stats.as_ref().map(|stats| {
                stats
                    .route(&name)
                    .expect("stats are created from the same routes")
            });
            let proxy = Arc::new(RouteProxy::new(
                cfg.clone(),
                route.clone(),
                clients.clone(),
                store.clone(),
                route_stats,
                route_logger,
            ));
            if multi_tls && route.public_url.scheme == "https" {
                tls_routes
                    .entry(route.public_port().expect("validated public port"))
                    .or_default()
                    .insert(
                        route.public_url.hostname().to_ascii_lowercase(),
                        proxy.clone(),
                    );
            }
            routes.insert(name, proxy);
        }
        Arc::new(Server {
            routes,
            tls_routes,
            multi_tls,
            stats,
            logger,
        })
    }

    /// The traffic statistics, or `None` when they are disabled.
    pub fn stats(&self) -> Option<&Arc<Stats>> {
        self.stats.as_ref()
    }

    pub async fn handle(&self, req: Request<Incoming>, conn: ConnInfo) -> Response<ProxyBody> {
        let host = request_host(&req);
        let route = if self.multi_tls && conn.tls {
            // Never take the port from a client-supplied Host or :authority.
            conn.local_port
                .and_then(|port| self.tls_routes.get(&port))
                .and_then(|routes| {
                    if routes.len() == 1 {
                        routes.values().next()
                    } else {
                        routes.get(&hostname(host).to_ascii_lowercase())
                    }
                })
        } else if self.multi_tls {
            // Plain HTTP, when independently enabled, uses the public authority.
            host.parse::<http::uri::Authority>()
                .ok()
                .and_then(|authority| {
                    let name = hostname(host).to_ascii_lowercase();
                    let port = authority.port_u16().unwrap_or(80);
                    let key = if name.contains(':') {
                        format!("[{name}]:{port}")
                    } else {
                        format!("{name}:{port}")
                    };
                    self.routes.get(&key)
                })
        } else {
            self.routes.get(&hostname(host).to_ascii_lowercase())
        };
        match route {
            Some(route) => route.clone().handle(req, conn).await,
            None => {
                debug!(self.logger, "route miss", "host" => host, "path" => sanitize_request_uri(req.uri().path(), req.uri().query()));
                text_response(StatusCode::NOT_FOUND, "404 page not found")
            }
        }
    }
}

/// Returns the request host like Go's `Request.Host`: the URI authority for
/// HTTP/2 or absolute-form requests, otherwise the `Host` header.
pub(crate) fn request_host<B>(req: &Request<B>) -> &str {
    if let Some(authority) = req.uri().authority() {
        return authority.as_str();
    }
    req.headers()
        .get(header::HOST)
        .and_then(|h| h.to_str().ok())
        .unwrap_or("")
}

/// Serves one client connection (HTTP/1.1 with upgrades, or HTTP/2).
///
/// When `signal` fires, in-flight requests finish and the connection closes:
/// HTTP/1.1 stops keep-alive and HTTP/2 sends GOAWAY.
pub async fn serve_connection<IO>(
    io: IO,
    server: Arc<Server>,
    conn: ConnInfo,
    signal: ShutdownSignal,
) where
    IO: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let service = service_fn(move |req| {
        let server = server.clone();
        async move { Ok::<_, Infallible>(server.handle(req, conn).await) }
    });
    let mut builder = auto::Builder::new(TokioExecutor::new());
    builder.http1().timer(TokioTimer::new()).keep_alive(true);
    builder
        .http2()
        .timer(TokioTimer::new())
        .adaptive_window(true);
    let connection = builder.serve_connection_with_upgrades(TokioIo::new(io), service);
    tokio::pin!(connection);
    tokio::select! {
        _ = connection.as_mut() => return,
        _ = signal.triggered() => {}
    }
    connection.as_mut().graceful_shutdown();
    let _ = connection.await;
}

/// Accepts plain HTTP connections until `signal` fires.
pub async fn serve_http(
    listener: TcpListener,
    server: Arc<Server>,
    signal: ShutdownSignal,
) -> std::io::Result<()> {
    while let Some((stream, remote)) = accept(&listener, &signal).await? {
        let conn = prepare_stream(&stream, remote, false);
        tokio::spawn(serve_connection(
            stream,
            server.clone(),
            conn,
            signal.clone(),
        ));
    }
    Ok(())
}

/// Waits for the next connection, or returns `None` once shutdown starts.
pub(crate) async fn accept(
    listener: &TcpListener,
    signal: &ShutdownSignal,
) -> std::io::Result<Option<(TcpStream, SocketAddr)>> {
    loop {
        tokio::select! {
            biased;
            _ = signal.triggered() => return Ok(None),
            accepted = listener.accept() => match accepted {
                Ok(accepted) => return Ok(Some(accepted)),
                Err(e) if is_transient_accept_error(&e) => {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
                Err(e) => return Err(e),
            },
        }
    }
}

pub fn prepare_stream(stream: &TcpStream, remote: SocketAddr, tls: bool) -> ConnInfo {
    let _ = stream.set_nodelay(true);
    ConnInfo {
        remote: SocketAddr::new(unmap(remote.ip()), remote.port()),
        tls,
        local_port: None,
    }
}

fn is_transient_accept_error(e: &std::io::Error) -> bool {
    use std::io::ErrorKind::*;
    matches!(
        e.kind(),
        ConnectionAborted | ConnectionReset | Interrupted | WouldBlock
    ) || e
        .raw_os_error()
        .is_some_and(|code| code == 24 || code == 23)
}

/// Binds a Go-style listen address such as `:8080` (all interfaces).
pub async fn bind(addr: &str) -> std::io::Result<TcpListener> {
    if let Some(port) = addr.strip_prefix(':') {
        return match TcpListener::bind(format!("[::]:{port}")).await {
            Ok(listener) => Ok(listener),
            Err(_) => TcpListener::bind(format!("0.0.0.0:{port}")).await,
        };
    }
    TcpListener::bind(addr).await
}

/// A plain-text error response like Go's `http.Error`.
pub(crate) fn text_response(status: StatusCode, msg: &str) -> Response<ProxyBody> {
    let mut resp = Response::new(ProxyBody::full(format!("{msg}\n")));
    *resp.status_mut() = status;
    let headers = resp.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/plain; charset=utf-8"),
    );
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    resp
}

pub(crate) fn empty_response(status: StatusCode) -> Response<ProxyBody> {
    let mut resp = Response::new(ProxyBody::Empty);
    *resp.status_mut() = status;
    resp
}

const HOP_BY_HOP: &[&str] = &[
    "connection",
    "proxy-connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
];

fn header_values_contain_token(headers: &HeaderMap, name: &HeaderName, token: &str) -> bool {
    headers
        .get_all(name)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .any(|t| t.trim().eq_ignore_ascii_case(token))
}

/// Returns the requested upgrade protocol, if any.
pub(crate) fn upgrade_type(headers: &HeaderMap) -> Option<HeaderValue> {
    if !header_values_contain_token(headers, &header::CONNECTION, "upgrade") {
        return None;
    }
    headers.get(header::UPGRADE).cloned()
}

/// Removes hop-by-hop headers, including the ones named in `Connection`.
pub(crate) fn remove_hop_by_hop(headers: &mut HeaderMap) {
    let named: Vec<HeaderName> = headers
        .get_all(header::CONNECTION)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .filter_map(|t| HeaderName::from_bytes(t.trim().as_bytes()).ok())
        .collect();
    for name in named {
        headers.remove(name);
    }
    for name in HOP_BY_HOP {
        headers.remove(*name);
    }
}

/// Prepares client request headers for forwarding like Go's
/// `httputil.ReverseProxy`: drops hop-by-hop and forwarding headers, keeps
/// `Te: trailers` and re-adds upgrade headers.
pub(crate) fn prepare_outbound_headers(headers: &mut HeaderMap, upgrade: Option<&HeaderValue>) {
    let te_trailers = header_values_contain_token(headers, &header::TE, "trailers");
    remove_hop_by_hop(headers);
    if te_trailers {
        headers.insert(header::TE, HeaderValue::from_static("trailers"));
    }
    if let Some(upgrade) = upgrade {
        headers.insert(header::CONNECTION, HeaderValue::from_static("Upgrade"));
        headers.insert(header::UPGRADE, upgrade.clone());
    }
    for name in [
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
    ] {
        headers.remove(name);
    }
    headers.remove(header::HOST);
}

/// Formats an error with its source chain.
pub(crate) fn error_chain(err: &(dyn std::error::Error + 'static)) -> String {
    let mut out = err.to_string();
    let mut source = err.source();
    while let Some(e) = source {
        out.push_str(": ");
        out.push_str(&e.to_string());
        source = e.source();
    }
    out
}
