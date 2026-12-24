//! `mainbus kubeconfig -e <env> | --domain <domain> [--ca <file>]
//! [--output <file>] [--force]`
//! (https://docs.hardstaq.com/mainbus/cluster-access.html#a-kubeconfig-from-any-browser-mainbus-kubeconfig): a kubeconfig for a person of the
//! installation, signed in with the OAuth 2.0 device authorization grant
//! (RFC 8628) at the installation's authentik. The CLI asks authentik for a
//! device code, shows the verification URL and the user code, and polls the
//! token endpoint while the person signs in from any browser on any device
//! (a phone); the file it writes holds that person's own ID token of the
//! application `kubernetes-device` (a public client with the device code
//! grant only and no refresh token, whose audience the API server accepts),
//! valid 24 hours (the provider's access_token_validity,
//! platform/authentik/blueprints/kubernetes.yaml) and never refreshed: the
//! verb is run again. authentik asks the person to approve every such
//! sign-in (a consent stage in mode always_require), so a device code link
//! opened in a signed-in browser yields nothing without that click. Nothing
//! here needs a browser on this machine, so it works on a headless server.
//!
//! Two ways to find the installation, exactly one of them:
//!
//! `-e <env>`, the operator's, reads on this machine, none of it a
//! credential it uses:
//! - the environment's domain (authentik is `https://auth.<domain>`);
//! - mainbus-ca's root, `.secrets/mainbus-ca.crt` (the resolver's field
//!   `ca`), the CA of authentik's web certificate, which curl trusts;
//! - the API server's address and the cluster's CA from the cluster entry of
//!   the administrator's kubeconfig, `.secrets/kubeconfig` (field
//!   `kubeconfig`): `server`, written by the kubeconfig role as
//!   `https://<mainbus_api_endpoint>:6443`, the Flux variable
//!   `api_server_url` of the MainBus UI's page, and
//!   `certificate-authority-data`. Only those two lines are read; its client
//!   certificate is never read, used or copied, and nothing here calls the
//!   API server. No other file of the environment repository holds the
//!   cluster's CA, and taking it from the API server's TLS handshake would
//!   trust whoever answers first.
//!
//! `--domain <domain>`, anyone's (a customer has no environment
//! repository): this binary alone, no checkout, no config file, no
//! resolver, no toolchain, no kubectl (src/main.rs runs it before looking
//! for any). It reads `https://ui.<domain>/kubectl/cluster`, the MainBus
//! UI's public document (rust/src/ui/kubectl.rs): the installation's name,
//! the API server, its CA as PEM, authentik's issuer and client ID for
//! `kubernetes-device`. curl trusts the system's CAs there (where the person
//! installed mainbus-ca,
//! https://docs.hardstaq.com/mainbus/customer-manual.html#kubectl-get-a-kubeconfig-with-mainbus-kubeconfig) or, with --ca <file>, that
//! file only; the same for authentik. The issuer must be exactly the
//! application's at authentik of the domain named,
//! `https://auth.<domain>/application/o/kubernetes-device/`, and the client
//! ID `kubernetes-device`: a document that names another is refused, so
//! nothing it says sends the sign-in elsewhere. The device code and the
//! token endpoints are always `https://auth.<domain>`'s. A token whose
//! groups hold an operator's (mainbus-admins, mainbus-viewers) is not
//! written here: the API server and its CA come from that document, and an
//! operator's token goes only where the operator's own environment
//! repository says (`-e <env>`), never where a web page says (ADR-0017).
//! For a customer's token, the API server and the SHA-256 fingerprint of
//! its CA are shown before the sign-in and with the file, so a person can
//! compare them with the operator's values.
//!
//! HTTPS is curl's (the CLI has no crate, ADR-0043): each request's form goes
//! to curl on stdin, so no code reaches a process's command line, and curl
//! is held to https, follows no redirect, trusts the CAs above, and reads no
//! ~/.curlrc (`-q` first), which could turn any of that off. The
//! token comes straight from authentik's token endpoint over that verified
//! connection, so its signature is not checked again here (OpenID Connect
//! Core 1.0, 3.1.3.7); the API server checks it on every request.
//!
//! The file: never the operator's default kubeconfig ($KUBECONFIG,
//! ~/.kube/config) nor the environment's `.secrets/kubeconfig`; by default
//! `mainbus-<installation>.kubeconfig` in the current directory (with -e,
//! the environment's name); mode 0600; an existing file is replaced only
//! with --force, on every stage (nothing is destroyed but that file), and
//! never silently.

use std::ffi::OsString;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

use super::{Ctx, Exit, Step, refuse};
use crate::commands::DOMAIN_VAR;
use crate::run::clock;

/// mainbus kubeconfig's public client (blueprints/kubernetes.yaml): the
/// device code grant only, no refresh token, a consent every time; the
/// audience an API server authenticator accepts (cluster_access_oidc_clients).
/// kubelogin's client `kubernetes` no longer has the grant.
pub const CLIENT_ID: &str = "kubernetes-device";
/// The operator's groups (platform/cluster-access/rbac.yaml: cluster-admin,
/// view). With --domain a token holding one is not written.
pub const OPERATOR_GROUPS: [&str; 2] = ["mainbus-admins", "mainbus-viewers"];
/// openid for the ID token, profile for the groups claim (MainBus's profile
/// mapping), email as kubelogin asks; no offline_access: no refresh token.
pub const SCOPE: &str = "openid profile email";
pub const GRANT: &str = "urn:ietf:params:oauth:grant-type:device_code";
/// The API server's prefix for the username (oidc:<sub>) and the groups
/// (ansible/roles/cluster_access, the AuthenticationConfiguration).
pub const PREFIX: &str = "oidc:";
/// For the tests only: authentik at this loopback http URL in place of
/// https://auth.<domain> (tests/cluster_access/device_code_live.py, and the
/// fake authentik of cli/tests/kubeconfig.rs). Nothing else is accepted.
/// Read by a test build only (TEST_HOOKS).
pub const TEST_URL_VAR: &str = "MAINBUS_KUBECONFIG_AUTHENTIK";
/// For the tests only: the MainBus UI at this loopback URL, http or https,
/// in place of https://ui.<domain> (cli/tests/kubeconfig.rs). Nothing else
/// is accepted. Read by a test build only (TEST_HOOKS).
pub const TEST_UI_VAR: &str = "MAINBUS_KUBECONFIG_UI";
/// Whether this build reads TEST_URL_VAR and TEST_UI_VAR: a build with
/// debug assertions (cargo test, cargo build, tests/bin/under_test.py,
/// which the live test runs) does; a release build (bin/mainbus,
/// mainbus cli-install, the binary handed to a customer) never does, so
/// no environment variable turns its https into a loopback's http.
pub const TEST_HOOKS: bool = cfg!(debug_assertions);
/// The MainBus UI's document for --domain (rust/src/ui/kubectl.rs).
pub const CLUSTER_PATH: &str = "/kubectl/cluster";

// --- JSON, as much as authentik's answers and a token's claims need -------

#[derive(Debug, Clone, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(Vec<(String, Json)>),
}

impl Json {
    pub fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(m) => m.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn str(&self, key: &str) -> Option<&str> {
        match self.get(key) {
            Some(Json::Str(s)) => Some(s),
            _ => None,
        }
    }

    /// A whole, non-negative number.
    pub fn int(&self, key: &str) -> Option<i64> {
        match self.get(key) {
            Some(Json::Num(n)) if n.fract() == 0.0 && *n >= 0.0 && *n < 9.0e15 => Some(*n as i64),
            _ => None,
        }
    }
}

pub fn parse_json(text: &str) -> Result<Json, String> {
    let mut p = JsonParser { s: text.as_bytes(), i: 0, depth: 0 };
    let v = p.value()?;
    p.ws();
    if p.i != p.s.len() {
        return Err(format!("JSON: unexpected text at byte {}", p.i));
    }
    Ok(v)
}

struct JsonParser<'a> {
    s: &'a [u8],
    i: usize,
    depth: usize,
}

impl JsonParser<'_> {
    fn ws(&mut self) {
        while self.i < self.s.len() && matches!(self.s[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }

    fn err<T>(&self, what: &str) -> Result<T, String> {
        Err(format!("JSON: {what} at byte {}", self.i))
    }

    fn eat(&mut self, lit: &str) -> bool {
        if self.s[self.i..].starts_with(lit.as_bytes()) {
            self.i += lit.len();
            true
        } else {
            false
        }
    }

    fn value(&mut self) -> Result<Json, String> {
        self.ws();
        self.depth += 1;
        if self.depth > 64 {
            return self.err("nested too deep");
        }
        let v = match self.s.get(self.i) {
            None => return self.err("unexpected end"),
            Some(b'{') => {
                self.i += 1;
                let mut m = Vec::new();
                self.ws();
                if !self.eat("}") {
                    loop {
                        self.ws();
                        let k = self.string()?;
                        self.ws();
                        if !self.eat(":") {
                            return self.err("expected ':'");
                        }
                        m.push((k, self.value()?));
                        self.ws();
                        if self.eat("}") {
                            break;
                        }
                        if !self.eat(",") {
                            return self.err("expected ',' or '}'");
                        }
                    }
                }
                Json::Obj(m)
            }
            Some(b'[') => {
                self.i += 1;
                let mut a = Vec::new();
                self.ws();
                if !self.eat("]") {
                    loop {
                        a.push(self.value()?);
                        self.ws();
                        if self.eat("]") {
                            break;
                        }
                        if !self.eat(",") {
                            return self.err("expected ',' or ']'");
                        }
                    }
                }
                Json::Arr(a)
            }
            Some(b'"') => Json::Str(self.string()?),
            Some(b't') if self.eat("true") => Json::Bool(true),
            Some(b'f') if self.eat("false") => Json::Bool(false),
            Some(b'n') if self.eat("null") => Json::Null,
            Some(c) if *c == b'-' || c.is_ascii_digit() => {
                let start = self.i;
                while self.i < self.s.len() && matches!(self.s[self.i], b'-' | b'+' | b'.' | b'e' | b'E' | b'0'..=b'9')
                {
                    self.i += 1;
                }
                let t = std::str::from_utf8(&self.s[start..self.i]).unwrap_or("");
                match t.parse::<f64>() {
                    Ok(n) => Json::Num(n),
                    Err(_) => return self.err("bad number"),
                }
            }
            Some(_) => return self.err("unexpected character"),
        };
        self.depth -= 1;
        Ok(v)
    }

    fn hex4(&mut self) -> Result<u32, String> {
        let h = self.s.get(self.i..self.i + 4).and_then(|b| std::str::from_utf8(b).ok());
        match h.and_then(|h| u32::from_str_radix(h, 16).ok()) {
            Some(n) => {
                self.i += 4;
                Ok(n)
            }
            None => self.err("bad \\u escape"),
        }
    }

    fn string(&mut self) -> Result<String, String> {
        if !self.eat("\"") {
            return self.err("expected a string");
        }
        let mut out: Vec<u8> = Vec::new();
        loop {
            let Some(&c) = self.s.get(self.i) else { return self.err("unterminated string") };
            self.i += 1;
            match c {
                b'"' => break,
                b'\\' => {
                    let Some(&e) = self.s.get(self.i) else { return self.err("unterminated escape") };
                    self.i += 1;
                    let ch = match e {
                        b'"' => '"',
                        b'\\' => '\\',
                        b'/' => '/',
                        b'b' => '\u{8}',
                        b'f' => '\u{c}',
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'u' => {
                            let hi = self.hex4()?;
                            let code = if (0xD800..0xDC00).contains(&hi) {
                                if !self.eat("\\u") {
                                    return self.err("lone surrogate");
                                }
                                let lo = self.hex4()?;
                                if !(0xDC00..0xE000).contains(&lo) {
                                    return self.err("bad surrogate pair");
                                }
                                0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
                            } else {
                                hi
                            };
                            match char::from_u32(code) {
                                Some(ch) => ch,
                                None => return self.err("bad \\u escape"),
                            }
                        }
                        _ => return self.err("bad escape"),
                    };
                    let mut buf = [0u8; 4];
                    out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                }
                c if c < 0x20 => return self.err("control character in a string"),
                c => out.push(c),
            }
        }
        String::from_utf8(out).map_err(|_| format!("JSON: a string is not UTF-8 before byte {}", self.i))
    }
}

// --- base64 ----------------------------------------------------------------

/// Standard or URL-safe base64, padded or not, no whitespace.
pub fn base64_decode(s: &str) -> Option<Vec<u8>> {
    let val = |c: u8| -> Option<u32> {
        Some(match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'+' | b'-' => 62,
            b'/' | b'_' => 63,
            _ => return None,
        } as u32)
    };
    let s = s.trim_end_matches('=').as_bytes();
    if s.len() % 4 == 1 {
        return None;
    }
    let mut out = Vec::with_capacity(s.len() * 3 / 4);
    for chunk in s.chunks(4) {
        let mut n = 0u32;
        for (i, &c) in chunk.iter().enumerate() {
            n |= val(c)? << (18 - 6 * i);
        }
        let bytes = [(n >> 16) as u8, (n >> 8) as u8, n as u8];
        out.extend_from_slice(&bytes[..chunk.len() - 1]);
    }
    Some(out)
}

/// Standard base64, padded (a kubeconfig's certificate-authority-data).
pub fn base64_encode(b: &[u8]) -> String {
    const T: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut s = String::with_capacity(b.len().div_ceil(3) * 4);
    for c in b.chunks(3) {
        let n =
            (u32::from(c[0]) << 16) | (u32::from(*c.get(1).unwrap_or(&0)) << 8) | u32::from(*c.get(2).unwrap_or(&0));
        for i in 0..4 {
            if i <= c.len() {
                s.push(T[(n >> (18 - 6 * i) & 63) as usize] as char);
            } else {
                s.push('=');
            }
        }
    }
    s
}

// --- SHA-256, for the CA's fingerprint (FIPS 180-4) ------------------------

/// SHA-256 of `data`: the CLI has no crate (ADR-0043), and a fingerprint
/// is all it needs a hash for.
pub fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98,
        0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
        0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8,
        0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
        0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819,
        0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
        0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] =
        [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    let mut msg = data.to_vec();
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&((data.len() as u64) * 8).to_be_bytes());
    for block in msg.chunks(64) {
        let mut w = [0u32; 64];
        for (i, word) in block.chunks(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (x, y) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *x = x.wrapping_add(y);
        }
    }
    let mut out = [0u8; 32];
    for (o, x) in out.chunks_mut(4).zip(h) {
        o.copy_from_slice(&x.to_be_bytes());
    }
    out
}

/// The cluster CA's one certificate, the SHA-256 of its DER as
/// `openssl x509 -noout -fingerprint -sha256` prints it (AB:CD:...).
///
/// The PEM is held to the one form in which what is shown is all kubectl
/// trusts. kubectl reads certificate-authority-data with Go's pem.Decode
/// and AppendCertsFromPEM: every CERTIFICATE block whose BEGIN and END are
/// whole lines and whose body is standard base64 is trusted, anything else
/// skipped. So: blank lines around it at most, a BEGIN line, lines of
/// standard padded base64, an END line, and nothing else. RKE2's server-ca
/// is one certificate; a second, which kubectl would trust as well and a
/// person could overlook below a first that matches the operator's, is
/// refused, as is a body kubectl would skip (URL-safe base64, a header, a
/// BEGIN in mid-line), whose fingerprint would be of nothing kubectl trusts.
pub fn ca_fingerprint(pem: &str) -> Result<String, String> {
    const BEGIN: &str = "-----BEGIN CERTIFICATE-----";
    const END: &str = "-----END CERTIFICATE-----";
    let lines: Vec<&str> = pem.split('\n').map(|l| l.trim_end_matches([' ', '\t', '\r'])).collect();
    let first = lines.iter().position(|l| !l.is_empty()).ok_or("the PEM holds no certificate")?;
    let last = lines.iter().rposition(|l| !l.is_empty()).unwrap_or(first);
    let lines = &lines[first..=last];
    if lines[0] != BEGIN {
        return Err(format!("its first line is not {BEGIN}"));
    }
    let end = lines.iter().position(|l| *l == END).ok_or("a certificate of the PEM has no end line")?;
    if end + 1 != lines.len() {
        return Err(if lines[end + 1..].iter().any(|l| l.contains("-----BEGIN")) {
            "the PEM holds more than one certificate; the cluster's CA is one, and mainbus kubeconfig --domain takes no other".into()
        } else {
            format!("there is more after its {END} line")
        });
    }
    let body: String = lines[1..end].concat();
    let pad = body.len() - body.trim_end_matches('=').len();
    let std64 = |c: char| c.is_ascii_alphanumeric() || c == '+' || c == '/';
    if body.is_empty() || !body.len().is_multiple_of(4) || pad > 2 || !body.trim_end_matches('=').chars().all(std64) {
        return Err("the certificate's body is not standard padded base64".into());
    }
    let der = base64_decode(&body).filter(|d| !d.is_empty()).ok_or("the certificate's body is not base64")?;
    let hex: Vec<String> = sha256(&der).iter().map(|b| format!("{b:02X}")).collect();
    Ok(hex.join(":"))
}

// --- the MainBus UI's document, for --domain -------------------------------

/// What /kubectl/cluster says, checked.
#[derive(Debug, Clone, PartialEq)]
pub struct Cluster {
    /// The installation's name, which names the kubeconfig's entries.
    pub installation: String,
    pub server: String,
    /// The cluster's CA, base64 of its PEM, as certificate-authority-data.
    pub ca_data: String,
    pub issuer: String,
    /// The CA's SHA-256 fingerprint, shown to the person.
    pub ca_sha256: String,
}

/// An installation's name as the UI's page takes it: letters, digits and
/// `-`, a letter or digit first; it names kubeconfig entries and a file.
fn installation_ok(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 63
        && s.starts_with(|c: char| c.is_ascii_alphanumeric())
        && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '-')
}

/// The document, held to what the CLI will do with it: the API server as
/// `https://<host>:<port>`, a PEM CA (its fingerprints taken), the client
/// ID `kubernetes-device`, and the issuer of that application at
/// `authentik` (https://auth.<domain>, or the tests' loopback), exactly
/// `{authentik}/application/o/kubernetes-device/`, nothing else: a document
/// that names another issuer is refused, so it can never send the sign-in
/// elsewhere.
pub fn cluster_doc(body: &str, authentik: &str) -> Result<Cluster, String> {
    let j = parse_json(body).map_err(|e| format!("its answer: {e}"))?;
    let field = |k: &str| j.str(k).map(String::from).ok_or_else(|| format!("its answer has no {k}"));
    let installation = field("installation")?;
    if !installation_ok(&installation) {
        return Err(format!("its installation {installation:?} cannot name a kubeconfig entry"));
    }
    let server = field("server")?;
    check_server(&server)?;
    let pem = field("certificate_authority")?;
    if !pem.contains("-----BEGIN CERTIFICATE-----") || pem.len() > 64 * 1024 {
        return Err("its certificate_authority is not a PEM certificate".into());
    }
    let ca_sha256 =
        ca_fingerprint(&pem).map_err(|e| format!("its certificate_authority is not a PEM certificate: {e}"))?;
    let client = field("client_id")?;
    if client != CLIENT_ID {
        return Err(format!("its client_id is {client:?}, not {CLIENT_ID}, the client this CLI signs in with"));
    }
    let issuer = field("issuer")?;
    let want = format!("{authentik}/application/o/{CLIENT_ID}/");
    if issuer != want {
        return Err(format!(
            "its issuer {issuer:?} is not authentik's at {want}: refused, only the authentik of the domain you named signs you in"
        ));
    }
    Ok(Cluster { installation, server, ca_data: base64_encode(pem.as_bytes()), issuer, ca_sha256 })
}

// --- authentik's answers ---------------------------------------------------

/// One HTTPS POST of a form: the status and the body.
pub trait Http {
    fn post_form(&mut self, url: &str, form: &[(&str, &str)]) -> Result<(u16, String), String>;
}

/// application/x-www-form-urlencoded.
pub fn form_encode(form: &[(&str, &str)]) -> String {
    let enc = |s: &str| {
        let mut o = String::new();
        for b in s.bytes() {
            if b.is_ascii_alphanumeric() || b"-._~".contains(&b) {
                o.push(b as char);
            } else if b == b' ' {
                o.push('+');
            } else {
                o.push_str(&format!("%{b:02X}"));
            }
        }
        o
    };
    form.iter().map(|(k, v)| format!("{}={}", enc(k), enc(v))).collect::<Vec<_>>().join("&")
}

/// The device authorization response (RFC 8628, 3.2).
#[derive(Debug, Clone, PartialEq)]
pub struct Grant {
    pub device_code: String,
    pub user_code: String,
    pub verification_uri: String,
    pub verification_uri_complete: Option<String>,
    pub expires_in: i64,
    pub interval: i64,
}

/// authentik's error answer, said in a line.
fn oauth_error(status: u16, body: &str) -> String {
    match parse_json(body) {
        Ok(j) => {
            let e = j.str("error").unwrap_or("no error code");
            match j.str("error_description") {
                Some(d) if !d.is_empty() => format!("{e} ({d})"),
                _ => e.to_string(),
            }
        }
        Err(_) => format!("HTTP {status}, not an OAuth answer"),
    }
}

/// A value shown to the person or put in a URL: printable, no space.
fn plain(s: &str) -> bool {
    !s.is_empty() && s.len() <= 2048 && s.chars().all(|c| c.is_ascii_graphic())
}

/// Step 1: a device code (RFC 8628, 3.1).
pub fn authorize(http: &mut dyn Http, base: &str) -> Result<Grant, String> {
    let url = format!("{base}/application/o/device/");
    let (status, body) = http.post_form(&url, &[("client_id", CLIENT_ID), ("scope", SCOPE)])?;
    if status == 429 {
        return Err("authentik gives this address no more device codes for now (its limit is 20 an hour): wait and run it again".into());
    }
    if status != 200 {
        return Err(format!(
            "authentik refused a device code: {} (is the client {CLIENT_ID} of its blueprint kubernetes.yaml applied?)",
            oauth_error(status, &body)
        ));
    }
    let j = parse_json(&body).map_err(|e| format!("authentik's device code answer: {e}"))?;
    let field = |k: &str| j.str(k).filter(|v| plain(v)).map(String::from);
    let g = Grant {
        device_code: field("device_code").ok_or("authentik's answer has no device_code")?,
        user_code: field("user_code").ok_or("authentik's answer has no user_code")?,
        verification_uri: field("verification_uri").ok_or("authentik's answer has no verification_uri")?,
        verification_uri_complete: field("verification_uri_complete"),
        expires_in: j.int("expires_in").filter(|n| *n > 0).ok_or("authentik's answer has no expires_in")?,
        // RFC 8628, 3.2: 5 seconds when the server names none.
        interval: j.int("interval").filter(|n| *n > 0).unwrap_or(5),
    };
    // The person is told to open these: only authentik's own pages, on the
    // origin the CLI asked (https://auth.<domain>, the tests' loopback).
    let ours = |u: &str| u.starts_with(&format!("{base}/"));
    if !ours(&g.verification_uri) || !g.verification_uri_complete.as_deref().is_none_or(ours) {
        return Err(format!("authentik's answer names a verification page outside {base}/: refused"));
    }
    Ok(g)
}

/// How the polling ended without a token.
#[derive(Debug, PartialEq, Eq)]
pub enum Refused {
    Expired,
    Denied,
    Other(String),
}

impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        match self {
            Refused::Expired => write!(f, "the code expired before the sign-in was completed: run it again"),
            Refused::Denied => write!(f, "the sign-in was refused (access_denied): nothing was written"),
            Refused::Other(m) => write!(f, "{m}"),
        }
    }
}

/// Step 2: polls the token endpoint every interval (RFC 8628, 3.4 and 3.5)
/// until the person has signed in; slow_down adds 5 seconds to the
/// interval for good. `now` is seconds on any monotonic count, `sleep`
/// waits. The token answer's body is returned.
pub fn poll(
    http: &mut dyn Http,
    base: &str,
    g: &Grant,
    now: &mut dyn FnMut() -> i64,
    sleep: &mut dyn FnMut(i64),
) -> Result<String, Refused> {
    let url = format!("{base}/application/o/token/");
    let deadline = now() + g.expires_in;
    let mut interval = g.interval;
    let mut failures = 0;
    loop {
        if now() + interval > deadline {
            return Err(Refused::Expired);
        }
        sleep(interval);
        let answer =
            http.post_form(&url, &[("grant_type", GRANT), ("device_code", &g.device_code), ("client_id", CLIENT_ID)]);
        let (status, body) = match answer {
            Ok(a) => {
                failures = 0;
                a
            }
            // A network that drops a request now and then: three in a row end it.
            Err(e) => {
                failures += 1;
                if failures >= 3 {
                    return Err(Refused::Other(format!("authentik's token endpoint did not answer: {e}")));
                }
                continue;
            }
        };
        if status == 200 {
            return Ok(body);
        }
        let code = parse_json(&body).ok().and_then(|j| j.str("error").map(String::from)).unwrap_or_default();
        match code.as_str() {
            "authorization_pending" => {}
            "slow_down" => interval += 5,
            "expired_token" => return Err(Refused::Expired),
            "access_denied" => return Err(Refused::Denied),
            _ => return Err(Refused::Other(format!("authentik refused the token: {}", oauth_error(status, &body)))),
        }
    }
}

/// What the ID token says, as the API server maps it.
#[derive(Debug, Clone, PartialEq)]
pub struct Identity {
    pub sub: String,
    pub username: Option<String>,
    pub groups: Vec<String>,
    pub exp: i64,
    pub iat: Option<i64>,
}

/// The claims of a JWT, not verified (see the module's comment).
pub fn jwt_claims(token: &str) -> Result<Json, String> {
    let parts: Vec<&str> = token.split('.').collect();
    if parts.len() != 3 || !token.chars().all(|c| c.is_ascii_alphanumeric() || "-_.".contains(c)) {
        return Err("the ID token is not a JWT".into());
    }
    let payload = base64_decode(parts[1]).ok_or("the ID token's payload is not base64url")?;
    let text = String::from_utf8(payload).map_err(|_| "the ID token's payload is not UTF-8")?;
    parse_json(&text).map_err(|e| format!("the ID token's claims: {e}"))
}

/// The ID token of the token answer, held to what the API server checks:
/// this application's issuer, the audience `kubernetes`, a subject, an
/// expiry still ahead.
pub fn identity(token_answer: &str, issuer: &str, now: i64) -> Result<(String, Identity), String> {
    let j = parse_json(token_answer).map_err(|e| format!("authentik's token answer: {e}"))?;
    let token = j.str("id_token").ok_or("authentik's token answer has no id_token")?.to_string();
    let c = jwt_claims(&token)?;
    let iss = c.str("iss").unwrap_or("");
    if iss != issuer {
        return Err(format!("the ID token's issuer is {iss}, not {issuer}"));
    }
    let aud_ok = match c.get("aud") {
        Some(Json::Str(a)) => a == CLIENT_ID,
        Some(Json::Arr(a)) => a.iter().any(|x| *x == Json::Str(CLIENT_ID.into())),
        _ => false,
    };
    if !aud_ok {
        return Err(format!("the ID token is not for the audience {CLIENT_ID}"));
    }
    let sub = c.str("sub").filter(|s| !s.is_empty()).ok_or("the ID token has no sub")?.to_string();
    let exp = c.int("exp").ok_or("the ID token has no exp")?;
    if exp <= now {
        return Err(format!("the ID token expired already ({})", clock::seconds(exp)));
    }
    let groups = match c.get("groups") {
        Some(Json::Arr(a)) => {
            a.iter().filter_map(|g| if let Json::Str(s) = g { Some(s.clone()) } else { None }).collect()
        }
        _ => Vec::new(),
    };
    let username = c.str("preferred_username").map(String::from);
    Ok((token, Identity { sub, username, groups, exp, iat: c.int("iat") }))
}

// --- the environment's API server, from the administrator's kubeconfig ----

/// `server` and `certificate-authority-data` of the one cluster entry of
/// the kubeconfig role's file (to_nice_yaml, one cluster, one user, one
/// context). Nothing else of the file is kept.
pub fn admin_cluster(text: &str) -> Result<(String, String), String> {
    let mut server = Vec::new();
    let mut ca = Vec::new();
    for line in text.lines() {
        let t = line.trim_start().trim_start_matches("- ").trim_start();
        if let Some(v) = t.strip_prefix("server:") {
            server.push(v.trim().trim_matches(|c| c == '"' || c == '\'').to_string());
        } else if let Some(v) = t.strip_prefix("certificate-authority-data:") {
            ca.push(v.trim().trim_matches(|c| c == '"' || c == '\'').to_string());
        }
    }
    if server.len() != 1 || ca.len() != 1 {
        return Err(format!(
            "it has {} server and {} certificate-authority-data lines, not one cluster as mainbus up writes it",
            server.len(),
            ca.len()
        ));
    }
    let (server, ca) = (server.remove(0), ca.remove(0));
    check_server(&server)?;
    let pem = base64_decode(&ca).ok_or("its certificate-authority-data is not base64")?;
    let pem = String::from_utf8(pem).map_err(|_| "its certificate-authority-data is not a PEM certificate")?;
    if !pem.contains("-----BEGIN CERTIFICATE-----") {
        return Err("its certificate-authority-data is not a PEM certificate".into());
    }
    Ok((server, ca))
}

/// `https://<host>:<port>`, the host a DNS name or an IPv4 address, as the
/// MainBus UI's page takes api_server_url; the port 1 to 65535.
pub fn check_server(s: &str) -> Result<(), String> {
    let ok = s.strip_prefix("https://").and_then(|r| r.rsplit_once(':')).is_some_and(|(host, port)| {
        !host.is_empty()
            && host.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-')
            && !port.is_empty()
            && port.chars().all(|c| c.is_ascii_digit())
            && port.parse::<u16>().is_ok_and(|p| p > 0)
    });
    if ok { Ok(()) } else { Err(format!("its server '{s}' is not https://<host>:<port>")) }
}

/// The kubeconfig: the cluster, the person's token, one context, the
/// entries named after `env` (the environment or the installation); `how`
/// is the command line that wrote it, -e <env> or --domain <domain>.
pub fn render(env: &str, how: &str, server: &str, ca_data: &str, token: &str) -> String {
    format!(
        "# mainbus kubeconfig {how}: a personal token from authentik, valid 24 hours, not refreshed.\n\
         # Keep it private; run mainbus kubeconfig again when it expires ({docs}/cluster-access.html).\n\
         apiVersion: v1\n\
         kind: Config\n\
         clusters:\n\
         - name: mainbus-{env}\n\
         \x20 cluster:\n\
         \x20   server: \"{server}\"\n\
         \x20   certificate-authority-data: \"{ca_data}\"\n\
         users:\n\
         - name: authentik-{env}-token\n\
         \x20 user:\n\
         \x20   token: \"{token}\"\n\
         contexts:\n\
         - name: mainbus-{env}-token\n\
         \x20 context:\n\
         \x20   cluster: mainbus-{env}\n\
         \x20   user: authentik-{env}-token\n\
         current-context: mainbus-{env}-token\n",
        docs = crate::DOCS_URL
    )
}

/// A path as it is on disk: its directory resolved (symlinks too), the name
/// kept; the file itself resolved when it is a symlink.
fn real(p: &Path) -> PathBuf {
    if let Ok(r) = fs::canonicalize(p) {
        return r;
    }
    match (p.parent(), p.file_name()) {
        (Some(d), Some(n)) => {
            let d = if d.as_os_str().is_empty() { Path::new(".") } else { d };
            fs::canonicalize(d).map(|d| d.join(n)).unwrap_or_else(|_| p.to_path_buf())
        }
        _ => p.to_path_buf(),
    }
}

/// Why the output may not be this path: the operator's default kubeconfig
/// (each file of $KUBECONFIG, else ~/.kube/config) or the environment's
/// administrator kubeconfig (with -e).
pub fn forbidden_output(
    out: &Path,
    admin: Option<&Path>,
    kubeconfig_var: Option<&str>,
    home: Option<&Path>,
) -> Option<String> {
    let out = real(out);
    if let Some(admin) = admin
        && out == real(admin)
    {
        return Some(format!("{} is the environment's administrator kubeconfig", admin.display()));
    }
    let defaults: Vec<PathBuf> = match kubeconfig_var.filter(|v| !v.is_empty()) {
        Some(v) => std::env::split_paths(v).filter(|p| !p.as_os_str().is_empty()).collect(),
        None => home.map(|h| h.join(".kube/config")).into_iter().collect(),
    };
    for d in defaults {
        if out == real(&d) {
            return Some(format!("{} is your default kubeconfig (KUBECONFIG, ~/.kube/config)", d.display()));
        }
    }
    None
}

/// Writes the file with mode 0600: a new file only, unless force, which
/// replaces it whole (a new file renamed over it, so a link is replaced,
/// never followed).
pub fn write_private(path: &Path, text: &str, force: bool) -> Result<(), String> {
    let open = |p: &Path| OpenOptions::new().write(true).create_new(true).mode(0o600).open(p);
    let finish = |f: &mut fs::File| -> std::io::Result<()> {
        f.set_permissions(fs::Permissions::from_mode(0o600))?;
        f.write_all(text.as_bytes())?;
        f.sync_all()
    };
    if !force {
        let mut f = open(path).map_err(|e| match e.kind() {
            std::io::ErrorKind::AlreadyExists => {
                format!("{} exists: --force replaces it, or --output names another file", path.display())
            }
            _ => format!("cannot create {}: {e}", path.display()),
        })?;
        return finish(&mut f).map_err(|e| format!("cannot write {}: {e}", path.display()));
    }
    if path.is_dir() {
        return Err(format!("{} is a directory", path.display()));
    }
    let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let tmp = path.with_file_name(format!(".{name}.{}.tmp", std::process::id()));
    let mut f = open(&tmp).map_err(|e| format!("cannot create {}: {e}", tmp.display()))?;
    let done = finish(&mut f).and_then(|()| fs::rename(&tmp, path));
    if let Err(e) = done {
        let _ = fs::remove_file(&tmp);
        return Err(format!("cannot write {}: {e}", path.display()));
    }
    Ok(())
}

// --- curl ------------------------------------------------------------------

/// The most of curl's output read: the 1 MiB of --max-filesize, and the
/// status line --write-out adds.
const CURL_CAP: u64 = 1024 * 1024 + 64;

/// curl, held to https (or the tests' loopback http) and one CA.
pub struct Curl {
    pub program: PathBuf,
    pub cacert: Option<PathBuf>,
    pub https_only: bool,
}

impl Http for Curl {
    fn post_form(&mut self, url: &str, form: &[(&str, &str)]) -> Result<(u16, String), String> {
        self.send(url, Some(form))
    }
}

impl Curl {
    /// A GET: the status and the body.
    pub fn get(&mut self, url: &str) -> Result<(u16, String), String> {
        self.send(url, None)
    }

    /// curl's arguments for one request to `url`, a POST of stdin when
    /// `post`. `-q` first, as curl wants it (it is read only as the first
    /// argument): no ~/.curlrc, which could set insecure, location or trace
    /// and so undo what follows or write the device code and the token to a
    /// file. No redirect is followed, whatever any configuration says
    /// (--max-redirs 0).
    pub fn args(&self, url: &str, post: bool) -> Vec<OsString> {
        let mut a: Vec<OsString> = ["-q", "--max-redirs", "0"].iter().map(OsString::from).collect();
        let more = |a: &mut Vec<OsString>, xs: &[&str]| a.extend(xs.iter().map(OsString::from));
        more(&mut a, &["--silent", "--show-error", "--max-time", "30", "--connect-timeout", "10"]);
        more(&mut a, &["--max-filesize", "1048576"]);
        if self.https_only {
            more(&mut a, &["--proto", "=https", "--proto-redir", "=https"]);
        }
        if let Some(ca) = &self.cacert {
            a.push("--cacert".into());
            a.push(ca.into());
        }
        more(&mut a, &["--header", "Accept: application/json", "--write-out", "\n%{http_code}"]);
        if post {
            more(&mut a, &["--data-binary", "@-"]);
        }
        more(&mut a, &["--", url]);
        a
    }

    /// One request: a POST of the form on stdin when there is one, else a
    /// GET; the status and the body, at most 1 MiB (more is an error, the
    /// rest unread and curl killed). No redirect is followed.
    fn send(&mut self, url: &str, form: Option<&[(&str, &str)]>) -> Result<(u16, String), String> {
        let mut c = Command::new(&self.program);
        c.args(self.args(url, form.is_some()));
        c.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = c.spawn().map_err(|e| format!("cannot run {}: {e}", self.program.display()))?;
        // A GET's stdin is closed at once.
        if let Some(mut stdin) = child.stdin.take()
            && let Some(form) = form
        {
            stdin.write_all(form_encode(form).as_bytes()).map_err(|e| format!("curl's input: {e}"))?;
        }
        // At most CAP bytes: --max-filesize stops only an answer that says
        // its length, so a chunked one is cut here, not held in memory.
        let mut out = Vec::new();
        if let Some(so) = child.stdout.take() {
            so.take(CURL_CAP + 1).read_to_end(&mut out).map_err(|e| format!("curl's output: {e}"))?;
        }
        if out.len() as u64 > CURL_CAP {
            let _ = child.kill();
            let _ = child.wait();
            return Err(format!("{url}: the answer is more than 1 MiB: refused"));
        }
        let out = String::from_utf8(out).map_err(|_| format!("{url}: the answer is not UTF-8"))?;
        let mut err = String::new();
        if let Some(mut se) = child.stderr.take() {
            let _ = se.read_to_string(&mut err);
        }
        let st = child.wait().map_err(|e| format!("curl: {e}"))?;
        if !st.success() {
            return Err(format!("{url}: {}", err.trim()));
        }
        let (body, code) = out.rsplit_once('\n').ok_or("curl gave no HTTP status")?;
        let code: u16 = code.trim().parse().map_err(|_| "curl gave no HTTP status")?;
        Ok((code, body.to_string()))
    }
}

/// A test variable's value, if set and not empty, when `enabled`.
fn test_hook(enabled: bool, var: &str, get: impl Fn(&str) -> Option<String>) -> Option<String> {
    if enabled { get(var).filter(|v| !v.is_empty()) } else { None }
}

/// A test variable of this process, in a test build only (TEST_HOOKS).
fn hook(var: &str) -> Option<String> {
    test_hook(TEST_HOOKS, var, |v| std::env::var(v).ok())
}

/// A test's loopback URL, `http://127.0.0.1:<port>` or
/// `http://localhost:<port>` (https too when `https` allows it), as (the
/// URL, whether it is https); anything else is refused.
fn loopback(var: &str, u: &str, https: bool) -> Result<(String, bool), String> {
    let (rest, tls) = match (u.strip_prefix("http://"), u.strip_prefix("https://")) {
        (Some(r), _) => (r, false),
        (_, Some(r)) if https => (r, true),
        _ => ("", false),
    };
    let (host, port) = rest.split_once(':').unwrap_or(("", ""));
    if !matches!(host, "127.0.0.1" | "localhost") || port.is_empty() || !port.chars().all(|c| c.is_ascii_digit()) {
        let scheme = if https { "http(s)" } else { "http" };
        return Err(format!("{var}={u}: only {scheme}://127.0.0.1:<port> or {scheme}://localhost:<port> (tests)"));
    }
    Ok((u.to_string(), tls))
}

/// A domain as typed, lower case, if it is a DNS name.
fn domain_name(domain: &str) -> Option<String> {
    let d = domain.to_ascii_lowercase();
    let label = |l: &str| {
        !l.is_empty()
            && l.len() <= 63
            && !l.starts_with('-')
            && !l.ends_with('-')
            && l.chars().all(|c| c.is_ascii_alphanumeric() || c == '-')
    };
    (d.len() <= 253 && d.split('.').all(label)).then_some(d)
}

/// authentik's base URL: https://auth.<domain>, or the tests' loopback URL;
/// and whether it is https.
pub fn base_url(domain: &str, test_url: Option<&str>) -> Result<(String, bool), String> {
    if let Some(u) = test_url.filter(|u| !u.is_empty()) {
        return loopback(TEST_URL_VAR, u, false);
    }
    let d = domain_name(domain).ok_or_else(|| format!("the domain '{domain}' is not a DNS name"))?;
    Ok((format!("https://auth.{d}"), true))
}

/// The MainBus UI's base URL: https://ui.<domain>, or the tests' loopback
/// URL, http or https; and whether it is https.
pub fn ui_url(domain: &str, test_url: Option<&str>) -> Result<(String, bool), String> {
    if let Some(u) = test_url.filter(|u| !u.is_empty()) {
        return loopback(TEST_UI_VAR, u, true);
    }
    let d = domain_name(domain).ok_or_else(|| format!("the domain '{domain}' is not a DNS name"))?;
    Ok((format!("https://ui.{d}"), true))
}

fn hours(secs: i64) -> String {
    let h = (secs as f64 / 3600.0 * 10.0).round() / 10.0;
    if h.fract() == 0.0 { format!("{h:.0} hours") } else { format!("{h:.1} hours") }
}

/// Where the sign-in goes and what the file gets, from either way of
/// finding the installation.
struct Plan {
    /// The kubeconfig's entries are named after it: the environment, or
    /// the installation the UI names.
    name: String,
    /// The command line, for the file's comment and "run it again".
    how: String,
    server: String,
    ca_data: String,
    /// authentik: https://auth.<domain>, or the tests' loopback.
    base: String,
    issuer: String,
    http: Curl,
    out: PathBuf,
    force: bool,
    /// --domain: the cluster comes from the MainBus UI's document, so a
    /// token of the operator's groups is not written (operator_token), and
    /// the API server and its CA's fingerprint are shown: the UI's URL and
    /// the fingerprint.
    by_document: Option<(String, String)>,
}

/// With --domain, the API server and its CA as the UI gave them, so a
/// person sees where the token will go before the sign-in and with the file.
fn show_cluster(server: &str, ca_sha256: &str) {
    println!("  API server  {server}");
    println!("  its CA      SHA256 {ca_sha256}");
}

/// With --domain, why a token is not written: one of the operator's groups
/// (OPERATOR_GROUPS) in its groups claim. The API server and its CA there
/// come from a web page, and an operator's token (cluster-admin, or view of
/// everything) goes only to the API server of the operator's own
/// environment repository, never to one a page names (ADR-0017).
pub fn operator_token(groups: &[String]) -> Option<String> {
    let held: Vec<&str> = OPERATOR_GROUPS.iter().copied().filter(|g| groups.iter().any(|x| x == g)).collect();
    (!held.is_empty()).then(|| {
        format!(
            "error: your account is in {}, so it is a MainBus operator account.\n  \
             Operator accounts cannot use --domain due to security risks; nothing was written.\n  \
             Run mainbus kubeconfig -e <env> instead (requires your own environment repository).",
            held.join(" and ")
        )
    })
}

fn fail(m: String) -> Exit {
    eprintln!("mainbus kubeconfig: {m}");
    Exit(1)
}

/// The file the person names, or the default in the current directory.
fn output(ctx: &Ctx, name: &str) -> PathBuf {
    PathBuf::from(match ctx.val("OUTPUT") {
        Some(o) => ctx.typed_path(o),
        None => ctx.cwd.join(format!("mainbus-{name}.kubeconfig")).to_string_lossy().into_owned(),
    })
}

/// Never the default kubeconfig nor the administrator's, and an existing
/// file only with --force: refused before any sign-in.
fn check_output(out: &Path, admin: Option<&Path>, force: bool) -> Step {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    if let Some(why) = forbidden_output(out, admin, std::env::var("KUBECONFIG").ok().as_deref(), home.as_deref()) {
        return refuse(format!("mainbus kubeconfig: not into {}: {why}; --output names another file", out.display()));
    }
    if !force && fs::symlink_metadata(out).is_ok() {
        return refuse(format!(
            "mainbus kubeconfig: {} exists: --force replaces it, or --output names another file",
            out.display()
        ));
    }
    Ok(())
}

/// The verb.
pub fn run(ctx: &mut Ctx) -> Step {
    let plan = match ctx.val(DOMAIN_VAR).map(String::from) {
        Some(domain) => by_domain(ctx, &domain)?,
        None => by_env(ctx)?,
    };
    let Some(mut plan) = plan else { return Ok(()) };
    sign_in(&mut plan)
}

/// -e <env>: the environment's repository (the module's comment). None on
/// a dry run, once it has said what it would do.
fn by_env(ctx: &mut Ctx) -> Step<Option<Plan>> {
    let env = ctx.env.clone().unwrap_or_default();
    let fields = ctx.locate_fields(&["domain", "kubeconfig", "ca"])?;
    let (domain, admin, ca) = (fields[0].clone(), PathBuf::from(&fields[1]), PathBuf::from(&fields[2]));
    let out = output(ctx, &env);
    let force = ctx.yes("FORCE");
    check_output(&out, Some(&admin), force)?;
    let admin_text = match fs::read_to_string(&admin) {
        Ok(t) => t,
        Err(e) => {
            return refuse(format!(
                "mainbus kubeconfig: the API server's address and CA come from {} ({e}); mainbus up -e {env} writes it",
                admin.display()
            ));
        }
    };
    let (server, ca_data) =
        admin_cluster(&admin_text).or_else(|e| refuse(format!("mainbus kubeconfig: {}: {e}", admin.display())))?;
    let test_url = hook(TEST_URL_VAR);
    let (base, https) =
        base_url(&domain, test_url.as_deref()).or_else(|e| refuse(format!("mainbus kubeconfig: {e}")))?;
    if https && !ca.is_file() {
        return refuse(format!(
            "mainbus kubeconfig: no mainbus-ca root at {} (authentik's CA); mainbus up -e {env} writes it",
            ca.display()
        ));
    }
    let Some(curl) = ctx.which("curl") else {
        return refuse("mainbus kubeconfig needs curl on PATH, and there is none.");
    };
    if ctx.dry_run {
        println!("# sign in at {base}/device (client {CLIENT_ID}, device code grant), then write {}", out.display());
        return Ok(None);
    }
    if !https {
        eprintln!("mainbus kubeconfig: authentik at {base} ({TEST_URL_VAR}, for the tests)");
    }
    let issuer = format!("{base}/application/o/{CLIENT_ID}/");
    Ok(Some(Plan {
        name: env.clone(),
        how: format!("-e {env}"),
        server,
        ca_data,
        base,
        issuer,
        http: Curl { program: curl, cacert: https.then_some(ca), https_only: https },
        out,
        force,
        by_document: None,
    }))
}

/// --domain <domain>: the MainBus UI's document, nothing of this machine
/// but curl and the CAs (the module's comment). None on a dry run.
fn by_domain(ctx: &mut Ctx, domain: &str) -> Step<Option<Plan>> {
    let force = ctx.yes("FORCE");
    let ui_test = hook(TEST_UI_VAR);
    let (ui, ui_https) = ui_url(domain, ui_test.as_deref()).or_else(|e| refuse(format!("mainbus kubeconfig: {e}")))?;
    let ak_test = hook(TEST_URL_VAR);
    let (base, https) = base_url(domain, ak_test.as_deref()).or_else(|e| refuse(format!("mainbus kubeconfig: {e}")))?;
    let ca = ctx.val("CA").map(|c| PathBuf::from(ctx.typed_path(c)));
    if let Some(ca) = &ca {
        let pem = fs::read(ca).or_else(|e| refuse(format!("mainbus kubeconfig: --ca {}: {e}", ca.display())))?;
        if !String::from_utf8_lossy(&pem).contains("-----BEGIN CERTIFICATE-----") {
            return refuse(format!("mainbus kubeconfig: --ca {}: no PEM certificate in it", ca.display()));
        }
    }
    // A file named on the command line is checked before anything is asked.
    if ctx.val("OUTPUT").is_some() {
        check_output(&output(ctx, ""), None, force)?;
    }
    let Some(curl) = ctx.which("curl") else {
        return refuse("mainbus kubeconfig needs curl on PATH, and there is none.");
    };
    let url = format!("{ui}{CLUSTER_PATH}");
    if ctx.dry_run {
        println!(
            "# read {url}, then sign in at {base}/device (client {CLIENT_ID}, device code grant) and write the kubeconfig"
        );
        return Ok(None);
    }
    for (what, var, tls) in [("the MainBus UI", TEST_UI_VAR, ui_https), ("authentik", TEST_URL_VAR, https)] {
        if hook(var).is_some() {
            let at = if what == "authentik" { &base } else { &ui };
            let scheme = if tls { "https" } else { "http" };
            eprintln!("mainbus kubeconfig: {what} at {at} ({var}, {scheme}, for the tests)");
        }
    }
    let trust = match &ca {
        Some(c) => format!("trusting only {}", c.display()),
        None => "trusting the system's CAs".to_string(),
    };
    let mut ui_http = Curl { program: curl.clone(), cacert: ca.clone(), https_only: ui_https };
    let (status, body) = ui_http.get(&url).map_err(|e| {
        fail(format!(
            "cannot read the installation from {url} ({trust}): {e}\n\
             Is the MainBus UI reachable from here (through the VPN, unless the installation made it public)? \
             If the certificate is not trusted, install mainbus-ca ({}/customer-manual.html#kubectl-get-a-kubeconfig-with-mainbus-kubeconfig) or name it with --ca <file>.",
            crate::DOCS_URL
        ))
    })?;
    match status {
        200 => {}
        404 => {
            return Err(fail(format!(
                "{url} answered 404: this installation's MainBus UI has no command line page, or is older than this CLI; ask its operator"
            )));
        }
        s => return Err(fail(format!("{url} answered HTTP {s}, not the installation's document"))),
    }
    let c = cluster_doc(&body, &base).map_err(|e| fail(format!("{url}: {e}")))?;
    let out = output(ctx, &c.installation);
    check_output(&out, None, force)?;
    Ok(Some(Plan {
        name: c.installation,
        how: format!("--domain {}", domain.to_ascii_lowercase()),
        server: c.server,
        ca_data: c.ca_data,
        base,
        issuer: c.issuer,
        http: Curl { program: curl, cacert: ca, https_only: https },
        out,
        force,
        by_document: Some((ui, c.ca_sha256)),
    }))
}

/// The device code grant, the file, and who Kubernetes takes the person for.
fn sign_in(p: &mut Plan) -> Step {
    let grant = authorize(&mut p.http, &p.base).map_err(fail)?;
    if let Some((ui, ca_sha256)) = &p.by_document {
        println!("The cluster, from the MainBus UI at {ui}; your token will be sent to this API server:");
        show_cluster(&p.server, ca_sha256);
        println!("If your operator gave you other values, do not sign in: stop here (Ctrl-C).\n");
    }
    println!("Sign in to MainBus ({}) from any browser, on any device:\n", p.name);
    println!("  open      {}", grant.verification_uri);
    println!("  and type  {}\n", grant.user_code);
    if let Some(c) = &grant.verification_uri_complete {
        println!("or open this, which has the code in it:\n\n  {c}\n");
    }
    println!("Waiting for the sign-in (the code is good for {} minutes)...", (grant.expires_in + 59) / 60);
    let _ = std::io::stdout().flush();
    let start = std::time::Instant::now();
    let mut now = || start.elapsed().as_secs() as i64;
    let mut sleep = |s: i64| std::thread::sleep(Duration::from_secs(s.max(0) as u64));
    let answer = poll(&mut p.http, &p.base, &grant, &mut now, &mut sleep).map_err(|r| fail(r.to_string()))?;
    let (token, id) = identity(&answer, &p.issuer, clock::now().0).map_err(fail)?;
    if p.by_document.is_some()
        && let Some(why) = operator_token(&id.groups)
    {
        return Err(fail(why));
    }
    write_private(&p.out, &render(&p.name, &p.how, &p.server, &p.ca_data, &token), p.force).map_err(fail)?;
    let user = format!("{PREFIX}{}", id.sub);
    println!("\nKubernetes will know you as:");
    match &id.username {
        Some(u) => println!("  user    {user} ({u})"),
        None => println!("  user    {user}"),
    }
    if id.groups.is_empty() {
        println!("  groups  none: you may sign in and nothing else");
    } else {
        let g: Vec<String> = id.groups.iter().map(|g| format!("{PREFIX}{g}")).collect();
        println!("  groups  {}", g.join(", "));
    }
    let left = id.exp - id.iat.unwrap_or_else(|| clock::now().0);
    println!(
        "Valid until {} ({}); not refreshed: run mainbus kubeconfig {} again then.",
        clock::seconds(id.exp),
        hours(left),
        p.how
    );
    if let Some((ui, ca_sha256)) = &p.by_document {
        println!("\nThe cluster in the file, from the MainBus UI at {ui}:");
        show_cluster(&p.server, ca_sha256);
    }
    println!("\nWrote {} (mode 0600, the token is yours: keep it private).", p.out.display());
    println!("  KUBECONFIG={} kubectl auth whoami", crate::shell_quote(&p.out.to_string_lossy()));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::VecDeque;

    struct Fake {
        answers: VecDeque<Result<(u16, String), String>>,
        seen: Vec<(String, String)>,
    }

    impl Http for Fake {
        fn post_form(&mut self, url: &str, form: &[(&str, &str)]) -> Result<(u16, String), String> {
            self.seen.push((url.to_string(), form_encode(form)));
            self.answers.pop_front().expect("an answer for every request")
        }
    }

    fn fake(answers: &[(u16, &str)]) -> Fake {
        Fake { answers: answers.iter().map(|(s, b)| Ok((*s, b.to_string()))).collect(), seen: Vec::new() }
    }

    fn err(code: &str) -> (u16, String) {
        (400, format!("{{\"error\": \"{code}\", \"error_description\": \"x\"}}"))
    }

    const DEVICE: &str = r#"{"device_code": "dc-secret", "verification_uri": "https://auth.example.test/device",
        "verification_uri_complete": "https://auth.example.test/device?code=123456789", "user_code": "123456789",
        "expires_in": 600, "interval": 5}"#;

    fn grant(expires_in: i64, interval: i64) -> Grant {
        Grant {
            device_code: "dc".into(),
            user_code: "1".into(),
            verification_uri: "u".into(),
            verification_uri_complete: None,
            expires_in,
            interval,
        }
    }

    /// The sleeps made, how polling ended, the requests sent.
    type Polled = (Vec<i64>, Result<String, Refused>, Vec<(String, String)>);

    /// Polls with a clock that the sleeps move.
    fn run_poll(answers: Vec<(u16, String)>, g: &Grant) -> Polled {
        let mut f = Fake { answers: answers.into_iter().map(Ok).collect(), seen: Vec::new() };
        let t = std::cell::Cell::new(0i64);
        let mut slept = Vec::new();
        let r = poll(&mut f, "https://a", g, &mut || t.get(), &mut |s| {
            slept.push(s);
            t.set(t.get() + s);
        });
        (slept, r, f.seen)
    }

    fn jwt(claims: &str) -> String {
        const T: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
        let b = claims.as_bytes();
        let mut s = String::new();
        for c in b.chunks(3) {
            let n = (u32::from(c[0]) << 16)
                | (u32::from(*c.get(1).unwrap_or(&0)) << 8)
                | u32::from(*c.get(2).unwrap_or(&0));
            for i in 0..=c.len() {
                s.push(T[(n >> (18 - 6 * i) & 63) as usize] as char);
            }
        }
        format!("eyJhbGciOiJSUzI1NiJ9.{s}.c2ln")
    }

    #[test]
    fn json() {
        let j =
            parse_json(r#" {"a": [1, 2.5, -3e2, true, false, null], "s": "x\"\\\/\n\u00e9\ud83d\ude00", "o": {}} "#)
                .unwrap();
        assert_eq!(
            j.get("a"),
            Some(&Json::Arr(vec![
                Json::Num(1.0),
                Json::Num(2.5),
                Json::Num(-300.0),
                Json::Bool(true),
                Json::Bool(false),
                Json::Null
            ]))
        );
        assert_eq!(j.str("s"), Some("x\"\\/\n\u{e9}\u{1F600}"));
        assert_eq!(j.get("o"), Some(&Json::Obj(vec![])));
        for bad in [
            "",
            "{",
            "{\"a\" 1}",
            "[1,]",
            "\"\\ud800\"",
            "{\"a\":1} x",
            "\"a\nb\"",
            "tru",
            "[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]",
        ] {
            assert!(parse_json(bad).is_err(), "{bad:?}");
        }
        assert_eq!(parse_json("{\"n\": 600}").unwrap().int("n"), Some(600));
        assert_eq!(parse_json("{\"n\": 1.5}").unwrap().int("n"), None);
        assert_eq!(parse_json("{\"n\": -1}").unwrap().int("n"), None);
    }

    #[test]
    fn base64() {
        assert_eq!(base64_decode("aGVsbG8").unwrap(), b"hello");
        assert_eq!(base64_decode("aGVsbG8=").unwrap(), b"hello");
        assert_eq!(base64_decode("-_-_").unwrap(), base64_decode("+/+/").unwrap());
        assert!(base64_decode("a").is_none());
        assert!(base64_decode("a b=").is_none());
    }

    #[test]
    fn form() {
        assert_eq!(
            form_encode(&[("scope", "openid profile"), ("g", "urn:x:y"), ("k", "a&b=c/é")]),
            "scope=openid+profile&g=urn%3Ax%3Ay&k=a%26b%3Dc%2F%C3%A9"
        );
    }

    #[test]
    fn authorize_reads_the_device_answer() {
        let mut f = fake(&[(200, DEVICE)]);
        let g = authorize(&mut f, "https://auth.example.test").unwrap();
        assert_eq!(g.user_code, "123456789");
        assert_eq!(g.verification_uri_complete.as_deref(), Some("https://auth.example.test/device?code=123456789"));
        assert_eq!((g.expires_in, g.interval), (600, 5));
        assert_eq!(f.seen[0].0, "https://auth.example.test/application/o/device/");
        assert_eq!(f.seen[0].1, "client_id=kubernetes-device&scope=openid+profile+email");
        // No interval: RFC 8628's 5 seconds.
        let mut f =
            fake(&[(200, r#"{"device_code":"d","user_code":"u","verification_uri":"b/device","expires_in":60}"#)]);
        assert_eq!(authorize(&mut f, "b").unwrap().interval, 5);
        // The grant not enabled, the throttle, a broken answer.
        let mut f = fake(&[(400, r#"{"error":"invalid_client"}"#)]);
        assert!(authorize(&mut f, "b").unwrap_err().contains("invalid_client"));
        let mut f = fake(&[(429, r#"{"error":"slow_down"}"#)]);
        assert!(authorize(&mut f, "b").unwrap_err().contains("20 an hour"));
        let mut f =
            fake(&[(200, r#"{"device_code":"d","user_code":"has space","verification_uri":"v","expires_in":60}"#)]);
        assert!(authorize(&mut f, "b").is_err());
    }

    /// The pages the person is told to open are authentik's own, on the
    /// origin the CLI asked: never another host, nor http, nor a look-alike.
    #[test]
    fn the_verification_pages_are_authentiks_own() {
        let base = "https://auth.example.test";
        for (uri, complete) in [
            ("https://evil.example/device", None),
            ("http://auth.example.test/device", None),
            ("https://auth.example.test.evil.example/device", None),
            ("https://auth.example.test@evil.example/device", None),
            ("https://auth.example.test", None),
            ("https://auth.example.test/device", Some("https://evil.example/device?code=1")),
            ("https://auth.example.test/device", Some("http://auth.example.test/device?code=1")),
        ] {
            let complete = complete.map(|c| format!(r#","verification_uri_complete":"{c}""#)).unwrap_or_default();
            let body = format!(
                r#"{{"device_code":"d","user_code":"1","verification_uri":"{uri}"{complete},"expires_in":60}}"#
            );
            let mut f = fake(&[(200, &body)]);
            let e = authorize(&mut f, base).unwrap_err();
            assert!(e.contains("outside https://auth.example.test/"), "{uri} {complete}: {e}");
        }
    }

    /// -q is curl's first argument (curl reads it nowhere else), no redirect
    /// is followed, the URL comes after --.
    #[test]
    fn curl_reads_no_curlrc_and_follows_no_redirect() {
        let c = Curl { program: "curl".into(), cacert: Some("/ca.crt".into()), https_only: true };
        for post in [false, true] {
            let a: Vec<String> = c.args("https://auth.x/t", post).iter().map(|s| s.to_string_lossy().into()).collect();
            assert_eq!(a[0], "-q", "{a:?}");
            assert_eq!(a.iter().filter(|x| *x == "-q").count(), 1);
            let at = |k: &str| a.iter().position(|x| x == k).unwrap_or_else(|| panic!("{k} in {a:?}"));
            assert_eq!(a[at("--max-redirs") + 1], "0");
            assert_eq!(a[at("--proto") + 1], "=https");
            assert_eq!(a[at("--cacert") + 1], "/ca.crt");
            assert_eq!(a[a.len() - 2..], ["--", "https://auth.x/t"]);
            assert_eq!(a.contains(&"--data-binary".to_string()), post);
            assert!(!a.iter().any(|x| x == "-L" || x == "--location" || x == "-k" || x == "--insecure"));
        }
    }

    /// --domain never writes an operator's token; anyone else's it does.
    #[test]
    fn an_operators_token_is_not_written_with_domain() {
        let g = |xs: &[&str]| xs.iter().map(|x| x.to_string()).collect::<Vec<_>>();
        for groups in [g(&["mainbus-admins"]), g(&["mainbus-viewers"]), g(&["customer-admins", "mainbus-admins"])] {
            let e = operator_token(&groups).unwrap();
            assert!(e.starts_with("error: your account is in mainbus-"), "{e}");
            assert!(e.contains(", so it is a MainBus operator account.\n"), "{e}");
            assert!(
                e.contains("\n  Operator accounts cannot use --domain due to security risks; nothing was written.\n"),
                "{e}"
            );
            assert!(
                e.ends_with("\n  Run mainbus kubeconfig -e <env> instead (requires your own environment repository)."),
                "{e}"
            );
        }
        assert!(
            operator_token(&g(&["mainbus-admins", "mainbus-viewers"]))
                .unwrap()
                .starts_with("error: your account is in mainbus-admins and mainbus-viewers, so")
        );
        for groups in [g(&[]), g(&["customer-developers", "mainbus-vpn-users"]), g(&["customer-admins"])] {
            assert_eq!(operator_token(&groups), None, "{groups:?}");
        }
        // Only the exact names: a customer group that merely looks alike is not one.
        assert_eq!(operator_token(&g(&["mainbus-admins-x", "x-mainbus-viewers"])), None);
    }

    #[test]
    fn the_api_servers_port_is_1_to_65535() {
        for ok in ["https://203.0.113.10:6443", "https://api.acme.example:1", "https://h:65535"] {
            assert!(check_server(ok).is_ok(), "{ok}");
        }
        for bad in ["https://h:0", "https://h:00000", "https://h:65536", "https://h:99999", "https://h:", "https://h"] {
            assert!(check_server(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn poll_waits_while_pending_and_returns_the_token() {
        let ok = (200, r#"{"id_token":"t"}"#.to_string());
        let (slept, r, seen) =
            run_poll(vec![err("authorization_pending"), err("authorization_pending"), ok], &grant(600, 5));
        assert_eq!(r.unwrap(), r#"{"id_token":"t"}"#);
        assert_eq!(slept, [5, 5, 5]);
        assert_eq!(seen[0].0, "https://a/application/o/token/");
        assert_eq!(
            seen[0].1,
            "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code&device_code=dc&client_id=kubernetes-device"
        );
    }

    #[test]
    fn slow_down_adds_five_seconds_for_good() {
        let ok = (200, "{}".to_string());
        let answers =
            vec![err("authorization_pending"), err("slow_down"), err("authorization_pending"), err("slow_down"), ok];
        let (slept, r, _) = run_poll(answers, &grant(600, 5));
        assert!(r.is_ok());
        assert_eq!(slept, [5, 5, 10, 10, 15]);
    }

    #[test]
    fn expired_token_and_access_denied_end_it() {
        let (_, r, _) = run_poll(vec![err("authorization_pending"), err("expired_token")], &grant(600, 5));
        assert_eq!(r.unwrap_err(), Refused::Expired);
        let (_, r, _) = run_poll(vec![err("access_denied")], &grant(600, 5));
        assert_eq!(r.unwrap_err(), Refused::Denied);
        let (_, r, _) = run_poll(vec![err("invalid_grant")], &grant(600, 5));
        assert!(matches!(r.unwrap_err(), Refused::Other(m) if m.contains("invalid_grant")));
        // A server that keeps saying pending: the CLI stops at expires_in itself.
        let (slept, r, _) = run_poll(vec![err("authorization_pending"); 3], &grant(12, 5));
        assert_eq!(r.unwrap_err(), Refused::Expired);
        assert_eq!(slept, [5, 5]);
    }

    #[test]
    fn poll_tolerates_two_dropped_requests_not_three() {
        let mut f = Fake {
            answers: VecDeque::from([Err("reset".into()), Err("reset".into()), Ok((200, "{}".into()))]),
            seen: Vec::new(),
        };
        let t = std::cell::Cell::new(0);
        assert!(poll(&mut f, "b", &grant(600, 5), &mut || t.get(), &mut |s| t.set(t.get() + s)).is_ok());
        let mut f = Fake { answers: VecDeque::from(vec![Err("reset".into()); 3]), seen: Vec::new() };
        assert!(matches!(
            poll(&mut f, "b", &grant(600, 5), &mut || t.get(), &mut |s| t.set(t.get() + s)),
            Err(Refused::Other(_))
        ));
    }

    #[test]
    fn identity_checks_issuer_audience_and_expiry() {
        let iss = "https://auth.example.test/application/o/kubernetes-device/";
        let claims = format!(
            r#"{{"iss":"{iss}","aud":"kubernetes-device","sub":"abc","exp":2000086400,"iat":2000000000,"preferred_username":"dev1","groups":["customer-developers","mainbus-vpn-users"]}}"#
        );
        let answer = format!(r#"{{"id_token":"{}","access_token":"x"}}"#, jwt(&claims));
        let (token, id) = identity(&answer, iss, 2_000_000_010).unwrap();
        assert!(token.starts_with("eyJ"));
        assert_eq!(id.sub, "abc");
        assert_eq!(id.username.as_deref(), Some("dev1"));
        assert_eq!(id.groups, ["customer-developers", "mainbus-vpn-users"]);
        assert_eq!(id.exp - id.iat.unwrap(), 86_400);
        assert_eq!(hours(86_400), "24 hours");
        assert!(
            identity(&answer, "https://other/application/o/kubernetes-device/", 2_000_000_010)
                .unwrap_err()
                .contains("issuer")
        );
        assert!(identity(&answer, iss, 2_000_086_400).unwrap_err().contains("expired"));
        let other_aud = format!(
            r#"{{"id_token":"{}"}}"#,
            jwt(&claims.replace("\"aud\":\"kubernetes-device\"", "\"aud\":\"headlamp\""))
        );
        assert!(identity(&other_aud, iss, 0).unwrap_err().contains("audience"));
        // kubelogin's client's token is not this one's.
        let kubelogin = format!(
            r#"{{"id_token":"{}"}}"#,
            jwt(&claims.replace("\"aud\":\"kubernetes-device\"", "\"aud\":\"kubernetes\""))
        );
        assert!(identity(&kubelogin, iss, 0).unwrap_err().contains("audience"));
        let list_aud = format!(
            r#"{{"id_token":"{}"}}"#,
            jwt(&claims.replace("\"aud\":\"kubernetes-device\"", "\"aud\":[\"x\",\"kubernetes-device\"]"))
        );
        assert!(identity(&list_aud, iss, 0).is_ok());
        assert!(identity(r#"{"access_token":"x"}"#, iss, 0).unwrap_err().contains("no id_token"));
        assert!(identity(r#"{"id_token":"a.b"}"#, iss, 0).is_err());
    }

    const CA_PEM_B64: &str = "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUIKLS0tLS1FTkQgQ0VSVElGSUNBVEUtLS0tLQo=";

    fn admin_file(server: &str) -> String {
        format!(
            "apiVersion: v1\nclusters:\n- cluster:\n    certificate-authority-data: {CA_PEM_B64}\n    server: {server}\n  name: mainbus-hlab\ncontexts:\n- context:\n    cluster: mainbus-hlab\n    user: mainbus-hlab\n  name: mainbus-hlab\ncurrent-context: mainbus-hlab\nkind: Config\npreferences: {{}}\nusers:\n- name: mainbus-hlab\n  user:\n    client-certificate-data: Q0VSVA==\n    client-key-data: S0VZ\n"
        )
    }

    #[test]
    fn admin_cluster_reads_two_lines_only() {
        let (server, ca) = admin_cluster(&admin_file("https://10.17.3.10:6443")).unwrap();
        assert_eq!(server, "https://10.17.3.10:6443");
        assert_eq!(ca, CA_PEM_B64);
        assert!(admin_cluster(&admin_file("https://api.example.test:6443")).is_ok());
        for bad in ["http://10.0.0.1:6443", "https://[::1]:6443", "https://h", "https://h:66$(id)"] {
            assert!(admin_cluster(&admin_file(bad)).is_err(), "{bad}");
        }
        let two = format!("{}{}", admin_file("https://a:6443"), admin_file("https://b:6443"));
        assert!(admin_cluster(&two).unwrap_err().contains("not one cluster"));
        let not_pem = admin_file("https://a:6443").replace(CA_PEM_B64, "aGVsbG8=");
        assert!(admin_cluster(&not_pem).unwrap_err().contains("PEM"));
    }

    #[test]
    fn render_names_its_own_entries() {
        let k = render("hlab", "-e hlab", "https://10.17.3.10:6443", CA_PEM_B64, "eyJ.x.y");
        assert!(k.contains("- name: mainbus-hlab\n  cluster:\n    server: \"https://10.17.3.10:6443\"\n"));
        assert!(k.contains(&format!("    certificate-authority-data: \"{CA_PEM_B64}\"\n")));
        assert!(k.contains("- name: authentik-hlab-token\n  user:\n    token: \"eyJ.x.y\"\n"));
        assert!(k.ends_with("current-context: mainbus-hlab-token\n"));
        assert!(!k.contains("client-key") && !k.contains("exec:"));
    }

    fn tmp(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("mainbus-kubeconfig-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d.canonicalize().unwrap()
    }

    #[test]
    fn writes_0600_and_never_over_a_file_without_force() {
        let d = tmp("write");
        let f = d.join("mainbus-hlab.kubeconfig");
        write_private(&f, "one\n", false).unwrap();
        assert_eq!(fs::metadata(&f).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(write_private(&f, "two\n", false).unwrap_err().contains("--force"));
        assert_eq!(fs::read_to_string(&f).unwrap(), "one\n");
        fs::set_permissions(&f, fs::Permissions::from_mode(0o644)).unwrap();
        write_private(&f, "two\n", true).unwrap();
        assert_eq!(fs::read_to_string(&f).unwrap(), "two\n");
        assert_eq!(fs::metadata(&f).unwrap().permissions().mode() & 0o777, 0o600);
        // --force replaces a link, never the file it points to.
        let target = d.join("elsewhere");
        fs::write(&target, "keep\n").unwrap();
        let link = d.join("link.kubeconfig");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(write_private(&link, "x\n", false).is_err());
        write_private(&link, "new\n", true).unwrap();
        assert_eq!(fs::read_to_string(&target).unwrap(), "keep\n");
        assert!(!fs::symlink_metadata(&link).unwrap().file_type().is_symlink());
        assert!(write_private(&d, "x", true).unwrap_err().contains("directory"));
        assert_eq!(fs::read_dir(&d).unwrap().count(), 3, "no temporary file left");
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn never_the_default_kubeconfig_nor_the_administrators() {
        let d = tmp("forbidden");
        let home = d.join("home");
        fs::create_dir_all(home.join(".kube")).unwrap();
        let admin = d.join("env/.secrets/kubeconfig");
        fs::create_dir_all(admin.parent().unwrap()).unwrap();
        fs::write(&admin, "x").unwrap();
        assert!(forbidden_output(&admin, Some(&admin), None, Some(&home)).unwrap().contains("administrator"));
        // The same file through another spelling, or through a link.
        let via = d.join("env/.secrets/../.secrets/kubeconfig");
        assert!(forbidden_output(&via, Some(&admin), None, Some(&home)).is_some());
        std::os::unix::fs::symlink(&admin, d.join("alias")).unwrap();
        assert!(forbidden_output(&d.join("alias"), Some(&admin), None, Some(&home)).is_some());
        // ~/.kube/config, even before it exists; $KUBECONFIG's files when it is set.
        assert!(
            forbidden_output(&home.join(".kube/config"), Some(&admin), None, Some(&home)).unwrap().contains("default")
        );
        let var = format!("{}:{}", d.join("a.yaml").display(), d.join("b.yaml").display());
        assert!(forbidden_output(&d.join("b.yaml"), Some(&admin), Some(&var), Some(&home)).is_some());
        assert!(forbidden_output(&home.join(".kube/config"), Some(&admin), Some(&var), Some(&home)).is_none());
        assert!(forbidden_output(&d.join("mainbus-hlab.kubeconfig"), Some(&admin), Some(&var), Some(&home)).is_none());
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn base_url_is_https_auth_or_a_loopback_for_tests() {
        assert_eq!(base_url("lab.example", None).unwrap(), ("https://auth.lab.example".to_string(), true));
        assert_eq!(base_url("x", Some("http://127.0.0.1:9000")).unwrap(), ("http://127.0.0.1:9000".to_string(), false));
        for bad in ["http://evil.example:80", "https://127.0.0.1:9000", "http://127.0.0.1", "http://127.0.0.1:9/x"] {
            assert!(base_url("x", Some(bad)).is_err(), "{bad}");
        }
        assert!(base_url("a b", None).is_err());
        assert!(base_url("", None).is_err());
        assert_eq!(base_url("Acme.Example", None).unwrap().0, "https://auth.acme.example");
        for bad in ["a..b", "-a.b", "a.b-", "a_b.c", "a/b", "a.b:443", "a@b"] {
            assert!(base_url(bad, None).is_err(), "{bad}");
        }
    }

    #[test]
    fn ui_url_is_https_ui_or_a_loopback_for_tests() {
        assert_eq!(ui_url("acme.example", None).unwrap(), ("https://ui.acme.example".to_string(), true));
        assert_eq!(ui_url("x", Some("http://127.0.0.1:9000")).unwrap(), ("http://127.0.0.1:9000".to_string(), false));
        // https too, for the tests of the CA.
        assert_eq!(ui_url("x", Some("https://localhost:9000")).unwrap(), ("https://localhost:9000".to_string(), true));
        for bad in ["https://evil.example:443", "http://10.0.0.1:80", "https://127.0.0.1", "ftp://127.0.0.1:21"] {
            assert!(ui_url("x", Some(bad)).unwrap_err().contains(TEST_UI_VAR), "{bad}");
        }
        assert!(ui_url("a b", None).is_err());
    }

    #[test]
    fn base64_encodes_as_kubectl_reads_it() {
        for (plain, enc) in [("", ""), ("f", "Zg=="), ("fo", "Zm8="), ("foo", "Zm9v"), ("foob", "Zm9vYg==")] {
            assert_eq!(base64_encode(plain.as_bytes()), enc);
        }
        let pem = base64_decode(CA_PEM_B64).unwrap();
        assert_eq!(base64_encode(&pem), CA_PEM_B64);
        assert_eq!(base64_encode(&[0xfb, 0xff]), "+/8=");
    }

    const PEM: &str = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n";
    /// sha256 of MIIB's bytes (30 82 01), as openssl x509 -fingerprint -sha256 writes it.
    const PEM_SHA256: &str =
        "CC:F7:23:80:A6:2A:23:5F:BF:54:74:C2:A8:5F:6F:68:D0:A1:39:8F:2D:AD:A1:B1:9D:F3:7E:10:D4:AE:A7:23";

    #[test]
    fn sha256_of_the_standards_vectors() {
        let hex = |b: [u8; 32]| b.iter().map(|x| format!("{x:02x}")).collect::<String>();
        assert_eq!(hex(sha256(b"")), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
        assert_eq!(hex(sha256(b"abc")), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        assert_eq!(
            hex(sha256(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq")),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        assert_eq!(hex(sha256(&[b'a'; 1_000_000])), "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0");
    }

    /// The one certificate of the PEM, the SHA-256 of its DER, as openssl
    /// prints it. The PEM is held to what kubectl (Go's pem.Decode, then
    /// AppendCertsFromPEM) trusts, so the fingerprint shown is of the only
    /// certificate kubectl will trust: one certificate, its BEGIN and END
    /// lines whole lines, its body standard padded base64 and nothing else.
    /// A second certificate, which kubectl would trust too and a person could
    /// overlook below a first that matches, is refused.
    #[test]
    fn the_cas_fingerprint() {
        assert_eq!(ca_fingerprint(PEM).unwrap(), PEM_SHA256);
        let crlf = "\n-----BEGIN CERTIFICATE-----\r\nMI\r\nIB\r\n-----END CERTIFICATE-----\r\n\n";
        assert_eq!(ca_fingerprint(crlf).unwrap(), PEM_SHA256);
        assert_eq!(
            ca_fingerprint("-----BEGIN CERTIFICATE-----\nMIIBMQ==\n-----END CERTIFICATE-----").unwrap(),
            ca_fingerprint("-----BEGIN CERTIFICATE-----\nMIIBMQ==\n-----END CERTIFICATE-----\n").unwrap()
        );
        let two = format!("{PEM}-----BEGIN CERTIFICATE-----\nMIIC\n-----END CERTIFICATE-----\n");
        assert!(ca_fingerprint(&two).unwrap_err().contains("more than one certificate"));
        for bad in [
            "",
            "-----BEGIN CERTIFICATE-----\nMIIB\n",
            "-----BEGIN CERTIFICATE-----\nM*IB\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n",
            // URL-safe base64, which Go's standard decoding refuses.
            "-----BEGIN CERTIFICATE-----\nMI-B\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\nMI_B\n-----END CERTIFICATE-----\n",
            // Unpadded, or padded inside: not standard base64.
            "-----BEGIN CERTIFICATE-----\nMIIBMQ\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\nMI=B\n-----END CERTIFICATE-----\n",
            // BEGIN or END not a whole line, as pem.Decode needs them.
            "x -----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE----- x\nMIIB\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\nMIIB-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE----- x\n",
            // Anything around it, another PEM block above all.
            "junk\n-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\njunk\n",
            "-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----\n",
            "-----BEGIN CERTIFICATE-----\nProc-Type: 4,ENCRYPTED\n\nMIIB\n-----END CERTIFICATE-----\n",
        ] {
            assert!(ca_fingerprint(bad).is_err(), "{bad:?}");
        }
    }

    /// curl's output is read up to 1 MiB and a little: more, which a
    /// chunked answer can send past --max-filesize, is an error, not
    /// memory.
    #[test]
    fn curls_output_is_capped() {
        let dir = std::env::temp_dir().join(format!("mainbus-cli-curl-cap-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let fake = |name: &str, bytes: usize| {
            let f = dir.join(name);
            fs::write(&f, format!("#!/bin/sh\nhead -c {bytes} /dev/zero | tr '\\0' x\nprintf '\\n200'\n")).unwrap();
            fs::set_permissions(&f, fs::Permissions::from_mode(0o755)).unwrap();
            Curl { program: f, cacert: None, https_only: true }
        };
        // A script just written may not be exec'd yet: a child another test
        // thread forked while the file was open for writing still holds it
        // (ETXTBSY, "Text file busy") until that child execs.
        let get = |mut c: Curl| {
            for _ in 0..50 {
                match c.get("https://ui.acme.example/kubectl/cluster") {
                    Err(e) if e.contains("Text file busy") => std::thread::sleep(std::time::Duration::from_millis(20)),
                    r => return r,
                }
            }
            c.get("https://ui.acme.example/kubectl/cluster")
        };
        let (status, body) = get(fake("small", 1024 * 1024)).unwrap();
        assert_eq!((status, body.len()), (200, 1024 * 1024));
        let e = get(fake("big", 8 * 1024 * 1024)).unwrap_err();
        assert!(e.contains("more than 1 MiB"), "{e}");
        let _ = fs::remove_dir_all(&dir);
    }

    /// The tests' loopback URLs are taken in a test build only: a release
    /// build reads neither variable.
    #[test]
    fn the_test_hooks_are_a_test_builds() {
        let get = |v: &str| (v == TEST_URL_VAR).then(|| "http://127.0.0.1:1".to_string());
        assert_eq!(test_hook(true, TEST_URL_VAR, get).as_deref(), Some("http://127.0.0.1:1"));
        assert_eq!(test_hook(false, TEST_URL_VAR, get), None);
        assert_eq!(test_hook(true, TEST_UI_VAR, get), None);
        const { assert!(TEST_HOOKS, "the tests run a build with the hooks") };
    }

    fn doc(edit: &[(&str, &str)]) -> String {
        let mut fields = vec![
            ("installation", "acme"),
            ("server", "https://203.0.113.10:6443"),
            ("certificate_authority", PEM),
            ("issuer", "https://auth.acme.example/application/o/kubernetes-device/"),
            ("client_id", "kubernetes-device"),
        ];
        for (k, v) in edit {
            match fields.iter_mut().find(|(f, _)| f == k) {
                Some(f) => f.1 = v,
                None => fields.push((k, v)),
            }
        }
        let body: Vec<String> = fields
            .iter()
            .filter(|(_, v)| *v != "<none>")
            .map(|(k, v)| format!("\"{k}\": \"{}\"", v.replace('\n', "\\n")))
            .collect();
        format!("{{{}}}", body.join(", "))
    }

    #[test]
    fn the_uis_document_gives_the_cluster_and_the_issuer() {
        let ak = "https://auth.acme.example";
        let c = cluster_doc(&doc(&[]), ak).unwrap();
        assert_eq!(
            c,
            Cluster {
                installation: "acme".into(),
                server: "https://203.0.113.10:6443".into(),
                ca_data: CA_PEM_B64.into(),
                issuer: "https://auth.acme.example/application/o/kubernetes-device/".into(),
                ca_sha256: PEM_SHA256.into(),
            }
        );
        // The same document as the rest of the kubeconfig: the PEM back.
        assert_eq!(base64_decode(&c.ca_data).unwrap(), PEM.as_bytes());
    }

    #[test]
    fn an_issuer_of_another_host_is_refused() {
        let ak = "https://auth.acme.example";
        for issuer in [
            "https://evil.example/application/o/kubernetes-device/",
            "https://auth.acme.example.evil.example/application/o/kubernetes-device/",
            "https://auth.acme.example@evil.example/application/o/kubernetes-device/",
            "https://auth.acme.example:8443/application/o/kubernetes-device/",
            "http://auth.acme.example/application/o/kubernetes-device/",
            "https://ui.acme.example/application/o/kubernetes-device/",
            "https://auth.acme.example/application/o/kubernetes-device",
            "https://auth.acme.example/../o/kubernetes-device/",
            "https://auth.acme.example/application/o/kubernetes-device/?x=/",
            "https://auth.acme.example/",
            // Another path of the right host: only the application's own.
            "https://auth.acme.example/application/o/kubernetes/",
            "https://auth.acme.example/application/o/kubernetes-device/x/",
            "https://auth.acme.example/application/o/kubernetes-device//",
            "https://auth.acme.example/if/flow/x/",
        ] {
            let e = cluster_doc(&doc(&[("issuer", issuer)]), ak).unwrap_err();
            assert!(e.contains("is not authentik's at https://auth.acme.example/"), "{issuer}: {e}");
        }
    }

    #[test]
    fn the_uis_document_is_held_to_what_the_cli_writes() {
        let ak = "https://auth.acme.example";
        for (edit, want) in [
            (("client_id", "headlamp"), "client_id"),
            // kubelogin's client: it has no device code grant.
            (("client_id", "kubernetes"), "client_id"),
            (("server", "https://203.0.113.10:0"), "server"),
            (("server", "https://203.0.113.10:65536"), "server"),
            (("server", "https://203.0.113.10:99999"), "server"),
            (("server", "http://203.0.113.10:6443"), "server"),
            (("server", "https://[2001:db8::1]:6443"), "server"),
            (("server", "https://x:6443\nkind: Secret"), "server"),
            (("certificate_authority", "not a certificate"), "PEM"),
            (("certificate_authority", "-----BEGIN CERTIFICATE-----\nM!IB\n-----END CERTIFICATE-----\n"), "PEM"),
            (("certificate_authority", "-----BEGIN CERTIFICATE-----\nMIIB\n"), "PEM"),
            (
                (
                    "certificate_authority",
                    "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n-----BEGIN CERTIFICATE-----\nMIIC\n-----END CERTIFICATE-----\n",
                ),
                "more than one certificate",
            ),
            (("certificate_authority", "-----BEGIN CERTIFICATE-----\nMI_B\n-----END CERTIFICATE-----\n"), "PEM"),
            (("installation", "a;b"), "installation"),
            (("installation", "-x"), "installation"),
            (("installation", "<none>"), "no installation"),
            (("issuer", "<none>"), "no issuer"),
        ] {
            let e = cluster_doc(&doc(&[edit]), ak).unwrap_err();
            assert!(e.contains(want), "{edit:?}: {e}");
        }
        assert!(cluster_doc("<html>", ak).unwrap_err().contains("JSON"));
        assert!(cluster_doc("[]", ak).is_err());
    }
}
