use std::path::Path;
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
use rustls::server::{Acceptor, ResolvesServerCert};
use rustls::sign::{CertifiedKey, SingleCertAndKey};
use rustls::{ClientConfig, RootCertStore, ServerConfig};
use tokio::io::AsyncWriteExt;
use tokio::net::TcpListener;
use tokio_rustls::LazyConfigAcceptor;

use super::{Server, ShutdownSignal, accept, prepare_stream, serve_connection};

const TLS_HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(30);

fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

/// Client TLS settings for upstream and ACME connections. System roots are
/// preferred, like Go; the bundled Mozilla roots are used when none load.
pub fn client_config() -> ClientConfig {
    static ROOTS: OnceLock<Arc<RootCertStore>> = OnceLock::new();
    let roots = ROOTS.get_or_init(|| {
        let mut roots = RootCertStore::empty();
        for cert in rustls_native_certs::load_native_certs().certs {
            let _ = roots.add(cert);
        }
        if roots.is_empty() {
            roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        }
        Arc::new(roots)
    });
    ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .expect("ring supports the default protocol versions")
        .with_root_certificates(roots.clone())
        .with_no_client_auth()
}

/// Server TLS settings offering HTTP/2 and HTTP/1.1 with session resumption.
pub fn server_config(resolver: Arc<dyn ResolvesServerCert>) -> ServerConfig {
    let mut config = ServerConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .expect("ring supports the default protocol versions")
        .with_no_client_auth()
        .with_cert_resolver(resolver);
    config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    // Session tickets let clients resume TLS 1.3 sessions without a full handshake.
    if let Ok(ticketer) = rustls::crypto::ring::Ticketer::new() {
        config.ticketer = ticketer;
    }
    config
}

/// Loads a PEM certificate chain and its matching unencrypted private key.
/// The first certificate is the server certificate; remaining certificates
/// are intermediates. No ACME client is needed.
pub fn pem_server_config(cert_file: &Path, key_file: &Path) -> Result<ServerConfig, String> {
    let certs = CertificateDer::pem_file_iter(cert_file)
        .and_then(|certs| certs.collect::<Result<Vec<_>, _>>())
        .map_err(|e| format!("load TLS certificates {}: {e}", cert_file.display()))?;
    if certs.is_empty() {
        return Err(format!("no TLS certificates in {}", cert_file.display()));
    }
    let key = PrivateKeyDer::from_pem_file(key_file)
        .map_err(|e| format!("load TLS private key {}: {e}", key_file.display()))?;
    let certified = CertifiedKey::from_der(certs, key, &provider())
        .map_err(|e| format!("invalid TLS certificate and private key: {e}"))?;
    Ok(server_config(Arc::new(SingleCertAndKey::from(certified))))
}

/// Accepts TLS connections until `signal` fires. ACME TLS-ALPN-01 validation
/// handshakes are answered with `challenge` when it is set.
pub async fn serve_tls(
    listener: TcpListener,
    server: Arc<Server>,
    config: Arc<ServerConfig>,
    challenge: Option<Arc<ServerConfig>>,
    signal: ShutdownSignal,
) -> std::io::Result<()> {
    let port = listener.local_addr()?.port();
    while let Some((stream, remote)) = accept(&listener, &signal).await? {
        let mut conn = prepare_stream(&stream, remote, true);
        conn.local_port = Some(port);
        let server = server.clone();
        let config = config.clone();
        let challenge = challenge.clone();
        let signal = signal.clone();
        tokio::spawn(async move {
            let handshake = async {
                let start = LazyConfigAcceptor::new(Acceptor::default(), stream).await?;
                if let Some(challenge) = challenge {
                    if rustls_acme::is_tls_alpn_challenge(&start.client_hello()) {
                        let mut tls = start.into_stream(challenge).await?;
                        tls.shutdown().await?;
                        return Ok(None);
                    }
                }
                start.into_stream(config).await.map(Some)
            };
            if let Ok(Ok(Some(tls))) = tokio::time::timeout(TLS_HANDSHAKE_TIMEOUT, handshake).await
            {
                serve_connection(tls, server, conn, signal).await;
            }
        });
    }
    Ok(())
}
