//! Test servers on 127.0.0.1, plain or TLS with a certificate made for the
//! test run (rcgen), and clients that trust exactly that certificate: what
//! Go's httptest.NewServer and NewTLSServer gave the Go tests.

use crate::client::{Client, Roots};
use crate::http::{Conn, Handler, Limits, Stopper, serve_conn};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use std::net::{TcpListener, TcpStream};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

/// The test run's certificate, for 127.0.0.1 and localhost.
pub struct TestCert {
    pub der: Vec<u8>,
    pub pem: String,
    key: Vec<u8>,
}

pub fn test_cert() -> &'static TestCert {
    static CERT: OnceLock<TestCert> = OnceLock::new();
    CERT.get_or_init(|| {
        use base64::Engine;
        let ck = rcgen::generate_simple_self_signed(vec!["127.0.0.1".to_string(), "localhost".to_string()])
            .expect("test certificate");
        let der = ck.cert.der().to_vec();
        let b64 = base64::engine::general_purpose::STANDARD.encode(&der);
        let mut pem = String::from("-----BEGIN CERTIFICATE-----\n");
        for line in b64.as_bytes().chunks(64) {
            pem.push_str(std::str::from_utf8(line).unwrap());
            pem.push('\n');
        }
        pem.push_str("-----END CERTIFICATE-----\n");
        TestCert { der, pem, key: ck.signing_key.serialize_der() }
    })
}

impl Conn for rustls::StreamOwned<rustls::ServerConnection, TcpStream> {
    fn set_read_timeout(&self, d: Option<Duration>) -> std::io::Result<()> {
        self.sock.set_read_timeout(d)
    }
}

/// A server running until the test process ends.
pub struct TestServer {
    /// https://127.0.0.1:<port> or http://...
    pub url: String,
    tls: bool,
}

impl TestServer {
    pub fn start(tls: bool, handler: Arc<dyn Handler>) -> TestServer {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = l.local_addr().unwrap();
        let config = tls.then(|| {
            let c = test_cert();
            let cfg = rustls::ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
                .with_safe_default_protocol_versions()
                .unwrap()
                .with_no_client_auth()
                .with_single_cert(
                    vec![CertificateDer::from(c.der.clone())],
                    PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(c.key.clone())),
                )
                .unwrap();
            Arc::new(cfg)
        });
        std::thread::spawn(move || {
            let stop = Arc::new(Stopper::new());
            for conn in l.incoming() {
                let Ok(conn) = conn else { continue };
                let (handler, stop, config) = (handler.clone(), stop.clone(), config.clone());
                std::thread::spawn(move || match config {
                    Some(cfg) => {
                        let Ok(sc) = rustls::ServerConnection::new(cfg) else {
                            return;
                        };
                        serve_conn(rustls::StreamOwned::new(sc, conn), &*handler, &Limits::default(), &stop);
                    }
                    None => serve_conn(conn, &*handler, &Limits::default(), &stop),
                });
            }
        });
        let scheme = if tls { "https" } else { "http" };
        TestServer { url: format!("{scheme}://{addr}"), tls }
    }

    /// A client that trusts this server's certificate, and nothing else.
    pub fn client(&self) -> Client {
        if self.tls {
            Client::new(Roots::Pem(test_cert().pem.clone().into_bytes()), Duration::from_secs(15), false).unwrap()
        } else {
            plain_client()
        }
    }
}

/// A client for plain HTTP servers (it trusts the test certificate, which
/// nothing plain uses).
pub fn plain_client() -> Client {
    Client::new(Roots::Pem(test_cert().pem.clone().into_bytes()), Duration::from_secs(15), false).unwrap()
}
