//! Signs people in through authentik with OpenID Connect: the
//! authorization code flow with PKCE (RFC 7636, S256), for a confidential
//! client.
//!
//! Why no JWT library: the ID token comes straight from authentik's token
//! endpoint, over TLS that this client verifies, in exchange for a one-time
//! code, the client secret and the PKCE verifier. OpenID Connect Core 1.0,
//! section 3.1.3.7, rule 6, allows the TLS server validation to stand in
//! for the signature check in exactly this case. The claims are still
//! checked: issuer, audience, authorized party, expiry and nonce. An ID
//! token received any other way (from a browser, in a URL) must never be
//! passed to this module.
//!
//! The raw ID token is also kept, for one use: the backups pages send it as
//! the person's bearer token to the Kubernetes API server, which checks its
//! signature with authentik's keys before it believes any of it (an
//! amendment of ADR-0017). The UI itself still never treats a
//! token that comes back from a browser as proof of anything: it only
//! forwards it, and the API server decides.

use crate::client::{Call, Client as Http};
use crate::form;
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64URL;
use serde::Deserialize;
use std::sync::Mutex;

/// One OIDC client of one issuer. Discovery runs on first use and is kept
/// once it succeeds, so the program starts even while authentik is down.
pub struct Client {
    /// Exactly as authentik states it, trailing slash included.
    pub issuer: String,
    pub client_id: String,
    pub client_secret: String,
    pub redirect_url: String,
    pub scopes: Vec<String>,
    pub http: Http,
    metadata: Mutex<Option<Metadata>>,
}

#[derive(Deserialize, Clone, Default)]
struct Metadata {
    #[serde(default)]
    issuer: Option<String>,
    #[serde(default)]
    authorization_endpoint: Option<String>,
    #[serde(default)]
    token_endpoint: Option<String>,
    #[serde(default)]
    end_session_endpoint: Option<String>,
}

/// What the UI keeps of an ID token.
#[derive(Deserialize, Clone, Debug, Default, PartialEq)]
pub struct Claims {
    #[serde(default, rename = "sub")]
    pub subject: Option<String>,
    #[serde(default)]
    pub email: Option<String>,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default, rename = "preferred_username")]
    pub username: Option<String>,
    /// None when the token has no groups claim (Go's nil list).
    #[serde(default)]
    pub groups: Option<Vec<String>>,
}

/// What a sign-in yields: the checked claims, and the ID token exactly as
/// the token endpoint sent it, with its exp (Unix seconds). Debug leaves the
/// token out: it is a credential for the Kubernetes API until expiry.
#[derive(Clone, PartialEq)]
pub struct SignIn {
    pub claims: Claims,
    pub id_token: String,
    pub expiry: i64,
}

impl std::fmt::Debug for SignIn {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SignIn")
            .field("claims", &self.claims)
            .field("id_token", &format_args!("<{} bytes>", self.id_token.len()))
            .field("expiry", &self.expiry)
            .finish()
    }
}

/// The claims checked here, on top of Claims.
#[derive(Deserialize)]
struct IdClaims {
    #[serde(flatten)]
    claims: Claims,
    #[serde(default)]
    iss: Option<String>,
    #[serde(default)]
    aud: Option<Audience>,
    #[serde(default)]
    azp: Option<String>,
    #[serde(default)]
    exp: Option<i64>,
    #[serde(default)]
    nonce: Option<String>,
}

/// A string or a list of strings (RFC 7519, section 4.1.3).
#[derive(Deserialize)]
#[serde(untagged)]
enum Audience {
    One(String),
    Many(Vec<String>),
}

impl Audience {
    fn list(&self) -> Vec<String> {
        match self {
            Audience::One(s) => vec![s.clone()],
            Audience::Many(v) => v.clone(),
        }
    }
}

/// Tolerates a small difference between authentik's clock and ours.
const CLOCK_SKEW: i64 = 60;

/// A PKCE code verifier: 32 random bytes, base64url, 43 characters (RFC
/// 7636, section 4.1). Also good as a state or nonce.
pub fn new_verifier() -> String {
    use ring::rand::{SecureRandom, SystemRandom};
    let mut b = [0u8; 32];
    // The kernel's random source; without it nothing here is safe to run.
    SystemRandom::new().fill(&mut b).expect("no randomness from the system");
    B64URL.encode(b)
}

fn challenge(verifier: &str) -> String {
    B64URL.encode(ring::digest::digest(&ring::digest::SHA256, verifier.as_bytes()))
}

/// True when s is an https:// URL with a non-empty host.
fn is_https_url(s: &str) -> bool {
    let Some(rest) = s.strip_prefix("https://") else {
        return false;
    };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    let host = authority.rsplit('@').next().unwrap_or("");
    !host.is_empty() && !host.starts_with(':') && !host.chars().any(char::is_whitespace)
}

impl Client {
    pub fn new(
        issuer: &str,
        client_id: &str,
        client_secret: &str,
        redirect_url: &str,
        scopes: &[&str],
        http: Http,
    ) -> Self {
        Client {
            issuer: issuer.to_string(),
            client_id: client_id.to_string(),
            client_secret: client_secret.to_string(),
            redirect_url: redirect_url.to_string(),
            scopes: scopes.iter().map(|s| s.to_string()).collect(),
            http,
            metadata: Mutex::new(None),
        }
    }

    fn discover(&self) -> Result<Metadata, String> {
        if let Some(m) = self.metadata.lock().unwrap_or_else(|e| e.into_inner()).clone() {
            return Ok(m);
        }
        if !is_https_url(&self.issuer) {
            return Err(format!("discovery: issuer {:?} is not an https URL", self.issuer));
        }
        let well_known = format!("{}/.well-known/openid-configuration", self.issuer.trim_end_matches('/'));
        let m: Metadata = self.get_json(Call::new("GET", &well_known)).map_err(|e| format!("discovery: {e}"))?;
        // OpenID Connect Discovery 1.0, section 4.3: the document must be for
        // the issuer we asked about, character for character.
        let iss = m.issuer.clone().unwrap_or_default();
        if iss != self.issuer {
            return Err(format!("discovery: issuer {iss:?}, want {:?}", self.issuer));
        }
        let auth = m.authorization_endpoint.as_deref().unwrap_or("");
        let token = m.token_endpoint.as_deref().unwrap_or("");
        if auth.is_empty() || token.is_empty() {
            return Err("discovery: no authorization or token endpoint".to_string());
        }
        if !is_https_url(auth) || !is_https_url(token) {
            return Err("discovery: authorization and token endpoints must use https".to_string());
        }
        if let Some(end_session) = m.end_session_endpoint.as_deref().filter(|s| !s.is_empty())
            && !is_https_url(end_session)
        {
            return Err("discovery: end_session_endpoint must use https".to_string());
        }
        let mut cached = self.metadata.lock().unwrap_or_else(|e| e.into_inner());
        *cached = Some(m.clone());
        Ok(m)
    }

    /// Where to send the browser to sign in. state, nonce and verifier are
    /// fresh per sign-in and kept by the caller until the callback.
    pub fn auth_url(&self, state: &str, nonce: &str, verifier: &str) -> Result<String, String> {
        let m = self.discover()?;
        let scope = self.scopes.join(" ");
        let ch = challenge(verifier);
        let q = form::encode(&[
            ("response_type", "code"),
            ("client_id", &self.client_id),
            ("redirect_uri", &self.redirect_url),
            ("scope", &scope),
            ("state", state),
            ("nonce", nonce),
            ("code_challenge", &ch),
            ("code_challenge_method", "S256"),
        ]);
        let endpoint = m.authorization_endpoint.unwrap_or_default();
        let sep = if endpoint.contains('?') { '&' } else { '?' };
        Ok(format!("{endpoint}{sep}{q}"))
    }

    /// authentik's logout page, to end the authentik session as well.
    pub fn end_session_url(&self) -> Result<String, String> {
        Ok(self.discover()?.end_session_endpoint.unwrap_or_default())
    }

    /// Trades the code for tokens and returns the checked claims of the ID
    /// token.
    pub fn exchange(&self, code: &str, verifier: &str, nonce: &str) -> Result<Claims, String> {
        self.exchange_tokens(code, verifier, nonce).map(|s| s.claims)
    }

    /// As exchange, checked the same way, and also returns the raw ID token
    /// as received and its exp.
    pub fn exchange_tokens(&self, code: &str, verifier: &str, nonce: &str) -> Result<SignIn, String> {
        let m = self.discover()?;
        let body = form::encode(&[
            ("grant_type", "authorization_code"),
            ("code", code),
            ("redirect_uri", &self.redirect_url),
            ("code_verifier", verifier),
        ]);
        let token_endpoint = m.token_endpoint.unwrap_or_default();
        // RFC 6749, section 2.3.1: both parts form-encoded before basic auth.
        let call = Call::new("POST", &token_endpoint)
            .header("Content-Type", "application/x-www-form-urlencoded")
            .basic_auth(&form::query_escape(&self.client_id), &form::query_escape(&self.client_secret))
            .body(body.into_bytes());
        #[derive(Deserialize)]
        struct Token {
            #[serde(default)]
            id_token: Option<String>,
        }
        let tok: Token = self.get_json(call).map_err(|e| format!("token: {e}"))?;
        let id_token = tok.id_token.unwrap_or_default();
        let (claims, expiry) = self.check_id_token(&id_token, nonce)?;
        Ok(SignIn { claims, id_token, expiry })
    }

    /// OpenID Connect Core 1.0, section 3.1.3.7, except the signature (see
    /// the module comment). Returns the claims and the exp.
    fn check_id_token(&self, raw: &str, nonce: &str) -> Result<(Claims, i64), String> {
        let parts: Vec<&str> = raw.split('.').collect();
        if parts.len() != 3 {
            return Err("id token: not a JWT".to_string());
        }
        let payload = B64URL.decode(parts[1]).map_err(|e| format!("id token: {e}"))?;
        let t: IdClaims = serde_json::from_slice(&payload).map_err(|e| format!("id token: {e}"))?;
        let aud = t.aud.as_ref().map(Audience::list).unwrap_or_default();
        let iss = t.iss.clone().unwrap_or_default();
        if iss != self.issuer {
            return Err(format!("id token: issuer {iss:?}"));
        }
        if !aud.contains(&self.client_id) {
            return Err(format!("id token: audience {aud:?}"));
        }
        if aud.len() > 1 && t.azp.as_deref().unwrap_or("") != self.client_id {
            return Err(format!("id token: authorized party {:?}", t.azp.unwrap_or_default()));
        }
        let exp = t.exp.unwrap_or(0);
        if exp + CLOCK_SKEW < crate::clock::now_unix() {
            return Err("id token: expired".to_string());
        }
        if nonce.is_empty() || t.nonce.as_deref() != Some(nonce) {
            return Err("id token: nonce does not match".to_string());
        }
        if t.claims.subject.as_deref().unwrap_or("").is_empty() {
            return Err("id token: no subject".to_string());
        }
        Ok((t.claims, exp))
    }

    /// Sends call and decodes a 200 JSON answer. Error bodies are cut short:
    /// they never carry a secret, but they can be long.
    fn get_json<T: serde::de::DeserializeOwned>(&self, call: Call) -> Result<T, String> {
        // Direct verified TLS only: no downgrade to HTTP and no redirects
        // that could leak the client secret, code, or PKCE verifier.
        let a = self.http.send(call.limit(1 << 20).https_only(true).max_redirects(0))?;
        if a.status != 200 {
            return Err(format!("{}: {}", a.status_line(), a.body_start(200)));
        }
        serde_json::from_slice(&a.body).map_err(|e| e.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::oidc::Provider;
    use serde_json::json;

    fn new_client(p: &Provider) -> Client {
        Client::new(
            &p.issuer(),
            "mainbus-ui",
            "s3cret",
            "https://ui.example.test/auth/callback",
            &["openid", "email", "profile"],
            p.client(),
        )
    }

    /// The first half of a sign-in: the authorization URL, and the code the
    /// fake provider hands out for it.
    fn start_login(c: &Client, p: &Provider, nonce: &str, verifier: &str) -> String {
        let auth_url = c.auth_url("state-1", nonce, verifier).expect("auth_url");
        let query = auth_url.split_once('?').unwrap().1;
        p.authorize(&form::parse_query(query))
    }

    #[test]
    fn auth_url_uses_pkce_with_s256() {
        let p = Provider::new();
        let c = new_client(&p);
        let verifier = new_verifier();
        let auth_url = c.auth_url("state-1", "nonce-1", &verifier).unwrap();
        let q = form::parse_query(auth_url.split_once('?').unwrap().1);
        let want = B64URL.encode(ring::digest::digest(&ring::digest::SHA256, verifier.as_bytes()));
        for (k, v) in [
            ("response_type", "code"),
            ("client_id", "mainbus-ui"),
            ("redirect_uri", "https://ui.example.test/auth/callback"),
            ("scope", "openid email profile"),
            ("state", "state-1"),
            ("nonce", "nonce-1"),
            ("code_challenge", want.as_str()),
            ("code_challenge_method", "S256"),
        ] {
            assert_eq!(form::get(&q, k), v, "{k}");
        }
        assert!(auth_url.starts_with(&(p.issuer() + "authorize")), "{auth_url} is not the discovered endpoint");
    }

    #[test]
    fn verifier_is_long_and_random() {
        let (a, b) = (new_verifier(), new_verifier());
        // RFC 7636 4.1: 43 to 128 characters.
        assert!((43..=128).contains(&a.len()), "verifier length {}", a.len());
        assert_ne!(a, b);
    }

    #[test]
    fn exchange_returns_the_claims() {
        let p = Provider::new();
        p.set_claims(json!({"sub": "u1", "email": "ada@example.test", "name": "Ada Lovelace",
            "preferred_username": "ada", "groups": ["customer-admins"]}));
        let c = new_client(&p);
        let verifier = new_verifier();
        let code = start_login(&c, &p, "nonce-1", &verifier);
        let claims = c.exchange(&code, &verifier, "nonce-1").expect("exchange");
        assert_eq!(
            claims,
            Claims {
                subject: Some("u1".into()),
                email: Some("ada@example.test".into()),
                name: Some("Ada Lovelace".into()),
                username: Some("ada".into()),
                groups: Some(vec!["customer-admins".into()]),
            }
        );
        assert_eq!(p.last_client_auth(), "mainbus-ui:s3cret", "the token request must use the client's basic auth");
    }

    #[test]
    fn exchange_sends_the_verifier() {
        let p = Provider::new();
        let c = new_client(&p);
        let code = start_login(&c, &p, "nonce-1", &new_verifier());
        // The fake provider checks the verifier against the challenge, as authentik does.
        assert!(c.exchange(&code, &new_verifier(), "nonce-1").is_err(), "exchange with another verifier succeeded");
    }

    type Mutate = Box<dyn Fn(&Provider)>;

    /// ID tokens and answers a sign-in must refuse.
    fn bad_id_tokens() -> Vec<(&'static str, Mutate)> {
        let now = crate::clock::now_unix();
        vec![
            ("wrong nonce", Box::new(|p| p.set_override(json!({"nonce": "other"})))),
            ("wrong audience", Box::new(|p| p.set_override(json!({"aud": "grafana"})))),
            ("wrong issuer", Box::new(|p| p.set_override(json!({"iss": "https://evil.test/"})))),
            ("expired", Box::new(move |p| p.set_override(json!({"exp": now - 600})))),
            ("no subject", Box::new(|p| p.set_override(json!({"sub": ""})))),
            ("other party", Box::new(|p| p.set_override(json!({"aud": ["mainbus-ui", "grafana"], "azp": "grafana"})))),
            ("token endpoint error", Box::new(|p| p.set_token_status(400))),
        ]
    }

    #[test]
    fn exchange_refuses_bad_id_tokens() {
        for (name, mutate) in bad_id_tokens() {
            let p = Provider::new();
            let c = new_client(&p);
            let verifier = new_verifier();
            let code = start_login(&c, &p, "nonce-1", &verifier);
            mutate(&p);
            if let Ok(claims) = c.exchange(&code, &verifier, "nonce-1") {
                panic!("{name}: exchange accepted it: {claims:?}");
            }
        }
    }

    #[test]
    fn exchange_tokens_refuses_what_exchange_refuses() {
        for (name, mutate) in bad_id_tokens() {
            let p = Provider::new();
            let c = new_client(&p);
            let verifier = new_verifier();
            let code = start_login(&c, &p, "nonce-1", &verifier);
            mutate(&p);
            if let Ok(s) = c.exchange_tokens(&code, &verifier, "nonce-1") {
                panic!("{name}: exchange_tokens accepted it: {s:?}");
            }
        }
    }

    #[test]
    fn exchange_tokens_returns_the_issued_token_and_its_expiry() {
        let p = Provider::new();
        p.set_claims(json!({"sub": "u1", "preferred_username": "ada", "groups": ["customer-admins"]}));
        let exp = crate::clock::now_unix() + 3600;
        p.set_id_token_exp(exp);
        let c = new_client(&p);
        let verifier = new_verifier();
        let code = start_login(&c, &p, "nonce-1", &verifier);
        let s = c.exchange_tokens(&code, &verifier, "nonce-1").expect("exchange_tokens");
        assert!(!p.last_id_token().is_empty());
        assert_eq!(s.id_token, p.last_id_token(), "not the token the provider issued, byte for byte");
        assert_eq!(s.expiry, exp);
        assert_eq!(s.claims.subject.as_deref(), Some("u1"));
        assert_eq!(s.claims.groups, Some(vec!["customer-admins".to_string()]));
        // The same claims as exchange gives for the same answer.
        let code = start_login(&c, &p, "nonce-2", &verifier);
        assert_eq!(c.exchange(&code, &verifier, "nonce-2").expect("exchange"), s.claims);
        // Debug output never carries the token.
        let debug = format!("{s:?}");
        assert!(!debug.contains(&s.id_token), "Debug shows the token: {debug}");
        assert!(debug.contains("u1"), "{debug}");
    }

    #[test]
    fn exchange_tokens_default_expiry() {
        let p = Provider::new();
        let c = new_client(&p);
        let verifier = new_verifier();
        let code = start_login(&c, &p, "nonce-1", &verifier);
        let before = crate::clock::now_unix();
        let s = c.exchange_tokens(&code, &verifier, "nonce-1").expect("exchange_tokens");
        let after = crate::clock::now_unix();
        assert!((before + 300..=after + 300).contains(&s.expiry), "expiry {} not five minutes ahead", s.expiry);
        assert_eq!(s.id_token, p.last_id_token());
    }

    #[test]
    fn exchange_accepts_an_audience_list() {
        let p = Provider::new();
        let c = new_client(&p);
        let verifier = new_verifier();
        let code = start_login(&c, &p, "nonce-1", &verifier);
        p.set_override(json!({"aud": ["mainbus-ui"]}));
        c.exchange(&code, &verifier, "nonce-1").expect("exchange");
    }

    #[test]
    fn discovery_refuses_another_issuer() {
        let p = Provider::new();
        p.set_discovery_issuer("https://evil.test/");
        let c = new_client(&p);
        assert!(c.auth_url("s", "n", &new_verifier()).is_err(), "a discovery document for another issuer was accepted");
    }

    #[test]
    fn discovery_is_retried_after_a_failure() {
        let p = Provider::new();
        p.set_discovery_status(503);
        let c = new_client(&p);
        assert!(c.auth_url("s", "n", &new_verifier()).is_err(), "auth_url succeeded while discovery failed");
        // authentik came back: the next sign-in works without a restart.
        p.set_discovery_status(0);
        c.auth_url("s", "n", &new_verifier()).expect("auth_url after authentik came back");
    }

    #[test]
    fn end_session_url() {
        let p = Provider::new();
        let c = new_client(&p);
        assert_eq!(c.end_session_url().unwrap(), p.issuer() + "end-session/");
    }

    #[test]
    fn discovery_refuses_non_https_urls_and_redirects() {
        use crate::http::{Request, Response};
        use crate::testing::tls::TestServer;
        use crate::testing::{FnHandler, json as answer};
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};

        // Non-HTTPS issuer is rejected before any network call.
        let plain = TestServer::start(false, Arc::new(FnHandler(|_: &Request| Response::text(500, "unexpected"))));
        let c = Client::new(
            &(plain.url.clone() + "/"),
            "mainbus-ui",
            "s3cret",
            "https://ui.example.test/auth/callback",
            &["openid"],
            plain.client(),
        );
        assert!(c.auth_url("s", "n", &new_verifier()).is_err());

        // Discovery returning http:// for any endpoint is rejected.
        for (name, auth, token, end_session) in [
            ("http auth", "http://auth.example.test/authorize", "https://auth.example.test/token", ""),
            ("http token", "https://auth.example.test/authorize", "http://auth.example.test/token", ""),
            (
                "http end_session",
                "https://auth.example.test/authorize",
                "https://auth.example.test/token",
                "http://auth.example.test/end-session/",
            ),
        ] {
            let issuer = Arc::new(Mutex::new(String::new()));
            let iss = issuer.clone();
            let srv = TestServer::start(
                true,
                Arc::new(FnHandler(move |_: &Request| {
                    let i = iss.lock().unwrap().clone();
                    answer(
                        200,
                        &json!({
                            "issuer": i,
                            "authorization_endpoint": auth,
                            "token_endpoint": token,
                            "end_session_endpoint": end_session,
                        }),
                    )
                })),
            );
            let i = srv.url.clone() + "/";
            *issuer.lock().unwrap() = i.clone();
            let c = Client::new(
                &i,
                "mainbus-ui",
                "s3cret",
                "https://ui.example.test/auth/callback",
                &["openid"],
                srv.client(),
            );
            assert!(c.auth_url("s", "n", &new_verifier()).is_err(), "{name} was accepted");
        }

        // Discovery 307 redirect is rejected without following.
        let followed = Arc::new(AtomicUsize::new(0));
        let f = followed.clone();
        let srv = TestServer::start(
            true,
            Arc::new(FnHandler(move |r: &Request| match r.path.as_str() {
                "/.well-known/openid-configuration" => Response::redirect(r, "/other", 307),
                _ => {
                    f.fetch_add(1, Ordering::SeqCst);
                    Response::text(200, "{}")
                }
            })),
        );
        let c = Client::new(
            &(srv.url.clone() + "/"),
            "mainbus-ui",
            "s3cret",
            "https://ui.example.test/auth/callback",
            &["openid"],
            srv.client(),
        );
        assert!(c.auth_url("s", "n", &new_verifier()).is_err(), "discovery redirect was followed");
        assert_eq!(followed.load(Ordering::SeqCst), 0);

        // Token endpoint 307 redirect is rejected without following.
        let token_followed = Arc::new(AtomicUsize::new(0));
        let tf = token_followed.clone();
        let base = Arc::new(Mutex::new(String::new()));
        let b = base.clone();
        let srv = TestServer::start(
            true,
            Arc::new(FnHandler(move |r: &Request| {
                let u = b.lock().unwrap().clone();
                match r.path.as_str() {
                    "/.well-known/openid-configuration" => answer(
                        200,
                        &json!({
                            "issuer": u.clone() + "/",
                            "authorization_endpoint": u.clone() + "/authorize",
                            "token_endpoint": u + "/token",
                        }),
                    ),
                    "/token" => Response::redirect(r, "/steal", 307),
                    _ => {
                        tf.fetch_add(1, Ordering::SeqCst);
                        Response::text(200, "{}")
                    }
                }
            })),
        );
        *base.lock().unwrap() = srv.url.clone();
        let c = Client::new(
            &(srv.url.clone() + "/"),
            "mainbus-ui",
            "s3cret",
            "https://ui.example.test/auth/callback",
            &["openid"],
            srv.client(),
        );
        assert!(c.exchange("code", &new_verifier(), "nonce").is_err(), "token redirect was followed");
        assert_eq!(token_followed.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn discovery_does_not_hold_mutex_across_http() {
        use crate::http::Request;
        use crate::testing::tls::TestServer;
        use crate::testing::{FnHandler, json as answer};
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::{Arc, Condvar};
        use std::time::{Duration, Instant};

        let in_flight = Arc::new((Mutex::new(0usize), Condvar::new()));
        let peak = Arc::new(AtomicUsize::new(0));
        let base = Arc::new(Mutex::new(String::new()));
        let (fl, pk, b) = (in_flight.clone(), peak.clone(), base.clone());
        let srv = TestServer::start(
            true,
            Arc::new(FnHandler(move |_: &Request| {
                let (lock, cv) = &*fl;
                let mut n = lock.lock().unwrap();
                *n += 1;
                pk.fetch_max(*n, Ordering::SeqCst);
                cv.notify_all();
                let (mut n, _) = cv.wait_timeout_while(n, Duration::from_secs(2), |c| *c < 2).unwrap();
                let u = b.lock().unwrap().clone();
                let resp = answer(
                    200,
                    &json!({
                        "issuer": u.clone() + "/",
                        "authorization_endpoint": u.clone() + "/authorize",
                        "token_endpoint": u + "/token",
                    }),
                );
                // Keep *n at 2 until the peer wakes so both observe concurrency >= 2.
                if pk.load(Ordering::SeqCst) < 2 {
                    *n -= 1;
                }
                resp
            })),
        );
        *base.lock().unwrap() = srv.url.clone();
        let client = Arc::new(Client::new(
            &(srv.url.clone() + "/"),
            "mainbus-ui",
            "s3cret",
            "https://ui.example.test/auth/callback",
            &["openid"],
            srv.client(),
        ));
        let start = Instant::now();
        let (c1, c2) = (client.clone(), client.clone());
        let t1 = std::thread::spawn(move || c1.auth_url("s1", "n1", &new_verifier()));
        let t2 = std::thread::spawn(move || c2.auth_url("s2", "n2", &new_verifier()));
        t1.join().unwrap().expect("thread 1 auth_url");
        t2.join().unwrap().expect("thread 2 auth_url");
        assert!(peak.load(Ordering::SeqCst) >= 2, "discovery serialized behind mutex");
        assert!(start.elapsed() < Duration::from_secs(2), "concurrent discovery took {:?}", start.elapsed());
    }
}
