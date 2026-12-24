//! Fake Forgejo and Kubernetes API servers for the tests of customer and
//! ui: the few calls the UI makes, answered as Forgejo 15's API v1 and
//! kustomize-controller (Flux 2.9) do.

use super::{FnHandler, basic_auth, json};
use crate::client::Client;
use crate::customer::Kube;
use crate::http::{Request, Response};
use crate::testing::tls::TestServer;
use base64::Engine;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex, MutexGuard};

/// Forgejo's machine account in the fakes.
pub const USER: &str = "mainbus-ui";
pub const PASSWORD: &str = "pw";
const REPO: &str = "/api/v1/repos/mainbus-operator/customer-objects";

pub struct ForgejoState {
    /// Path to content.
    pub files: BTreeMap<String, String>,
    pub head: String,
    /// Every POST .../contents accepted, as sent.
    pub commits: Vec<Value>,
    /// Every call fails with 503.
    pub down: bool,
}

/// The repository mainbus-operator/customer-objects on master, served over
/// plain HTTP as the in-cluster Service does.
pub struct Forgejo {
    server: TestServer,
    state: Arc<Mutex<ForgejoState>>,
}

impl Forgejo {
    /// The README files and two namespaces, c-example and c-shop.
    pub fn new() -> Forgejo {
        let files = [
            "README.md",
            "namespaces/README.md",
            "namespaces/c-example/namespace.yaml",
            "namespaces/c-example/quota.yaml",
            "namespaces/c-shop/namespace.yaml",
            "namespaces/not-a-customer/notes.yaml",
        ]
        .iter()
        .map(|p| (p.to_string(), "x".to_string()))
        .collect();
        let state =
            Arc::new(Mutex::new(ForgejoState { files, head: "a".repeat(40), commits: Vec::new(), down: false }));
        let st = state.clone();
        let server = TestServer::start(false, Arc::new(FnHandler(move |r: &Request| forgejo(&st, r))));
        Forgejo { server, state }
    }

    pub fn url(&self) -> String {
        self.server.url.clone()
    }

    pub fn client(&self) -> Client {
        self.server.client()
    }

    pub fn state(&self) -> MutexGuard<'_, ForgejoState> {
        self.state.lock().unwrap()
    }
}

fn forgejo(state: &Mutex<ForgejoState>, r: &Request) -> Response {
    let mut s = state.lock().unwrap();
    if s.down {
        return Response::text(503, "down");
    }
    match basic_auth(r) {
        Some((u, p)) if u == USER && p == PASSWORD => {}
        _ => return Response::text(401, r#"{"message":"unauthorized"}"#),
    }
    if r.method == "GET" && r.path == format!("{REPO}/branches/master") {
        return json(200, &json!({"name": "master", "commit": {"id": s.head}}));
    }
    if r.method == "POST" && r.path == format!("{REPO}/contents") {
        return commit(&mut s, r);
    }
    if let Some(p) = r.path.strip_prefix(&format!("{REPO}/contents/"))
        && r.method == "GET"
    {
        return contents(&s, r, p);
    }
    Response::text(404, "404 page not found")
}

fn contents(s: &ForgejoState, r: &Request, p: &str) -> Response {
    if r.query_value("ref") != "master" {
        return Response::text(400, "ref");
    }
    let p = p.trim_end_matches('/');
    if s.files.contains_key(p) {
        let name = p.rsplit('/').next().unwrap_or(p);
        return json(200, &json!({"name": name, "path": p, "type": "file"}));
    }
    let mut seen = BTreeSet::new();
    let mut entries = Vec::new();
    for fp in s.files.keys() {
        let Some(rest) = fp.strip_prefix(&format!("{p}/")) else {
            continue;
        };
        let (name, is_dir) = match rest.split_once('/') {
            Some((n, _)) => (n, true),
            None => (rest, false),
        };
        if !seen.insert(name.to_string()) {
            continue;
        }
        let kind = if is_dir { "dir" } else { "file" };
        entries.push(json!({"name": name, "path": format!("{p}/{name}"), "type": kind}));
    }
    if entries.is_empty() {
        return Response::text(404, r#"{"message":"GetContentsOrList"}"#);
    }
    json(200, &Value::Array(entries))
}

fn commit(s: &mut ForgejoState, r: &Request) -> Response {
    let Ok(c) = serde_json::from_slice::<Value>(&r.body) else {
        return Response::text(400, "bad body");
    };
    // Only master exists: a write to main is refused as Forgejo refuses a missing branch.
    if c["branch"] != "master" {
        return Response::text(404, r#"{"message":"branch does not exist"}"#);
    }
    let files = c["files"].as_array().cloned().unwrap_or_default();
    for f in &files {
        if f["operation"] == "create" && s.files.contains_key(f["path"].as_str().unwrap_or("")) {
            return Response::text(422, r#"{"message":"repository file already exists"}"#);
        }
    }
    for f in &files {
        let content =
            base64::engine::general_purpose::STANDARD.decode(f["content"].as_str().unwrap_or("")).unwrap_or_default();
        s.files.insert(f["path"].as_str().unwrap_or("").to_string(), String::from_utf8_lossy(&content).into_owned());
    }
    s.commits.push(c);
    s.head = "0123456789abcdef0123456789abcdef01234567".to_string();
    json(201, &json!({"commit": {"sha": s.head}}))
}

/// The one object the UI reads.
pub const KUSTOMIZATION_PATH: &str =
    "/apis/kustomize.toolkit.fluxcd.io/v1/namespaces/flux-system/kustomizations/customer-objects";

/// A trimmed customer-objects as kustomize-controller reports it: not Ready
/// (a refusal by the policy), applied at aaaa..., with c-example and c-shop
/// in its inventory.
pub const KUSTOMIZATION: &str = r#"{"apiVersion":"kustomize.toolkit.fluxcd.io/v1","kind":"Kustomization",
"metadata":{"name":"customer-objects","namespace":"flux-system"},
"status":{"conditions":[
 {"type":"Reconciling","status":"False","reason":"x","message":"y"},
 {"type":"Ready","status":"False","reason":"ReconciliationFailed",
  "message":"Namespace/c-mainbus-x dry-run failed: ValidatingAdmissionPolicy 'mainbus-customer-namespace' denied request"}],
 "lastAppliedRevision":"master@sha1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
 "lastAttemptedRevision":"master@sha1:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
 "inventory":{"entries":[
  {"id":"_c-example__Namespace","v":"v1"},
  {"id":"c-example_customer-quota__ResourceQuota","v":"v1"},
  {"id":"c-example_customer-admins_rbac.authorization.k8s.io_RoleBinding","v":"v1"},
  {"id":"_c-shop__Namespace","v":"v1"}]}}}"#;

/// The API server, over TLS: it answers KUSTOMIZATION_PATH and refuses
/// everything else, as the UI's Role does. It records the bearer token of
/// each request.
pub struct FakeKube {
    server: TestServer,
    body: Arc<Mutex<String>>,
    tokens: Arc<Mutex<Vec<String>>>,
    token_file: String,
}

impl FakeKube {
    pub fn new() -> FakeKube {
        let tokens = Arc::new(Mutex::new(Vec::new()));
        let t = tokens.clone();
        let body = Arc::new(Mutex::new(KUSTOMIZATION.to_string()));
        let b = body.clone();
        let server = TestServer::start(
            true,
            Arc::new(FnHandler(move |r: &Request| {
                let token = r.header("Authorization").strip_prefix("Bearer ").unwrap_or("").to_string();
                t.lock().unwrap().push(token);
                if r.method != "GET" || r.path != KUSTOMIZATION_PATH {
                    return Response::text(403, r#"{"kind":"Status","code":403,"message":"forbidden"}"#);
                }
                let mut resp = Response::new(200);
                resp.set("Content-Type", "application/json");
                resp.body = b.lock().unwrap().as_bytes().to_vec();
                resp
            })),
        );
        static N: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "mainbus-kube-{}-{}",
            std::process::id(),
            N.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let token_file = dir.join("token");
        std::fs::write(&token_file, "token-1\n").unwrap();
        FakeKube { server, body, tokens, token_file: token_file.display().to_string() }
    }

    /// A client of this server, as the UI makes it.
    pub fn kube(&self) -> Kube {
        Kube::new(&self.server.url, &self.token_file, self.server.client())
    }

    /// What the Kustomization reports from now on (KUSTOMIZATION by default).
    pub fn set_kustomization(&self, json: &str) {
        *self.body.lock().unwrap() = json.to_string();
    }

    pub fn tokens(&self) -> Vec<String> {
        self.tokens.lock().unwrap().clone()
    }
}

impl Drop for FakeKube {
    fn drop(&mut self) {
        if let Some(dir) = std::path::Path::new(&self.token_file).parent() {
            let _ = std::fs::remove_dir_all(dir);
        }
    }
}

/// customer-objects while Flux is working on the commit the fake Forgejo
/// has after a create (0123456...): not Ready yet, still at aaaa..., and
/// c-web not in its inventory.
pub const KUSTOMIZATION_PENDING: &str = r#"{"status":{"conditions":[
 {"type":"Ready","status":"Unknown","reason":"Progressing","message":"Reconciliation in progress"}],
 "lastAppliedRevision":"master@sha1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
 "inventory":{"entries":[{"id":"_c-example__Namespace","v":"v1"},{"id":"_c-shop__Namespace","v":"v1"}]}}}"#;

/// customer-objects once Flux applied the commit of a create (0123456...,
/// c-web in its inventory).
pub const KUSTOMIZATION_APPLIED: &str = r#"{"status":{"conditions":[
 {"type":"Ready","status":"True","reason":"ReconciliationSucceeded","message":"Applied revision"}],
 "lastAppliedRevision":"master@sha1:0123456789abcdef0123456789abcdef01234567",
 "inventory":{"entries":[{"id":"_c-example__Namespace","v":"v1"},{"id":"_c-shop__Namespace","v":"v1"},
  {"id":"_c-web__Namespace","v":"v1"}]}}}"#;
