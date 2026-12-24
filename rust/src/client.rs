//! Outbound HTTP(S): ureq over rustls with ring, no OpenSSL. Each client
//! trusts the roots its caller names, never a bundle compiled in:
//!
//! - `Roots::System`: the system's roots and SSL_CERT_DIR, read the way
//!   Go read them, so mainbus-ca (mounted at /run/mainbus-ca and named in
//!   SSL_CERT_DIR by the Deployment and the CronJob) is trusted as before.
//! - `Roots::Pem`: only these certificates (the Kubernetes API's CA, a
//!   test server's).
//!
//! Every call has a timeout: the client's, or less when the caller's
//! deadline is nearer. Answers are read up to a limit and returned whatever
//! their status; callers decide what a status means.

use std::io::Read;
use std::sync::Arc;
use std::time::{Duration, Instant};
use ureq::tls::{Certificate, PemItem, RootCerts, TlsConfig, TlsProvider};

/// The certificates a client trusts.
pub enum Roots {
    System,
    Pem(Vec<u8>),
}

/// Go's list of system bundles (crypto/x509, root_linux.go); the first one
/// found is read, unless SSL_CERT_FILE names one.
const CERT_FILES: [&str; 6] = [
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/pki/tls/cacert.pem",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/cert.pem",
];
/// Go's directories, unless SSL_CERT_DIR names others (colon separated).
const CERT_DIRS: [&str; 2] = ["/etc/ssl/certs", "/etc/pki/tls/certs"];

fn pem_certs(pem: &[u8]) -> Vec<Certificate<'static>> {
    ureq::tls::parse_pem(pem)
        .filter_map(|item| match item {
            Ok(PemItem::Certificate(c)) => Some(c),
            _ => None,
        })
        .collect()
}

/// The system's roots as Go's crypto/x509 loads them on Linux: one bundle
/// file, then every file in each directory.
pub fn system_roots() -> Vec<Certificate<'static>> {
    roots_from(std::env::var("SSL_CERT_FILE").ok(), std::env::var("SSL_CERT_DIR").ok())
}

/// The roots for these values of SSL_CERT_FILE and SSL_CERT_DIR.
fn roots_from(cert_file: Option<String>, cert_dir: Option<String>) -> Vec<Certificate<'static>> {
    let mut certs = Vec::new();
    let files: Vec<String> = match cert_file {
        Some(f) if !f.is_empty() => vec![f],
        _ => CERT_FILES.iter().map(|s| s.to_string()).collect(),
    };
    for f in files {
        if let Ok(b) = std::fs::read(&f) {
            certs.extend(pem_certs(&b));
            break;
        }
    }
    let dirs: Vec<String> = match cert_dir {
        Some(d) if !d.is_empty() => d.split(':').map(str::to_string).collect(),
        _ => CERT_DIRS.iter().map(|s| s.to_string()).collect(),
    };
    for d in dirs {
        let Ok(entries) = std::fs::read_dir(&d) else { continue };
        let mut names: Vec<String> =
            entries.filter_map(|e| e.ok()).map(|e| e.file_name().to_string_lossy().into_owned()).collect();
        names.sort();
        for name in names {
            let path = format!("{d}/{name}");
            // Go skips a symlink to another name in the same directory (the
            // hash links of /etc/ssl/certs): its target is read anyway.
            if let Ok(target) = std::fs::read_link(&path)
                && !target.to_string_lossy().contains('/')
            {
                continue;
            }
            if let Ok(b) = std::fs::read(&path) {
                certs.extend(pem_certs(&b));
            }
        }
    }
    certs
}

/// One HTTP client with its roots and timeout.
pub struct Client {
    agent: ureq::Agent,
    timeout: Duration,
}

/// An answer: its status and its body, cut at the caller's limit.
#[derive(Debug)]
pub struct Answer {
    pub status: u16,
    pub body: Vec<u8>,
}

impl Answer {
    /// Go's resp.Status: "404 Not Found".
    pub fn status_line(&self) -> String {
        format!("{} {}", self.status, crate::http::status_text(self.status)).trim_end().to_string()
    }

    /// The body's first n bytes as text, trimmed, for an error.
    pub fn body_start(&self, n: usize) -> String {
        let b = &self.body[..self.body.len().min(n)];
        String::from_utf8_lossy(b).trim().to_string()
    }
}

/// A request to send.
pub struct Call<'a> {
    pub method: &'a str,
    pub url: &'a str,
    pub headers: Vec<(&'a str, String)>,
    pub body: Option<Vec<u8>>,
    /// Bytes of the answer kept; the rest is not read.
    pub limit: u64,
    /// The caller's deadline, if nearer than the client's timeout.
    pub deadline: Option<Instant>,
    /// Refuse plaintext http:// (including after redirects).
    pub https_only: bool,
    /// Override ureq's default redirect limit (0 refuses every redirect).
    pub max_redirects: Option<u32>,
}

impl<'a> Call<'a> {
    pub fn new(method: &'a str, url: &'a str) -> Self {
        Call {
            method,
            url,
            headers: Vec::new(),
            body: None,
            limit: 1 << 20,
            deadline: None,
            https_only: false,
            max_redirects: None,
        }
    }

    pub fn header(mut self, name: &'a str, value: impl Into<String>) -> Self {
        self.headers.push((name, value.into()));
        self
    }

    /// HTTP basic authentication.
    pub fn basic_auth(self, user: &str, password: &str) -> Self {
        use base64::Engine;
        let token = base64::engine::general_purpose::STANDARD.encode(format!("{user}:{password}"));
        self.header("Authorization", format!("Basic {token}"))
    }

    pub fn body(mut self, body: Vec<u8>) -> Self {
        self.body = Some(body);
        self
    }

    pub fn limit(mut self, limit: u64) -> Self {
        self.limit = limit;
        self
    }

    pub fn deadline(mut self, deadline: Option<Instant>) -> Self {
        self.deadline = deadline;
        self
    }

    pub fn https_only(mut self, yes: bool) -> Self {
        self.https_only = yes;
        self
    }

    pub fn max_redirects(mut self, n: u32) -> Self {
        self.max_redirects = Some(n);
        self
    }
}

impl Client {
    /// A client trusting roots, each call at most timeout. proxy_from_env
    /// reads HTTPS_PROXY and the like, as Go's default transport does.
    pub fn new(roots: Roots, timeout: Duration, proxy_from_env: bool) -> Result<Client, String> {
        let certs = match roots {
            Roots::System => system_roots(),
            Roots::Pem(pem) => {
                let c = pem_certs(&pem);
                if c.is_empty() {
                    return Err("no certificate in the PEM data".to_string());
                }
                c
            }
        };
        let tls = TlsConfig::builder()
            .provider(TlsProvider::Rustls)
            .root_certs(RootCerts::Specific(Arc::new(certs)))
            .unversioned_rustls_crypto_provider(Arc::new(rustls::crypto::ring::default_provider()))
            .build();
        let mut cfg = ureq::Agent::config_builder()
            .tls_config(tls)
            .http_status_as_error(false)
            .timeout_global(Some(timeout))
            .user_agent("mainbus");
        if !proxy_from_env {
            cfg = cfg.proxy(None);
        }
        Ok(Client { agent: cfg.build().new_agent(), timeout })
    }

    /// Sends one request. Err only when no answer came: the connection, TLS,
    /// the timeout.
    pub fn send(&self, call: Call) -> Result<Answer, String> {
        let mut timeout = self.timeout;
        if let Some(d) = call.deadline {
            let left = d.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(format!("{} {:?}: context deadline exceeded", go_method(call.method), call.url));
            }
            timeout = timeout.min(left);
        }
        let mut b = ureq::http::Request::builder().method(call.method).uri(call.url);
        for (k, v) in &call.headers {
            b = b.header(*k, v.as_str());
        }
        let req = b
            .body(call.body.unwrap_or_default())
            .map_err(|e| format!("{} {:?}: {e}", go_method(call.method), call.url))?;
        let mut cfg = self.agent.configure_request(req).timeout_global(Some(timeout));
        if call.https_only {
            cfg = cfg.https_only(true);
        }
        if let Some(n) = call.max_redirects {
            cfg = cfg.max_redirects(n);
        }
        let req = cfg.build();
        let resp = match self.agent.run(req) {
            Ok(r) => r,
            Err(e) => return Err(format!("{} {:?}: {e}", go_method(call.method), call.url)),
        };
        let status = resp.status().as_u16();
        let mut body = Vec::new();
        resp.into_body()
            .into_reader()
            .take(call.limit)
            .read_to_end(&mut body)
            .map_err(|e| format!("{} {:?}: {e}", go_method(call.method), call.url))?;
        Ok(Answer { status, body })
    }
}

/// "Get", "Post": how Go's url.Error names the method.
fn go_method(m: &str) -> String {
    let mut c = m.chars();
    match c.next() {
        Some(f) => f.to_ascii_uppercase().to_string() + &c.as_str().to_ascii_lowercase(),
        None => String::new(),
    }
}

/// The path of a URL, without its query (what Go's errors name).
pub fn url_path(url: &str) -> &str {
    let rest = url.split_once("://").map(|(_, r)| r).unwrap_or(url);
    let path = rest.find('/').map(|i| &rest[i..]).unwrap_or("");
    path.split('?').next().unwrap_or("")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn helpers() {
        assert_eq!(url_path("https://h:1/api/v1/x?ref=master"), "/api/v1/x");
        assert_eq!(url_path("http://h"), "");
        assert_eq!(go_method("GET"), "Get");
        let a = Answer { status: 404, body: b"  not here \n".to_vec() };
        assert_eq!(a.status_line(), "404 Not Found");
        assert_eq!(a.body_start(5), "not");
    }

    #[test]
    fn system_roots_follow_ssl_cert_dir() {
        // A directory of our own (a test certificate) next to the system's:
        // both are read. The variable is set for this test's process only.
        let cert = crate::testing::tls::test_cert();
        let dir = std::env::temp_dir().join(format!("mainbus-roots-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("..data")).unwrap();
        std::fs::write(dir.join("..data/ca.crt"), &cert.pem).unwrap();
        let _ = std::fs::remove_file(dir.join("ca.crt"));
        std::os::unix::fs::symlink("..data/ca.crt", dir.join("ca.crt")).unwrap();
        let roots = roots_from(None, Some(format!("/nonexistent:{}", dir.display())));
        assert!(roots.iter().any(|c| c.der() == cert.der.as_slice()), "the mounted CA is not among the roots");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn https_only_and_max_redirects_are_enforced() {
        use crate::http::{Request, Response};
        use crate::testing::FnHandler;
        use crate::testing::tls::TestServer;
        use std::sync::atomic::{AtomicUsize, Ordering};

        let target_hits = Arc::new(AtomicUsize::new(0));
        let hits = target_hits.clone();
        let plain = TestServer::start(
            false,
            Arc::new(FnHandler(move |r: &Request| match r.path.as_str() {
                "/redir-302" => Response::redirect(r, "/target", 302),
                "/redir-307" => Response::redirect(r, "/target", 307),
                "/target" => {
                    hits.fetch_add(1, Ordering::SeqCst);
                    Response::text(200, "reached")
                }
                _ => Response::text(200, "ok"),
            })),
        );
        let c = plain.client();
        assert!(c.send(Call::new("GET", &format!("{}/ok", plain.url)).https_only(true)).is_err());
        for (path, want) in [("/redir-302", 302), ("/redir-307", 307)] {
            let a = c.send(Call::new("GET", &format!("{}{path}", plain.url)).max_redirects(0)).unwrap();
            assert_eq!(a.status, want, "{path}");
        }
        assert_eq!(target_hits.load(Ordering::SeqCst), 0, "redirect target was followed");
        // Without max_redirects(0) the default client follows the redirect.
        let a = c.send(Call::new("GET", &format!("{}/redir-302", plain.url))).unwrap();
        assert_eq!(a.status, 200);
        assert_eq!(target_hits.load(Ordering::SeqCst), 1);
    }
}
