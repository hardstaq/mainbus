//! Signed cookies: base64url(JSON) "." base64url(HMAC-SHA256 of the first
//! part, keyed with the session secret). Signed, not encrypted: they hold
//! only what the person may see about themselves (their name, e-mail and
//! groups) and, during sign-in, the PKCE verifier of their own browser. The
//! UI keeps no state of its own, so any replica serves any request. The
//! format is the Go UI's: cookies it signed stay valid. The Session cookie is
//! keyed with the session secret itself; the sign-in's Flow cookie with a key
//! HKDF-SHA256 derives from it (info "flow-cookie v1"), so neither verifies
//! as the other.
//!
//! Both refuse unknown fields, so the field set is the cookie's version: a
//! release that adds a field to Session signs everybody out on a rollback to
//! one without it (they are sent to sign in again, nothing worse). Add one
//! only when that is acceptable.
//!
//! One cookie is encrypted, the backups pages' KUBE_COOKIE: it holds the
//! person's authentik ID token, which the Kubernetes API server accepts as
//! their bearer token for its hour (an amendment of ADR-0017). Signed alone, anyone who got hold of the cookie
//! could replay the token against the API server directly; sealed with
//! AES-256-GCM, the browser holds an opaque value that works only through
//! the UI's own forms, and only with the session it was issued for (the
//! subject and sign-in time are its additional data). Its key comes from the
//! session secret through HKDF-SHA256 with its own salt and info, so it is
//! never the HMAC key above. A fresh random 96-bit nonce per seal: one seal
//! per sign-in stays far below AES-GCM's limit for random nonces.
//! value = base64url(nonce || ciphertext || tag).

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64URL;
use ring::rand::{SecureRandom, SystemRandom};
use ring::{aead, hkdf, hmac};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct Session {
    pub sub: String,
    pub name: String,
    pub email: String,
    pub username: String,
    /// None when authentik sent no groups (null, as Go wrote a nil list).
    pub groups: Option<Vec<String>>,
    /// When authentik last signed the person in: an action needs a sign-in no
    /// older than FRESH_TTL, so authentik has checked the groups again.
    #[serde(rename = "auth")]
    pub auth_time: i64,
    #[serde(rename = "exp")]
    pub expiry: i64,
}

/// What the callback needs to finish a sign-in it started.
#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct Flow {
    pub state: String,
    pub nonce: String,
    pub verifier: String,
    /// Where to go after the sign-in, if next_path_ok (mod.rs) accepts it.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub next: String,
    #[serde(rename = "exp")]
    pub expiry: i64,
}

/// A signed cookie's expiry (Unix seconds), key separation, and required
/// fields. Session keeps the raw session secret so Go-signed cookies stay
/// valid; Flow derives its own key so a Flow cookie cannot authenticate a
/// Session or vice versa.
pub trait Expiry {
    fn expiry(&self) -> i64;
    fn hmac_key(secret: &[u8]) -> hmac::Key;
    fn valid(&self) -> bool;
}

impl Expiry for Session {
    fn expiry(&self) -> i64 {
        self.expiry
    }

    fn hmac_key(secret: &[u8]) -> hmac::Key {
        key(secret)
    }

    fn valid(&self) -> bool {
        !self.sub.is_empty()
    }
}

impl Expiry for Flow {
    fn expiry(&self) -> i64 {
        self.expiry
    }

    fn hmac_key(secret: &[u8]) -> hmac::Key {
        flow_key(secret)
    }

    fn valid(&self) -> bool {
        !self.state.is_empty() && !self.nonce.is_empty() && !self.verifier.is_empty()
    }
}

fn key(secret: &[u8]) -> hmac::Key {
    hmac::Key::new(hmac::HMAC_SHA256, secret)
}

const FLOW_SALT: &[u8] = b"mainbus-ui";
const FLOW_INFO: &[u8] = b"flow-cookie v1";

/// The HMAC-SHA256 key of Flow cookies: HKDF-SHA256 over the session secret,
/// separated from the raw Session HMAC key.
fn flow_key(secret: &[u8]) -> hmac::Key {
    let prk = hkdf::Salt::new(hkdf::HKDF_SHA256, FLOW_SALT).extract(secret);
    let mut k = [0u8; 32];
    prk.expand(&[FLOW_INFO], hmac::HMAC_SHA256).expect("32-byte HKDF expand").fill(&mut k).expect("32-byte HKDF fill");
    hmac::Key::new(hmac::HMAC_SHA256, &k)
}

pub fn sign<T: Serialize + Expiry>(secret: &[u8], v: &T) -> String {
    // Serializing these plain structs cannot fail.
    let payload = serde_json::to_vec(v).unwrap_or_default();
    let p = B64URL.encode(payload);
    let tag = hmac::sign(&T::hmac_key(secret), p.as_bytes());
    format!("{p}.{}", B64URL.encode(tag.as_ref()))
}

/// The cookie's content if its signature is ours, it is valid, and it has not
/// expired.
pub fn verify<T: DeserializeOwned + Expiry>(secret: &[u8], value: &str, now: i64) -> Option<T> {
    let (p, sig) = value.split_once('.')?;
    let got = B64URL.decode(sig).ok()?;
    // Constant time.
    hmac::verify(&T::hmac_key(secret), p.as_bytes(), &got).ok()?;
    let v: T = serde_json::from_slice(&B64URL.decode(p).ok()?).ok()?;
    (now < v.expiry() && v.valid()).then_some(v)
}

/// The person's ID token for the Kubernetes API, and its exp (Unix seconds).
/// Debug leaves the token out.
#[derive(Serialize, Deserialize, Clone, PartialEq)]
pub struct KubeToken {
    pub token: String,
    pub exp: i64,
}

impl std::fmt::Debug for KubeToken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KubeToken")
            .field("token", &format_args!("<{} bytes>", self.token.len()))
            .field("exp", &self.exp)
            .finish()
    }
}

/// The sealed KubeToken's cookie, sent only to the backups pages.
pub const KUBE_COOKIE: &str = "mainbus_ui_kube";
pub const KUBE_COOKIE_PATH: &str = "/backups";
/// The longest sealed value set: with the name and attributes the cookie
/// stays under the 4096 bytes browsers keep (RFC 6265, section 6.1).
pub const MAX_COOKIE_VALUE: usize = 3800;

const KUBE_SALT: &[u8] = b"mainbus-ui";
const KUBE_INFO: &[u8] = b"kube-token-cookie v1";
const KUBE_AAD: &[u8] = b"mainbus_ui_kube:";

/// The AES-256-GCM key of KUBE_COOKIE: HKDF-SHA256 over the session secret.
fn kube_key_bytes(secret: &[u8]) -> Option<[u8; 32]> {
    let prk = hkdf::Salt::new(hkdf::HKDF_SHA256, KUBE_SALT).extract(secret);
    let mut k = [0u8; 32];
    prk.expand(&[KUBE_INFO], &aead::AES_256_GCM).ok()?.fill(&mut k).ok()?;
    Some(k)
}

fn kube_key(secret: &[u8]) -> Option<aead::LessSafeKey> {
    let k = kube_key_bytes(secret)?;
    Some(aead::LessSafeKey::new(aead::UnboundKey::new(&aead::AES_256_GCM, &k).ok()?))
}

/// The additional data: binds the value to one session, "<sub>:<auth_time>".
fn kube_aad(bind: &str) -> aead::Aad<Vec<u8>> {
    aead::Aad::from([KUBE_AAD, bind.as_bytes()].concat())
}

/// KUBE_COOKIE's value for t, bound to bind. None if it would be longer than
/// MAX_COOKIE_VALUE (a sign-in token too large for a cookie).
pub fn seal(secret: &[u8], t: &KubeToken, bind: &str) -> Option<String> {
    let key = kube_key(secret)?;
    let mut nonce = [0u8; aead::NONCE_LEN];
    // The kernel's random source; without it nothing here is safe to run.
    SystemRandom::new().fill(&mut nonce).expect("no randomness from the system");
    let mut buf = serde_json::to_vec(t).ok()?;
    key.seal_in_place_append_tag(aead::Nonce::assume_unique_for_key(nonce), kube_aad(bind), &mut buf).ok()?;
    let value = B64URL.encode([&nonce[..], &buf].concat());
    (value.len() <= MAX_COOKIE_VALUE).then_some(value)
}

/// The KubeToken in value if it was sealed here, under this secret, for this
/// bind, and now is before its exp. None on anything else.
pub fn open(secret: &[u8], value: &str, bind: &str, now: i64) -> Option<KubeToken> {
    if value.len() > MAX_COOKIE_VALUE {
        return None;
    }
    let raw = B64URL.decode(value).ok()?;
    if raw.len() < aead::NONCE_LEN {
        return None;
    }
    let (nonce, sealed) = raw.split_at(aead::NONCE_LEN);
    let nonce = aead::Nonce::try_assume_unique_for_key(nonce).ok()?;
    let mut buf = sealed.to_vec();
    let plain = kube_key(secret)?.open_in_place(nonce, kube_aad(bind), &mut buf).ok()?;
    let t: KubeToken = serde_json::from_slice(plain).ok()?;
    (now < t.exp).then_some(t)
}

#[cfg(test)]
mod tests {
    use super::*;

    const KEY: &[u8] = b"0123456789abcdef0123456789abcdef";

    #[test]
    fn round_trip_and_expiry() {
        let f = Flow { state: "s".into(), nonce: "n".into(), verifier: "v".into(), next: String::new(), expiry: 100 };
        let c = sign(KEY, &f);
        assert_eq!(verify::<Flow>(KEY, &c, 99), Some(f.clone()));
        assert_eq!(verify::<Flow>(KEY, &c, 100), None);
        assert_eq!(verify::<Flow>(b"another key of thirty-two bytes!", &c, 1), None);
        // No next: no "next" key, as Go's omitempty.
        let payload = B64URL.decode(c.split('.').next().unwrap()).unwrap();
        assert_eq!(String::from_utf8(payload).unwrap(), r#"{"state":"s","nonce":"n","verifier":"v","exp":100}"#);
    }

    /// A cookie the Go UI signed (its json.Marshal of a session, keys in its
    /// struct order) verifies here: a rollout signs nobody out.
    #[test]
    fn go_cookies_stay_valid() {
        let go_json = r#"{"sub":"u1","name":"Ada Lovelace","email":"ada@example.test","username":"ada","groups":null,"auth":10,"exp":20}"#;
        let p = B64URL.encode(go_json);
        let tag = hmac::sign(&key(KEY), p.as_bytes());
        let c = format!("{p}.{}", B64URL.encode(tag.as_ref()));
        let s: Session = verify(KEY, &c, 15).expect("a Go cookie was refused");
        assert_eq!(s.name, "Ada Lovelace");
        assert_eq!(s.groups, None);
        assert_eq!(s.auth_time, 10);
        // And ours is the same text.
        let ours = sign(KEY, &s);
        assert_eq!(B64URL.decode(ours.split('.').next().unwrap()).unwrap(), go_json.as_bytes());
    }

    #[test]
    fn broken_cookies_are_refused() {
        for v in ["", "x", "x.y", "e30.", ".e30"] {
            assert_eq!(verify::<Flow>(KEY, v, 0), None, "{v:?}");
        }
    }
    #[test]
    fn cross_cookie_confusion_is_refused() {
        let f = Flow { state: "s".into(), nonce: "n".into(), verifier: "v".into(), next: String::new(), expiry: 100 };
        let s = Session { sub: "u1".into(), username: "ada".into(), auth_time: 10, expiry: 100, ..Default::default() };
        let signed_flow = sign(KEY, &f);
        let signed_sess = sign(KEY, &s);
        assert_eq!(verify::<Session>(KEY, &signed_flow, 50), None, "Flow accepted as Session");
        assert_eq!(verify::<Flow>(KEY, &signed_sess, 50), None, "Session accepted as Flow");

        // Empty required fields are refused even with a valid signature.
        let empty_sub = Session { sub: String::new(), expiry: 100, ..Default::default() };
        assert_eq!(verify::<Session>(KEY, &sign(KEY, &empty_sub), 50), None);
        for bad_flow in [
            Flow { state: String::new(), nonce: "n".into(), verifier: "v".into(), next: String::new(), expiry: 100 },
            Flow { state: "s".into(), nonce: String::new(), verifier: "v".into(), next: String::new(), expiry: 100 },
            Flow { state: "s".into(), nonce: "n".into(), verifier: String::new(), next: String::new(), expiry: 100 },
        ] {
            assert_eq!(verify::<Flow>(KEY, &sign(KEY, &bad_flow), 50), None, "{bad_flow:?}");
        }

        // Unknown fields are refused even under the right key.
        let sign_raw = |k: &hmac::Key, json: &str| {
            let p = B64URL.encode(json);
            let tag = hmac::sign(k, p.as_bytes());
            format!("{p}.{}", B64URL.encode(tag.as_ref()))
        };
        let extra_sess = sign_raw(&key(KEY), r#"{"sub":"u1","exp":100,"state":"s"}"#);
        assert_eq!(verify::<Session>(KEY, &extra_sess, 50), None);
        let extra_flow = sign_raw(&flow_key(KEY), r#"{"state":"s","nonce":"n","verifier":"v","exp":100,"sub":"u1"}"#);
        assert_eq!(verify::<Flow>(KEY, &extra_flow, 50), None);
    }

    const BIND: &str = "u1:1000";

    fn token() -> KubeToken {
        KubeToken { token: "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1MSJ9.c2lnbmF0dXJl".into(), exp: 2000 } // gitleaks:allow
    }

    #[test]
    fn kube_token_round_trip() {
        let t = token();
        let v = seal(KEY, &t, BIND).expect("seal");
        assert!(v.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_'), "not cookie-safe: {v}");
        let raw = B64URL.decode(&v).unwrap();
        assert!(!raw.windows(t.token.len()).any(|w| w == t.token.as_bytes()), "the token shows through");
        assert_eq!(open(KEY, &v, BIND, 1999), Some(t));
    }

    #[test]
    fn kube_token_expires() {
        let v = seal(KEY, &token(), BIND).unwrap();
        assert!(open(KEY, &v, BIND, 1999).is_some());
        assert_eq!(open(KEY, &v, BIND, 2000), None);
        assert_eq!(open(KEY, &v, BIND, 3000), None);
    }

    #[test]
    fn kube_token_refused_with_another_secret_or_session() {
        let v = seal(KEY, &token(), BIND).unwrap();
        assert_eq!(open(b"another key of thirty-two bytes!", &v, BIND, 0), None);
        assert_eq!(open(KEY, &v, "u2:1000", 0), None, "another subject");
        assert_eq!(open(KEY, &v, "u1:1001", 0), None, "another sign-in of the same person");
        assert_eq!(open(KEY, &v, "", 0), None);
    }

    #[test]
    fn kube_token_refused_when_tampered() {
        let v = seal(KEY, &token(), BIND).unwrap();
        let raw = B64URL.decode(&v).unwrap();
        // Every byte: the nonce, the ciphertext and the tag.
        for i in 0..raw.len() {
            let mut bad = raw.clone();
            bad[i] ^= 0x01;
            assert_eq!(open(KEY, &B64URL.encode(&bad), BIND, 0), None, "byte {i} flipped");
        }
        // Cut short, or one byte more.
        assert_eq!(open(KEY, &B64URL.encode(&raw[..raw.len() - 1]), BIND, 0), None);
        assert_eq!(open(KEY, &B64URL.encode([&raw[..], b"x"].concat()), BIND, 0), None);
    }

    #[test]
    fn kube_token_refused_when_not_ours() {
        for v in ["", "!!!", "a.b", "AAAA", "e30", "e30.e30", &"A".repeat(MAX_COOKIE_VALUE + 4)] {
            assert_eq!(open(KEY, v, BIND, 0), None, "{v:?}");
        }
    }

    #[test]
    fn kube_token_seals_differ() {
        let (a, b) = (seal(KEY, &token(), BIND).unwrap(), seal(KEY, &token(), BIND).unwrap());
        assert_ne!(a, b, "two seals share a nonce");
        assert_ne!(B64URL.decode(&a).unwrap()[..aead::NONCE_LEN], B64URL.decode(&b).unwrap()[..aead::NONCE_LEN]);
    }

    #[test]
    fn kube_token_too_large_for_a_cookie() {
        // The value's length: unpadded base64 of the nonce, the JSON and the tag.
        let want = |t: &KubeToken| (4 * (aead::NONCE_LEN + serde_json::to_vec(t).unwrap().len() + 16)).div_ceil(3);
        let (mut sealed, mut refused) = (0, 0);
        for n in 2790..2810 {
            let t = KubeToken { token: "x".repeat(n), exp: 2000 };
            match seal(KEY, &t, BIND) {
                Some(v) => {
                    assert_eq!(v.len(), want(&t));
                    assert!(v.len() <= MAX_COOKIE_VALUE);
                    assert_eq!(open(KEY, &v, BIND, 0), Some(t));
                    sealed += 1;
                }
                None => {
                    assert!(want(&t) > MAX_COOKIE_VALUE, "{n} bytes refused at {}", want(&t));
                    refused += 1;
                }
            }
        }
        assert!(sealed > 0 && refused > 0, "the range misses the limit: {sealed} sealed, {refused} refused");
    }

    /// The cookie key is not the HMAC key: a signed cookie never opens, nor
    /// one sealed under the session secret itself.
    #[test]
    fn kube_key_is_not_the_hmac_key() {
        let t = token();
        let p = B64URL.encode(serde_json::to_vec(&t).unwrap());
        let signed_token = format!("{p}.{}", B64URL.encode(hmac::sign(&key(KEY), p.as_bytes()).as_ref()));
        assert_eq!(open(KEY, &signed_token, BIND, 0), None);
        let sess = Session { sub: "u1".into(), auth_time: 1000, expiry: 2000, ..Default::default() };
        assert_eq!(open(KEY, &sign(KEY, &sess), BIND, 0), None);
        let derived = kube_key_bytes(KEY).unwrap();
        assert_ne!(&derived[..], KEY);
        assert_ne!(kube_key_bytes(b"another key of thirty-two bytes!").unwrap(), derived);
        let seal_with = |k: &[u8]| {
            let key = aead::LessSafeKey::new(aead::UnboundKey::new(&aead::AES_256_GCM, k).unwrap());
            let nonce = [7u8; aead::NONCE_LEN];
            let mut buf = serde_json::to_vec(&t).unwrap();
            key.seal_in_place_append_tag(aead::Nonce::assume_unique_for_key(nonce), kube_aad(BIND), &mut buf).unwrap();
            B64URL.encode([&nonce[..], &buf].concat())
        };
        // The construction is the right one: under the derived key it opens.
        assert_eq!(open(KEY, &seal_with(&derived), BIND, 0), Some(t.clone()));
        assert_eq!(open(KEY, &seal_with(KEY), BIND, 0), None, "the session secret itself is the cookie key");
    }

    #[test]
    fn kube_token_debug_hides_the_token() {
        let t = token();
        let d = format!("{t:?}");
        assert!(!d.contains(&t.token), "{d}");
        assert!(d.contains("2000"), "{d}");
    }
}
