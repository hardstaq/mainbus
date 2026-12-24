//! A fake OpenID Connect provider: discovery, an authorization step without
//! a browser, and a token endpoint that checks the client's secret and the
//! PKCE verifier the way authentik does.

use super::{FnHandler, basic_auth, json};
use crate::client::Client;
use crate::form;
use crate::http::{Request, Response};
use crate::testing::tls::TestServer;
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64URL;
use serde_json::{Map, Value, json};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};

struct Grant {
    challenge: String,
    nonce: String,
    redirect_uri: String,
}

#[derive(Default)]
struct State {
    base: String,
    /// Into every ID token (iss, aud, exp, iat and nonce are added).
    claims: Map<String, Value>,
    /// Replaces claims after the defaults.
    override_claims: Map<String, Value>,
    discovery_issuer: String,
    discovery_status: u16,
    token_status: u16,
    codes: HashMap<String, Grant>,
    issued: usize,
    client_auth: String,
    /// The ID token's exp; 0: now + 300 at issue time.
    id_token_exp: i64,
    /// The raw ID token of the last successful token request.
    last_id_token: String,
}

/// One fake issuer on a TLS test server.
pub struct Provider {
    server: TestServer,
    state: Arc<Mutex<State>>,
}

fn obj(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

impl Provider {
    pub fn new() -> Provider {
        let state = Arc::new(Mutex::new(State { claims: obj(json!({"sub": "user-1"})), ..Default::default() }));
        let st = state.clone();
        let server = TestServer::start(true, Arc::new(FnHandler(move |r: &Request| handle(&st, r))));
        state.lock().unwrap().base = server.url.clone();
        Provider { server, state }
    }

    /// The issuer, with a trailing slash as authentik's per-provider issuers have.
    pub fn issuer(&self) -> String {
        self.server.url.clone() + "/"
    }

    /// A client that trusts the provider's certificate.
    pub fn client(&self) -> Client {
        self.server.client()
    }

    pub fn set_claims(&self, v: Value) {
        self.state.lock().unwrap().claims = obj(v);
    }

    pub fn set_override(&self, v: Value) {
        self.state.lock().unwrap().override_claims = obj(v);
    }

    pub fn set_discovery_issuer(&self, s: &str) {
        self.state.lock().unwrap().discovery_issuer = s.to_string();
    }

    pub fn set_discovery_status(&self, s: u16) {
        self.state.lock().unwrap().discovery_status = s;
    }

    pub fn set_token_status(&self, s: u16) {
        self.state.lock().unwrap().token_status = s;
    }

    /// The exp of the ID tokens issued from now on (Unix seconds), instead
    /// of five minutes after issue. set_override can still replace it.
    pub fn set_id_token_exp(&self, exp: i64) {
        self.state.lock().unwrap().id_token_exp = exp;
    }

    /// The raw ID token the token endpoint issued last, exactly as sent;
    /// empty before the first.
    pub fn last_id_token(&self) -> String {
        self.state.lock().unwrap().last_id_token.clone()
    }

    /// The basic auth of the last token request, "id:secret".
    pub fn last_client_auth(&self) -> String {
        self.state.lock().unwrap().client_auth.clone()
    }

    /// Plays the browser and the user: takes the query of an authorization
    /// request and returns the code the provider would redirect back with.
    pub fn authorize(&self, q: &[(String, String)]) -> String {
        assert!(
            form::get(q, "code_challenge_method") == "S256" && !form::get(q, "code_challenge").is_empty(),
            "authorization request without an S256 challenge: {q:?}"
        );
        let mut s = self.state.lock().unwrap();
        s.issued += 1;
        let code = format!("code-{}", s.issued);
        s.codes.insert(
            code.clone(),
            Grant {
                challenge: form::get(q, "code_challenge").to_string(),
                nonce: form::get(q, "nonce").to_string(),
                redirect_uri: form::get(q, "redirect_uri").to_string(),
            },
        );
        code
    }
}

fn error(status: u16, body: &str) -> Response {
    Response::text(status, body)
}

fn handle(state: &Mutex<State>, r: &Request) -> Response {
    match (r.method.as_str(), r.path.as_str()) {
        ("GET", "/.well-known/openid-configuration") => {
            let s = state.lock().unwrap();
            if s.discovery_status != 0 {
                return error(s.discovery_status, "unavailable");
            }
            let issuer = s.base.clone() + "/";
            let claimed = if s.discovery_issuer.is_empty() { issuer.clone() } else { s.discovery_issuer.clone() };
            json(
                200,
                &json!({
                    "issuer": claimed,
                    "authorization_endpoint": issuer.clone() + "authorize",
                    "token_endpoint": s.base.clone() + "/token",
                    "end_session_endpoint": issuer + "end-session/",
                }),
            )
        }
        ("POST", "/token") => token(state, r),
        _ => error(404, "404 page not found"),
    }
}

fn token(state: &Mutex<State>, r: &Request) -> Response {
    let (id, secret) = basic_auth(r).unwrap_or_default();
    let form = form::parse_query(&String::from_utf8_lossy(&r.body));
    let code = form::get(&form, "code");
    let mut s = state.lock().unwrap();
    s.client_auth = format!("{id}:{secret}");
    let grant = s.codes.remove(code);
    let sum = B64URL.encode(ring::digest::digest(&ring::digest::SHA256, form::get(&form, "code_verifier").as_bytes()));
    if s.token_status != 0 {
        return error(s.token_status, r#"{"error":"server_error"}"#);
    }
    if id != "mainbus-ui" || secret != "s3cret" {
        return error(401, r#"{"error":"invalid_client"}"#);
    }
    let Some(g) = grant else {
        return error(400, r#"{"error":"invalid_grant"}"#);
    };
    if form::get(&form, "grant_type") != "authorization_code" || form::get(&form, "redirect_uri") != g.redirect_uri {
        return error(400, r#"{"error":"invalid_grant"}"#);
    }
    if sum != g.challenge {
        return error(400, r#"{"error":"invalid_grant","error_description":"PKCE"}"#);
    }
    let now = crate::clock::now_unix();
    let exp = if s.id_token_exp != 0 { s.id_token_exp } else { now + 300 };
    let mut claims = obj(json!({
        "iss": s.base.clone() + "/",
        "aud": "mainbus-ui",
        "exp": exp,
        "iat": now,
        "nonce": g.nonce,
    }));
    for (k, v) in s.claims.iter().chain(s.override_claims.iter()) {
        claims.insert(k.clone(), v.clone());
    }
    let id_token = unsigned_jwt(&Value::Object(claims));
    s.last_id_token = id_token.clone();
    json(
        200,
        &json!({
            "access_token": "access-1",
            "token_type": "Bearer",
            "expires_in": (exp - now).max(0),
            "id_token": id_token,
        }),
    )
}

/// Enough here: the client trusts the ID token because it came straight
/// from the token endpoint over TLS, not because of its signature
/// (src/oidc.rs explains why).
fn unsigned_jwt(claims: &Value) -> String {
    let header = json!({"alg": "RS256", "typ": "JWT"});
    format!(
        "{}.{}.{}",
        B64URL.encode(header.to_string()),
        B64URL.encode(claims.to_string()),
        B64URL.encode("not-checked")
    )
}
