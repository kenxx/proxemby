mod common;

use std::path::PathBuf;
use std::sync::Arc;

use bytes::Bytes;
use common::*;
use http::Request;
use http_body_util::{BodyExt, Empty};
use hyper_util::rt::{TokioExecutor, TokioIo};
use proxemby::logging::Logger;
use proxemby::server::{self, Server};
use rustls::pki_types::ServerName;
use tokio::net::{TcpListener, TcpStream};
use tokio_rustls::TlsConnector;

#[tokio::test]
async fn serves_http1_and_http2_over_pem_tls() {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let seen = Recorder::default();
    let upstream = {
        let seen = seen.clone();
        spawn_upstream(handler(move |req| {
            seen.push(format!(
                "xfp={}",
                req.headers()["x-forwarded-proto"].to_str().unwrap()
            ));
            async { text("ok") }
        }))
        .await
    };

    let cert = rcgen::generate_simple_self_signed(vec!["proxemby".to_owned()]).unwrap();
    let files = PemFiles::new(&cert);
    let tls_config = Arc::new(server::pem_server_config(&files.cert, &files.key).unwrap());

    let proxy = Server::new(
        &test_config(&upstream, "https://proxemby"),
        Logger::discard(),
        None,
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(server::serve_tls(
        listener,
        proxy,
        tls_config,
        None,
        no_shutdown(),
    ));

    let untrusted = rustls::ClientConfig::builder()
        .with_root_certificates(rustls::RootCertStore::empty())
        .with_no_client_auth();
    let tcp = TcpStream::connect(addr).await.unwrap();
    assert!(
        TlsConnector::from(Arc::new(untrusted))
            .connect(ServerName::try_from("proxemby").unwrap(), tcp)
            .await
            .is_err()
    );

    let mut roots = rustls::RootCertStore::empty();
    roots.add(cert.cert.der().clone()).unwrap();
    let mut client_config = rustls::ClientConfig::builder()
        .with_root_certificates(roots)
        .with_no_client_auth();
    let mut http1_config = client_config.clone();
    http1_config.alpn_protocols = vec![b"http/1.1".to_vec()];
    client_config.alpn_protocols = vec![b"h2".to_vec()];
    let tcp = TcpStream::connect(addr).await.unwrap();
    let tls = TlsConnector::from(Arc::new(client_config))
        .connect(ServerName::try_from("proxemby").unwrap(), tcp)
        .await
        .unwrap();
    assert_eq!(tls.get_ref().1.alpn_protocol(), Some(&b"h2"[..]));

    let (mut sender, conn) =
        hyper::client::conn::http2::handshake(TokioExecutor::new(), TokioIo::new(tls))
            .await
            .unwrap();
    tokio::spawn(conn);
    let req = Request::builder()
        .uri("https://proxemby/emby/System/Info")
        .body(Empty::<Bytes>::new())
        .unwrap();
    let resp = sender.send_request(req).await.unwrap();
    assert_eq!(resp.status(), 200);
    assert_eq!(resp.version(), http::Version::HTTP_2);
    assert_eq!(resp.into_body().collect().await.unwrap().to_bytes(), "ok");
    let tcp = TcpStream::connect(addr).await.unwrap();
    let tls = TlsConnector::from(Arc::new(http1_config))
        .connect(ServerName::try_from("proxemby").unwrap(), tcp)
        .await
        .unwrap();
    assert_eq!(tls.get_ref().1.alpn_protocol(), Some(&b"http/1.1"[..]));
    let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(tls))
        .await
        .unwrap();
    tokio::spawn(conn);
    let req = Request::builder()
        .uri("/emby/System/Info")
        .header("host", "proxemby")
        .body(Empty::<Bytes>::new())
        .unwrap();
    let resp = sender.send_request(req).await.unwrap();
    assert_eq!(resp.status(), 200);
    assert_eq!(resp.version(), http::Version::HTTP_11);
    assert_eq!(resp.into_body().collect().await.unwrap().to_bytes(), "ok");
    assert_eq!(seen.values(), vec!["xfp=https", "xfp=https"]);
}

struct PemFiles {
    dir: PathBuf,
    cert: PathBuf,
    key: PathBuf,
}

impl PemFiles {
    fn new(cert: &rcgen::CertifiedKey) -> Self {
        let mut suffix = [0u8; 8];
        getrandom::fill(&mut suffix).unwrap();
        let dir =
            std::env::temp_dir().join(format!("proxemby-tls-test-{}", u64::from_le_bytes(suffix)));
        std::fs::create_dir(&dir).unwrap();
        let paths = Self {
            cert: dir.join("cert.pem"),
            key: dir.join("key.pem"),
            dir,
        };
        std::fs::write(&paths.cert, cert.cert.pem()).unwrap();
        std::fs::write(&paths.key, cert.key_pair.serialize_pem()).unwrap();
        paths
    }
}

impl Drop for PemFiles {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[test]
fn rejects_invalid_or_mismatched_pem() {
    let cert = rcgen::generate_simple_self_signed(vec!["proxemby".to_owned()]).unwrap();
    let other = rcgen::generate_simple_self_signed(vec!["proxemby".to_owned()]).unwrap();
    let files = PemFiles::new(&cert);
    let other_files = PemFiles::new(&other);
    assert!(server::pem_server_config(&files.cert, &other_files.key).is_err());
    assert!(server::pem_server_config(&files.dir.join("missing.pem"), &files.key).is_err());
    std::fs::write(&files.key, "not a key").unwrap();
    assert!(server::pem_server_config(&files.cert, &files.key).is_err());
    std::fs::write(&files.cert, "").unwrap();
    assert!(server::pem_server_config(&files.cert, &other_files.key).is_err());
}

struct ChildGuard(std::process::Child);

impl Drop for ChildGuard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

async fn request_on_tls(
    addr: std::net::SocketAddr,
    cert: &rcgen::CertifiedKey,
    host: &str,
) -> (http::StatusCode, Bytes) {
    let mut roots = rustls::RootCertStore::empty();
    roots.add(cert.cert.der().clone()).unwrap();
    let mut config = rustls::ClientConfig::builder()
        .with_root_certificates(roots)
        .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    let tcp = TcpStream::connect(addr).await.unwrap();
    let tls = TlsConnector::from(Arc::new(config))
        .connect(ServerName::try_from("127.0.0.1").unwrap(), tcp)
        .await
        .unwrap();
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(tls))
        .await
        .unwrap();
    tokio::spawn(connection);
    let resp = sender
        .send_request(
            Request::builder()
                .uri("/emby/System/Info")
                .header("host", host)
                .body(Empty::<Bytes>::new())
                .unwrap(),
        )
        .await
        .unwrap();
    (
        resp.status(),
        resp.into_body().collect().await.unwrap().to_bytes(),
    )
}

#[tokio::test]
async fn binary_multi_tls_routes_by_listener_and_overrides_certificate() {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let forwarded = Recorder::default();
    let a = {
        let forwarded = forwarded.clone();
        spawn_upstream(handler(move |req| {
            forwarded.push(req.headers()["x-forwarded-host"].to_str().unwrap());
            async { text("A") }
        }))
        .await
    };
    let b = {
        let forwarded = forwarded.clone();
        spawn_upstream(handler(move |req| {
            forwarded.push(req.headers()["x-forwarded-host"].to_str().unwrap());
            async { text("B") }
        }))
        .await
    };
    let c = spawn_upstream(handler(|_| async { text("C") })).await;
    let d = spawn_upstream(handler(|_| async { text("D") })).await;
    let default = rcgen::generate_simple_self_signed(vec![
        "127.0.0.1".to_owned(),
        "c.example.com".to_owned(),
        "d.example.com".to_owned(),
    ])
    .unwrap();
    let override_cert = rcgen::generate_simple_self_signed(vec!["127.0.0.1".to_owned()]).unwrap();
    let default_files = PemFiles::new(&default);
    let override_files = PemFiles::new(&override_cert);

    // Retain the disabled HTTP and legacy TLS addresses so startup would fail
    // if either listener were still opened.
    let http = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let legacy = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let first = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let second = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let shared = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let first_addr = first.local_addr().unwrap();
    let second_addr = second.local_addr().unwrap();
    let shared_addr = shared.local_addr().unwrap();
    let config_path = default_files.dir.join("proxemby.toml");
    std::fs::write(
        &config_path,
        format!(
            r#"
[[routes]]
upstream_url = "{a}"
public_url = "https://{first_addr}"
[[routes]]
upstream_url = "{b}"
public_url = "https://{second_addr}"
[[routes]]
upstream_url = "{c}"
public_url = "https://c.example.com:{shared_port}"
[[routes]]
upstream_url = "{d}"
public_url = "https://d.example.com:{shared_port}"
[server]
http_enable = false
http_addr = "{http}"
[tls]
enable = true
addr = "{legacy}"
cert_file = "{default_cert}"
key_file = "{default_key}"
[[tls.servers]]
addr = "{first_addr}"
[[tls.servers]]
addr = "{second_addr}"
cert_file = "{override_cert}"
key_file = "{override_key}"
[[tls.servers]]
addr = "{shared_addr}"
"#,
            http = http.local_addr().unwrap(),
            legacy = legacy.local_addr().unwrap(),
            shared_port = shared_addr.port(),
            default_cert = default_files.cert.display(),
            default_key = default_files.key.display(),
            override_cert = override_files.cert.display(),
            override_key = override_files.key.display(),
        ),
    )
    .unwrap();
    drop((first, second, shared));
    let mut child = ChildGuard(
        std::process::Command::new(env!("CARGO_BIN_EXE_proxemby"))
            .arg("--config")
            .arg(&config_path)
            .env_clear()
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::inherit())
            .spawn()
            .unwrap(),
    );
    tokio::time::timeout(std::time::Duration::from_secs(10), async {
        loop {
            assert!(
                child.0.try_wait().unwrap().is_none(),
                "proxy failed to start"
            );
            if TcpStream::connect(first_addr).await.is_ok()
                && TcpStream::connect(second_addr).await.is_ok()
                && TcpStream::connect(shared_addr).await.is_ok()
            {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
    })
    .await
    .unwrap();
    // A client-supplied Host (including a different route's port) cannot
    // change which listener's route handles this connection.
    let (status, body) = request_on_tls(first_addr, &default, &second_addr.to_string()).await;
    assert_eq!(status, 200);
    assert_eq!(body, "A");
    let (status, body) = request_on_tls(second_addr, &override_cert, &first_addr.to_string()).await;
    assert_eq!(status, 200);
    assert_eq!(body, "B");
    assert_eq!(
        forwarded.values(),
        [first_addr.to_string(), second_addr.to_string()]
    );

    let (status, body) = request_on_tls(
        shared_addr,
        &default,
        &format!("c.example.com:{}", second_addr.port()),
    )
    .await;
    assert_eq!(status, 200);
    assert_eq!(body, "C");
    let (status, body) = request_on_tls(shared_addr, &default, "d.example.com").await;
    assert_eq!(status, 200);
    assert_eq!(body, "D");
    assert_eq!(
        request_on_tls(shared_addr, &default, "unknown.example.com")
            .await
            .0,
        404
    );

    // Only the overridden certificate is trusted on the second port.
    let mut roots = rustls::RootCertStore::empty();
    roots.add(default.cert.der().clone()).unwrap();
    let client = rustls::ClientConfig::builder()
        .with_root_certificates(roots)
        .with_no_client_auth();
    assert!(
        TlsConnector::from(Arc::new(client))
            .connect(
                ServerName::try_from("127.0.0.1").unwrap(),
                TcpStream::connect(second_addr).await.unwrap(),
            )
            .await
            .is_err()
    );
    drop((http, legacy));
}
