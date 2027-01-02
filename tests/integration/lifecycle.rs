use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::common::*;
use http::StatusCode;
use proxemby::logging::Logger;
use proxemby::server::{self, Server, Shutdown};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::Notify;

const HEADER_TIMEOUT: Duration = Duration::from_millis(200);

fn quiet() -> Logger {
    Logger::discard()
}

/// A mock upstream whose headers cannot arrive until the test releases it.
/// Notify once the request is in flight rather than guessing with sleeps.
struct PendingUpstream {
    url: String,
    arrived: Arc<Notify>,
    release: Arc<Notify>,
}

impl PendingUpstream {
    async fn new() -> Self {
        let arrived = Arc::new(Notify::new());
        let release = Arc::new(Notify::new());
        let url = {
            let arrived = arrived.clone();
            let release = release.clone();
            spawn_upstream(handler(move |_| {
                let arrived = arrived.clone();
                let release = release.clone();
                async move {
                    arrived.notify_one();
                    release.notified().await;
                    text("helloworld")
                }
            }))
            .await
        };
        Self {
            url,
            arrived,
            release,
        }
    }

    async fn wait_for_request(&self) {
        tokio::time::timeout(Duration::from_secs(2), self.arrived.notified())
            .await
            .expect("upstream did not receive the request");
    }
}

/// Send headers immediately, then send the body in two halves separated by a
/// real delay longer than the configured response-header timeout.
async fn spawn_split_body_upstream(body_delay: Duration) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        loop {
            let Ok((mut stream, _)) = listener.accept().await else {
                return;
            };
            tokio::spawn(async move {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf).await;
                let _ = stream
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nhello")
                    .await;
                tokio::time::sleep(body_delay).await;
                let _ = stream.write_all(b"world").await;
            });
        }
    });
    format!("http://{addr}")
}

#[tokio::test]
async fn response_header_timeout_returns_gateway_timeout() {
    let upstream = PendingUpstream::new().await;
    let mut cfg = test_config(&upstream.url, "http://proxemby");
    cfg.response_header_timeout = Some(HEADER_TIMEOUT);
    let proxy = spawn_proxy(&cfg, quiet()).await;

    let start = Instant::now();
    let resp = tokio::time::timeout(
        Duration::from_secs(2),
        get(proxy, "proxemby", "/emby/System/Info", &[]),
    )
    .await
    .expect("proxy did not return a header timeout");
    assert_eq!(resp.status, StatusCode::GATEWAY_TIMEOUT);
    assert!(start.elapsed() >= HEADER_TIMEOUT);
    upstream.wait_for_request().await;
}

#[tokio::test]
async fn response_header_timeout_does_not_limit_the_body() {
    let upstream = spawn_split_body_upstream(HEADER_TIMEOUT * 2).await;
    let mut cfg = test_config(&upstream, "http://proxemby");
    cfg.response_header_timeout = Some(HEADER_TIMEOUT);
    let proxy = spawn_proxy(&cfg, quiet()).await;

    let resp = get(proxy, "proxemby", "/emby/Videos/1/stream", &[]).await;
    assert_eq!(resp.status, StatusCode::OK);
    assert_eq!(resp.body, "helloworld");
}

#[tokio::test]
async fn graceful_shutdown_finishes_in_flight_requests() {
    let upstream = PendingUpstream::new().await;
    let cfg = test_config(&upstream.url, "http://proxemby");
    let _ = rustls::crypto::ring::default_provider().install_default();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let shutdown = Shutdown::new();
    let signal = shutdown.signal();
    let serving = tokio::spawn(server::serve_http(
        listener,
        Server::new(&cfg, quiet(), None),
        shutdown.signal(),
    ));

    let in_flight =
        tokio::spawn(async move { get(addr, "proxemby", "/emby/System/Info", &[]).await });
    upstream.wait_for_request().await;

    let stopping = tokio::spawn(shutdown.shutdown(Duration::from_secs(5)));
    tokio::time::timeout(Duration::from_secs(2), signal.triggered())
        .await
        .expect("shutdown was not triggered");
    drop(signal);
    assert!(!in_flight.is_finished(), "request ended before shutdown");
    upstream.release.notify_one();

    assert!(stopping.await.unwrap(), "connections did not finish");
    let resp = in_flight.await.unwrap();
    assert_eq!(
        (resp.status, resp.body.as_str()),
        (StatusCode::OK, "helloworld")
    );

    // The listener is closed once shutdown starts.
    serving.await.unwrap().unwrap();
    assert!(tokio::net::TcpStream::connect(addr).await.is_err());
}

#[tokio::test]
async fn graceful_shutdown_gives_up_after_grace_period() {
    let upstream = PendingUpstream::new().await;
    let mut cfg = test_config(&upstream.url, "http://proxemby");
    cfg.response_header_timeout = None;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let shutdown = Shutdown::new();
    tokio::spawn(server::serve_http(
        listener,
        Server::new(&cfg, quiet(), None),
        shutdown.signal(),
    ));

    let in_flight =
        tokio::spawn(async move { get(addr, "proxemby", "/emby/System/Info", &[]).await });
    upstream.wait_for_request().await;

    let grace = Duration::from_millis(300);
    let start = Instant::now();
    assert!(!shutdown.shutdown(grace).await);
    assert!(start.elapsed() >= grace);
    assert!(
        start.elapsed() < Duration::from_secs(2),
        "{:?}",
        start.elapsed()
    );
    in_flight.abort();
}
