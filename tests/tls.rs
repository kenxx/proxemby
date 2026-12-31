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
