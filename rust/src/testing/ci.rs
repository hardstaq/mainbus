//! Fake Forgejo and Kubernetes API servers for the tests of ci (the
//! spawner): the calls it makes, answered as Forgejo 15.0.12's API v1 and
//! Kubernetes 1.36 do.

use super::{FnHandler, basic_auth, json};
use crate::ci::forgejo::Forgejo;
use crate::ci::kube::Kube;
use crate::client::Client;
use crate::http::{Request, Response};
use crate::testing::tls::TestServer;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex, MutexGuard};

/// The account mainbus-ci in the fakes, its password and its token.
pub const USER: &str = "mainbus-ci";
pub const PASSWORD: &str = "pw";
pub const TOKEN: &str = "0123456789abcdef0123456789abcdef01234567";
/// The organisation that opted in.
pub const ORG: &str = "acme";
const SA_TOKEN: &str = "sa-token";

#[derive(Clone, Debug)]
pub struct FakeRunner {
    pub org: String,
    pub id: i64,
    pub uuid: String,
    pub token: String,
    pub name: String,
    pub description: String,
    pub ephemeral: bool,
}

/// A job attempt in the fake: id, handle, status, runs-on.
pub type FakeJob = (i64, String, String, Vec<String>);

#[derive(Default)]
pub struct ForgejoState {
    pub orgs: Vec<String>,
    /// Organisation to its jobs: (id, handle, status, runs_on).
    pub jobs: BTreeMap<String, Vec<FakeJob>>,
    pub runners: Vec<FakeRunner>,
    next_id: i64,
    pub admin: bool,
    /// Every Authorization header of a token call.
    pub auth: Vec<String>,
    pub tokens_made: Vec<(String, Vec<&'static str>)>,
    pub tokens_deleted: Vec<String>,
    /// Calls about this organisation fail with 500.
    pub failing_org: String,
    /// Organisations the account is a member of outside their Owners team:
    /// listed by /user/orgs, 403 on every runner call.
    pub member_only: Vec<String>,
}

pub struct FakeForgejo {
    server: TestServer,
    state: Arc<Mutex<ForgejoState>>,
}

impl FakeForgejo {
    pub fn new() -> FakeForgejo {
        let state =
            Arc::new(Mutex::new(ForgejoState { orgs: vec![ORG.to_string()], next_id: 100, ..Default::default() }));
        let st = state.clone();
        let server = TestServer::start(true, Arc::new(FnHandler(move |r: &Request| forgejo(&st, r))));
        FakeForgejo { server, state }
    }

    pub fn url(&self) -> String {
        self.server.url.clone()
    }

    pub fn client(&self) -> Client {
        self.server.client()
    }

    pub fn forgejo(&self) -> Forgejo {
        Forgejo { url: self.url(), token: TOKEN.to_string(), http: self.client() }
    }

    pub fn state(&self) -> MutexGuard<'_, ForgejoState> {
        self.state.lock().unwrap()
    }

    pub fn add_org(&self, org: &str) {
        self.state().orgs.push(org.to_string());
    }

    pub fn add_member_only(&self, org: &str) {
        self.state().member_only.push(org.to_string());
    }

    pub fn remove_org(&self, org: &str) {
        self.state().orgs.retain(|o| o != org);
    }

    pub fn add_job(&self, org: &str, id: i64, handle: &str, status: &str, runs_on: &[&str]) {
        self.state().jobs.entry(org.to_string()).or_default().push((
            id,
            handle.to_string(),
            status.to_string(),
            runs_on.iter().map(|s| s.to_string()).collect(),
        ));
    }

    pub fn set_status(&self, org: &str, id: i64, status: &str) {
        for j in self.state().jobs.entry(org.to_string()).or_default().iter_mut() {
            if j.0 == id {
                j.2 = status.to_string();
            }
        }
    }

    pub fn runner(&self, id: i64) -> Option<FakeRunner> {
        self.state().runners.iter().find(|r| r.id == id).cloned()
    }
}

fn forgejo(state: &Mutex<ForgejoState>, r: &Request) -> Response {
    let mut s = state.lock().unwrap();
    let tokens = format!("/api/v1/users/{USER}/tokens");
    if let Some(rest) = r.path.strip_prefix(&tokens) {
        match basic_auth(r) {
            Some((u, p)) if u == USER && p == PASSWORD => {}
            _ => return Response::text(401, r#"{"message":"unauthorized"}"#),
        }
        if r.method == "DELETE" {
            let name = rest.trim_start_matches('/').to_string();
            s.tokens_deleted.push(name);
            return Response::new(204);
        }
        if r.method == "POST" && rest.is_empty() {
            let b: Value = serde_json::from_slice(&r.body).unwrap_or_default();
            let scopes: Vec<&'static str> = b["scopes"]
                .as_array()
                .unwrap_or(&vec![])
                .iter()
                .map(|v| match v.as_str().unwrap_or("") {
                    "write:organization" => "write:organization",
                    "read:user" => "read:user",
                    _ => "other",
                })
                .collect();
            s.tokens_made.push((b["name"].as_str().unwrap_or("").to_string(), scopes));
            return json(201, &json!({"id": 1, "name": b["name"], "sha1": TOKEN, "token_last_eight": "01234567"}));
        }
        return Response::text(405, "method");
    }
    let auth = r.header("Authorization").to_string();
    s.auth.push(auth.clone());
    if auth != format!("token {TOKEN}") {
        return Response::text(401, r#"{"message":"token is required"}"#);
    }
    if r.method == "GET" && r.path == "/api/v1/user" {
        return json(200, &json!({"id": 9, "login": USER, "is_admin": s.admin}));
    }
    if r.method == "GET" && r.path == "/api/v1/user/orgs" {
        let page: usize = r.query_value("page").parse().unwrap_or(1);
        let orgs: Vec<Value> = if page == 1 {
            s.orgs.iter().chain(&s.member_only).map(|o| json!({"id": 1, "username": o})).collect()
        } else {
            vec![]
        };
        return json(200, &Value::Array(orgs));
    }
    let Some(rest) = r.path.strip_prefix("/api/v1/orgs/") else {
        return Response::text(404, "404 page not found");
    };
    let (org, rest) = rest.split_once('/').unwrap_or((rest, ""));
    let org = org.to_string();
    if org == s.failing_org {
        return Response::text(500, r#"{"message":"boom"}"#);
    }
    if !s.orgs.contains(&org) {
        return Response::text(403, r#"{"message":"Must be an organization owner"}"#);
    }
    match (r.method.as_str(), rest) {
        ("GET", "actions/runners/jobs") => {
            let labels: Vec<String> = r.query_value("labels").split(',').map(str::to_string).collect();
            let jobs: Vec<Value> = s
                .jobs
                .get(&org)
                .cloned()
                .unwrap_or_default()
                .into_iter()
                .filter(|(_, _, st, on)| (st == "waiting" || st == "running") && on.iter().all(|l| labels.contains(l)))
                .map(|(id, h, st, on)| json!({"id": id, "handle": h, "status": st, "runs_on": on, "attempt": 1}))
                .collect();
            // Forgejo answers null for none.
            if jobs.is_empty() { json(200, &Value::Null) } else { json(200, &Value::Array(jobs)) }
        }
        ("POST", "actions/runners") => {
            let b: Value = serde_json::from_slice(&r.body).unwrap_or_default();
            s.next_id += 1;
            let id = s.next_id;
            let fr = FakeRunner {
                org: org.clone(),
                id,
                uuid: format!("00000000-0000-4000-8000-{id:012}"),
                token: format!("runner-token-{id}"),
                name: b["name"].as_str().unwrap_or("").to_string(),
                description: b["description"].as_str().unwrap_or("").to_string(),
                ephemeral: b["ephemeral"].as_bool().unwrap_or(false),
            };
            s.runners.push(fr.clone());
            json(201, &json!({"id": id, "uuid": fr.uuid, "token": fr.token}))
        }
        ("GET", "actions/runners") => {
            let page: usize = r.query_value("page").parse().unwrap_or(1);
            let rs: Vec<Value> = if page == 1 {
                s.runners
                    .iter()
                    .filter(|x| x.org == org)
                    .map(
                        |x| json!({"id": x.id, "name": x.name, "description": x.description, "ephemeral": x.ephemeral}),
                    )
                    .collect()
            } else {
                vec![]
            };
            json(200, &Value::Array(rs))
        }
        ("DELETE", p) if p.starts_with("actions/runners/") => {
            let id: i64 = p.trim_start_matches("actions/runners/").parse().unwrap_or(-1);
            let before = s.runners.len();
            s.runners.retain(|x| !(x.org == org && x.id == id));
            if s.runners.len() < before {
                Response::new(204)
            } else {
                Response::text(404, r#"{"message":"not found"}"#)
            }
        }
        _ => Response::text(404, "404 page not found"),
    }
}

#[derive(Default)]
pub struct KubeState {
    pub jobs: BTreeMap<String, Value>,
    pub secrets: BTreeMap<String, Value>,
    refuse_secrets: bool,
    refuse_jobs: bool,
    /// Store the Job, then answer 500, as a timeout after the API server
    /// created it looks to the client.
    lose_job_answers: bool,
    next_uid: u64,
}

/// The namespace mainbus-ci of a Kubernetes API, over TLS.
pub struct FakeKube {
    server: TestServer,
    state: Arc<Mutex<KubeState>>,
    token_file: String,
}

impl FakeKube {
    pub fn new() -> FakeKube {
        let state = Arc::new(Mutex::new(KubeState::default()));
        let st = state.clone();
        let server = TestServer::start(true, Arc::new(FnHandler(move |r: &Request| kube(&st, r))));
        let dir = std::env::temp_dir().join(format!(
            "mainbus-ci-kube-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let token_file = dir.join("token").to_string_lossy().into_owned();
        std::fs::write(&token_file, format!("{SA_TOKEN}\n")).unwrap();
        FakeKube { server, state, token_file }
    }

    pub fn kube(&self) -> Kube {
        Kube {
            url: self.server.url.clone(),
            token_file: self.token_file.clone(),
            namespace: "mainbus-ci".into(),
            http: self.server.client(),
        }
    }

    pub fn jobs(&self) -> BTreeMap<String, Value> {
        self.state.lock().unwrap().jobs.clone()
    }

    pub fn secret(&self, name: &str) -> Option<Value> {
        self.state.lock().unwrap().secrets.get(name).cloned()
    }

    pub fn secrets(&self) -> Vec<String> {
        self.state.lock().unwrap().secrets.keys().cloned().collect()
    }

    /// Gives the Job a condition Complete or Failed.
    pub fn finish(&self, name: &str, condition: &str) {
        if let Some(j) = self.state.lock().unwrap().jobs.get_mut(name) {
            j["status"] = json!({"conditions": [{"type": condition, "status": "True"}]});
        }
    }

    pub fn refuse_secrets(&self) {
        self.state.lock().unwrap().refuse_secrets = true;
    }

    pub fn refuse_jobs(&self) {
        self.state.lock().unwrap().refuse_jobs = true;
    }

    pub fn lose_job_answers(&self) {
        self.state.lock().unwrap().lose_job_answers = true;
    }

    /// Deletes the Job as the TTL controller does, and the Secrets it owns.
    pub fn expire(&self, name: &str) {
        let mut s = self.state.lock().unwrap();
        s.jobs.remove(name);
        s.secrets.retain(|_, v| v["metadata"]["ownerReferences"][0]["name"].as_str() != Some(name));
    }
}

fn matches(obj: &Value, selector: &str) -> bool {
    selector.split(',').filter(|p| !p.is_empty()).all(|p| {
        let (k, v) = p.split_once('=').unwrap_or((p, ""));
        obj["metadata"]["labels"][k].as_str() == Some(v)
    })
}

fn kube(state: &Mutex<KubeState>, r: &Request) -> Response {
    let mut s = state.lock().unwrap();
    if r.header("Authorization") != format!("Bearer {SA_TOKEN}") {
        return Response::text(401, "Unauthorized");
    }
    const JOBS: &str = "/apis/batch/v1/namespaces/mainbus-ci/jobs";
    const SECRETS: &str = "/api/v1/namespaces/mainbus-ci/secrets";
    let forbidden = |what: &str| json(403, &json!({"kind": "Status", "reason": "Forbidden", "message": what}));
    match (r.method.as_str(), r.path.as_str()) {
        ("GET", JOBS) => {
            let sel = r.query_value("labelSelector");
            let items: Vec<Value> = s.jobs.values().filter(|j| matches(j, &sel)).cloned().collect();
            json(200, &json!({"kind": "JobList", "items": items, "metadata": {}}))
        }
        ("POST", JOBS) => {
            if s.refuse_jobs {
                return forbidden("jobs.batch is forbidden");
            }
            let mut j: Value = serde_json::from_slice(&r.body).unwrap_or_default();
            let name = j["metadata"]["name"].as_str().unwrap_or("").to_string();
            if s.jobs.contains_key(&name) {
                return json(409, &json!({"kind": "Status", "reason": "AlreadyExists"}));
            }
            s.next_uid += 1;
            j["metadata"]["uid"] = json!(format!("uid-{}", s.next_uid));
            s.jobs.insert(name, j.clone());
            if s.lose_job_answers {
                return Response::text(500, "lost");
            }
            json(201, &j)
        }
        ("POST", SECRETS) => {
            if s.refuse_secrets {
                return forbidden("secrets is forbidden");
            }
            let sec: Value = serde_json::from_slice(&r.body).unwrap_or_default();
            let name = sec["metadata"]["name"].as_str().unwrap_or("").to_string();
            s.secrets.insert(name, sec.clone());
            json(201, &sec)
        }
        ("GET", p) if p.starts_with(SECRETS) => forbidden("the spawner never reads a Secret"),
        ("DELETE", p) if p.starts_with(&format!("{JOBS}/")) => {
            let name = p[JOBS.len() + 1..].to_string();
            if r.query_value("propagationPolicy") != "Background" {
                return Response::text(400, "propagationPolicy");
            }
            match s.jobs.remove(&name) {
                Some(_) => {
                    // The garbage collector: the Secrets the Job owns.
                    s.secrets.retain(|_, v| v["metadata"]["ownerReferences"][0]["name"].as_str() != Some(&name));
                    json(200, &json!({"kind": "Status", "status": "Success"}))
                }
                None => json(404, &json!({"kind": "Status", "reason": "NotFound"})),
            }
        }
        _ => Response::text(405, "method"),
    }
}
