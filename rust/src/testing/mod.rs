//! Test support, compiled for `cargo test` only: TLS test servers and the
//! fake services the tests talk to (authentik's OpenID Connect provider,
//! Forgejo, the Kubernetes API, the Kubernetes API of the backups pages, and
//! the spawner's Forgejo and Kubernetes API).
//! The leavers' fakes are in its tests.
// Each fake starts a server: new() is never a cheap default.
#![allow(clippy::new_without_default)]

pub mod ci;
pub mod customer;
pub mod kube_api;
pub mod oidc;
pub mod tls;

use crate::http::{Request, Response};

/// A handler made of a closure.
pub struct FnHandler<F>(pub F);

impl<F: Fn(&Request) -> Response + Send + Sync> crate::http::Handler for FnHandler<F> {
    fn serve(&self, req: &Request) -> Response {
        (self.0)(req)
    }
}

/// A JSON answer.
pub fn json(status: u16, v: &serde_json::Value) -> Response {
    let mut r = Response::new(status);
    r.set("Content-Type", "application/json");
    r.body = format!("{v}\n").into_bytes();
    r
}

/// The user and password of HTTP basic authentication.
pub fn basic_auth(req: &Request) -> Option<(String, String)> {
    use base64::Engine;
    let token = req.header("Authorization").strip_prefix("Basic ")?;
    let raw = base64::engine::general_purpose::STANDARD.decode(token).ok()?;
    let s = String::from_utf8(raw).ok()?;
    let (u, p) = s.split_once(':')?;
    Some((u.to_string(), p.to_string()))
}

/// The cookies an answer sets, as Go's Response.Cookies reads them.
#[derive(Debug, Clone, Default)]
pub struct SetCookie {
    pub name: String,
    pub value: String,
    pub path: String,
    pub max_age: Option<i64>,
    pub http_only: bool,
    pub secure: bool,
    pub same_site: String,
}

pub fn cookie(resp: &Response, name: &str) -> Option<SetCookie> {
    resp.header_values("Set-Cookie").into_iter().map(parse_set_cookie).find(|c| c.name == name)
}

fn parse_set_cookie(s: &str) -> SetCookie {
    let mut parts = s.split(';').map(str::trim);
    let (name, value) = parts.next().and_then(|p| p.split_once('=')).unwrap_or(("", ""));
    let mut c = SetCookie { name: name.to_string(), value: value.to_string(), ..Default::default() };
    for p in parts {
        let (k, v) = p.split_once('=').unwrap_or((p, ""));
        match k.to_ascii_lowercase().as_str() {
            "path" => c.path = v.to_string(),
            "max-age" => c.max_age = v.parse().ok(),
            "httponly" => c.http_only = true,
            "secure" => c.secure = true,
            "samesite" => c.same_site = v.to_string(),
            _ => {}
        }
    }
    c
}
