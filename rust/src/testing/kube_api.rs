//! A fake Kubernetes API server for the backups library and pages, over
//! TLS like the real one: objects in memory by collection path, RBAC as
//! per-token rules, admission refusals worded as a ValidatingAdmissionPolicy
//! words them, dry runs that store nothing, and a record of every request
//! with the token it carried.
//!
//! What it answers, as Kubernetes 1.36 does: GET of an object or a
//! collection (labelSelector, limit, continue), POST of an object to its
//! collection (dryRun, 409 on a taken name), SelfSubjectAccessReview and
//! SelfSubjectReview. 401 for a token it does not know, 403 for a verb the
//! token's rules do not allow, 405 for any other method. A Secret is
//! answered with its data only when the Accept header does not ask for
//! PartialObjectMetadata, and the fake remembers whether it ever did.

use super::{FnHandler, json};
use crate::backups::Api;
use crate::http::{Request, Response};
use crate::testing::tls::TestServer;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};

/// The signed-in person's token in the fakes (an authentik ID token in
/// real life), and the UI's ServiceAccount token. Fakes, nothing else.
pub const PERSON: &str = "person-token-1";
pub const SA_TOKEN: &str = "sa-token-1";
/// The fixtures' now: 2026-12-09T10:20:00Z.
pub const NOW: i64 = 1_796_811_600;

/// One request as the fake saw it.
#[derive(Clone, Debug, Default)]
pub struct Seen {
    pub method: String,
    pub path: String,
    pub query: String,
    /// The bearer token, "" without one.
    pub token: String,
    pub accept: String,
    pub body: String,
}

struct Rule {
    token: String,
    /// "": every namespace and the cluster scope (a ClusterRoleBinding).
    ns: String,
    verb: String,
    group: String,
    resource: String,
}

struct User {
    username: String,
    groups: Vec<String>,
    /// The extra mainbus.hardstaq.com/username, if any.
    display: String,
}

#[derive(Default)]
struct State {
    /// Collection path to name to object.
    objects: BTreeMap<String, BTreeMap<String, Value>>,
    rules: Vec<Rule>,
    users: BTreeMap<String, User>,
    /// Kind to the policy's message.
    refusals: BTreeMap<String, String>,
    seen: Vec<Seen>,
    page_size: usize,
    secret_data_sent: bool,
    uid: u64,
}

pub struct FakeApi {
    server: TestServer,
    state: Arc<Mutex<State>>,
    token_file: String,
}

impl FakeApi {
    /// An empty cluster that knows two tokens, PERSON (oidc:3c1e6a0f,
    /// customer-admins, shown as ada) and SA_TOKEN (the UI's
    /// ServiceAccount), and allows them nothing yet.
    pub fn new() -> FakeApi {
        let mut st = State { page_size: 500, ..Default::default() };
        st.users.insert(
            PERSON.to_string(),
            User {
                username: "oidc:3c1e6a0f".to_string(),
                groups: vec!["oidc:customer-admins".to_string(), "system:authenticated".to_string()],
                display: "ada".to_string(),
            },
        );
        st.users.insert(
            SA_TOKEN.to_string(),
            User {
                username: "system:serviceaccount:mainbus-ui:mainbus-ui".to_string(),
                groups: vec![
                    "system:serviceaccounts".to_string(),
                    "system:serviceaccounts:mainbus-ui".to_string(),
                    "system:authenticated".to_string(),
                ],
                display: String::new(),
            },
        );
        let state = Arc::new(Mutex::new(st));
        let s = state.clone();
        let server = TestServer::start(true, Arc::new(FnHandler(move |r: &Request| serve(&s, r))));
        static N: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "mainbus-kube-api-{}-{}",
            std::process::id(),
            N.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let token_file = dir.join("token");
        std::fs::write(&token_file, format!("{SA_TOKEN}\n")).unwrap();
        FakeApi { server, state, token_file: token_file.display().to_string() }
    }

    /// A client of this server, trusting its certificate only.
    pub fn api(&self) -> Api {
        Api { url: self.server.url.clone(), http: self.server.client() }
    }

    /// The ServiceAccount's token file (SA_TOKEN until a test rewrites it).
    pub fn sa_token_file(&self) -> String {
        self.token_file.clone()
    }

    /// Stores obj in a collection (/api/v1/namespaces/c-shop/secrets), by
    /// its name, replacing one of that name.
    pub fn put(&self, collection: &str, obj: Value) {
        let name = obj["metadata"]["name"].as_str().unwrap_or("").to_string();
        self.state.lock().unwrap().objects.entry(collection.to_string()).or_default().insert(name, obj);
    }

    /// One stored object.
    pub fn get(&self, collection: &str, name: &str) -> Option<Value> {
        self.state.lock().unwrap().objects.get(collection)?.get(name).cloned()
    }

    /// The names stored in a collection, sorted.
    pub fn list_names(&self, collection: &str) -> Vec<String> {
        self.state.lock().unwrap().objects.get(collection).map(|m| m.keys().cloned().collect()).unwrap_or_default()
    }

    /// Lets token do verb on group/resource in ns ("" for every namespace
    /// and the cluster scope).
    pub fn allow(&self, token: &str, ns: &str, verb: &str, group: &str, resource: &str) {
        self.state.lock().unwrap().rules.push(Rule {
            token: token.to_string(),
            ns: ns.to_string(),
            verb: verb.to_string(),
            group: group.to_string(),
            resource: resource.to_string(),
        });
    }

    /// What Kubernetes' admin and edit give in a customer namespace once
    /// ADR-0045 aggregated its roles into them, for the kinds the backups pages
    /// touch: claims and Secrets, the quota to read, VolumeSnapshots, and
    /// CloudNativePG's and Barman Cloud's kinds.
    pub fn allow_editor(&self, token: &str, ns: &str) {
        const WRITE: [&str; 8] = ["get", "list", "watch", "create", "update", "patch", "delete", "deletecollection"];
        let kinds: [(&str, &str); 9] = [
            ("", "persistentvolumeclaims"),
            ("", "secrets"),
            ("snapshot.storage.k8s.io", "volumesnapshots"),
            ("postgresql.cnpg.io", "clusters"),
            ("postgresql.cnpg.io", "backups"),
            ("postgresql.cnpg.io", "scheduledbackups"),
            ("postgresql.cnpg.io", "poolers"),
            ("postgresql.cnpg.io", "databases"),
            ("barmancloud.cnpg.io", "objectstores"),
        ];
        for (group, resource) in kinds {
            for verb in WRITE {
                self.allow(token, ns, verb, group, resource);
            }
        }
        for verb in ["get", "list", "watch"] {
            self.allow(token, ns, verb, "", "resourcequotas");
        }
    }

    /// platform/mainbus-ui/rbac.yaml's Role for the UI's ServiceAccount: get and list on
    /// Longhorn's volumes and backups in longhorn-system.
    pub fn allow_longhorn_reader(&self) {
        for resource in ["volumes", "backups"] {
            for verb in ["get", "list"] {
                self.allow(SA_TOKEN, "longhorn-system", verb, "longhorn.io", resource);
            }
        }
    }

    /// A token the fake knows, as username and groups (no extra username).
    pub fn user(&self, token: &str, username: &str, groups: &[&str]) {
        self.state.lock().unwrap().users.insert(
            token.to_string(),
            User {
                username: username.to_string(),
                groups: groups.iter().map(|g| g.to_string()).collect(),
                display: String::new(),
            },
        );
    }

    /// Every create of kind is refused from now on, dry runs included, as
    /// the admission policy for that kind refuses (422).
    pub fn refuse(&self, kind: &str, message: &str) {
        self.state.lock().unwrap().refusals.insert(kind.to_string(), message.to_string());
    }

    /// Lists answer this many objects per page (500 otherwise).
    pub fn set_page_size(&self, n: usize) {
        self.state.lock().unwrap().page_size = n.max(1);
    }

    /// Whether a Secret's data ever left the fake.
    pub fn secret_data_sent(&self) -> bool {
        self.state.lock().unwrap().secret_data_sent
    }

    pub fn requests(&self) -> Vec<Seen> {
        self.state.lock().unwrap().seen.clone()
    }

    /// The customer namespaces c-shop and c-other and c-shop's backups at
    /// NOW; PERSON may list namespaces and is an editor in c-shop only.
    /// The ServiceAccount may read nothing until allow_longhorn_reader.
    pub fn seed_shop(&self) {
        self.allow(PERSON, "", "list", "", "namespaces");
        self.allow(PERSON, "", "get", "", "namespaces");
        self.allow_editor(PERSON, "c-shop");
        let customer = json!({"mainbus.hardstaq.com/layer": "customer"});
        for ns in ["c-shop", "c-other"] {
            self.put("/api/v1/namespaces", json!({"metadata": {"name": ns, "labels": customer}}));
        }
        self.put("/api/v1/namespaces", json!({"metadata": {"name": "kube-system"}}));
        self.put("/api/v1/namespaces", json!({"metadata": {"name": "longhorn-system"}}));

        let pvcs = "/api/v1/namespaces/c-shop/persistentvolumeclaims";
        self.put(pvcs, claim("c-shop", "data", "longhorn", "10Gi", "pvc-1"));
        self.put(pvcs, claim("c-shop", "db", "longhorn-nobackup", "4Gi", "pvc-2"));
        // c-other's claim of the same name, on its own volume.
        self.put(
            "/api/v1/namespaces/c-other/persistentvolumeclaims",
            claim("c-other", "data", "longhorn", "5Gi", "pvc-9"),
        );

        self.put(
            "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots",
            json!({
                "apiVersion": "snapshot.storage.k8s.io/v1", "kind": "VolumeSnapshot",
                "metadata": {"name": "data-before-upgrade", "namespace": "c-shop",
                             "creationTimestamp": "2026-12-08T18:00:00Z"},
                "spec": {"volumeSnapshotClassName": "longhorn-offsite", "source": {"persistentVolumeClaimName": "data"}},
                "status": {"readyToUse": true, "restoreSize": "10Gi", "creationTime": "2026-12-08T18:00:00Z",
                           "boundVolumeSnapshotContentName": "snapcontent-1"}
            }),
        );

        let mut cluster = crate::backups::objects::database("c-shop", "shop-db", 2, 4);
        cluster["metadata"]["creationTimestamp"] = json!("2026-12-01T12:00:00Z");
        cluster["status"] = json!({
            "instances": 2, "readyInstances": 2, "phase": "Cluster in healthy state", "image": SHOP_DB_IMAGE,
            "conditions": [
                {"type": "ContinuousArchiving", "status": "True", "reason": "ContinuousArchivingSuccess",
                 "message": "", "lastTransitionTime": "2026-12-01T12:05:00Z"},
                {"type": "Ready", "status": "True", "reason": "ClusterIsReady", "message": "Cluster is Ready",
                 "lastTransitionTime": "2026-12-01T12:06:00Z"}
            ]
        });
        self.put("/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters", cluster);
        let backups = "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/backups";
        self.put(
            backups,
            cnpg_backup("shop-db-daily-20261208003000", "failed", "2026-12-08T00:30:00Z", "2026-12-08T00:30:20Z"),
        );
        self.put(
            backups,
            cnpg_backup("shop-db-daily-20261209003000", "completed", "2026-12-09T00:30:00Z", "2026-12-09T00:31:00Z"),
        );
        self.put(
            "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/scheduledbackups",
            crate::backups::objects::daily_backup("c-shop", "shop-db"),
        );
        let mut store = crate::backups::objects::object_store("c-shop", 7);
        store["status"] = json!({"serverRecoveryWindow": {
            "shop-db": {"firstRecoverabilityPoint": "2026-12-02T00:31:00Z",
                        "lastSuccessfulBackupTime": "2026-12-09T00:31:00Z"},
            "old-db": {"firstRecoverabilityPoint": "2026-11-25T00:30:00Z",
                       "lastSuccessfulBackupTime": "2026-12-01T00:30:00Z"}
        }});
        self.put("/apis/barmancloud.cnpg.io/v1/namespaces/c-shop/objectstores", store);

        self.put(
            "/api/v1/namespaces/c-shop/resourcequotas",
            json!({
                "apiVersion": "v1", "kind": "ResourceQuota",
                "metadata": {"name": "customer-quota", "namespace": "c-shop"},
                "spec": {"hard": {"requests.storage": "50Gi", "requests.cpu": "2", "requests.memory": "8Gi",
                                  "limits.memory": "16Gi", "pods": "20"}},
                "status": {
                    "hard": {"requests.storage": "50Gi", "requests.cpu": "2", "requests.memory": "8Gi",
                             "limits.memory": "16Gi", "pods": "20",
                             "count/volumesnapshots.snapshot.storage.k8s.io": "10"},
                    "used": {"requests.storage": "14Gi", "requests.cpu": "220m", "requests.memory": "1152Mi",
                             "limits.memory": "1536Mi", "pods": "2",
                             "count/volumesnapshots.snapshot.storage.k8s.io": "1"}
                }
            }),
        );
        // The backup key: fake values, base64 of "fake-access-key-id" and
        // "fake-access-secret".
        self.put(
            "/api/v1/namespaces/c-shop/secrets",
            json!({
                "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": {"name": "db-backup", "namespace": "c-shop"},
                "data": {"ACCESS_KEY_ID": "ZmFrZS1hY2Nlc3Mta2V5LWlk", "ACCESS_SECRET_KEY": "ZmFrZS1hY2Nlc3Mtc2VjcmV0"} // gitleaks:allow
            }),
        );

        let volumes = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system/volumes";
        self.put(volumes, longhorn_volume("pvc-1", "c-shop", "data", "2026-12-09T09:00:00Z"));
        self.put(volumes, longhorn_volume("pvc-9", "c-other", "data", "2026-12-09T10:00:00Z"));
        let lh_backups = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system/backups";
        let daily = json!({"RecurringJob": "backup-daily", "mainbus.hardstaq.com/backup": "daily"});
        self.put(lh_backups, longhorn_backup("backup-0", "pvc-1", "2026-12-08T02:03:00Z", "1073741824", &daily));
        self.put(lh_backups, longhorn_backup("backup-a", "pvc-1", "2026-12-09T02:03:00Z", "1288490188", &daily));
        // A snapshot's backup (CSI): newer, but no nightly one.
        let csi = json!({"longhorn.io/volume-access-mode": "rwo"});
        self.put(lh_backups, longhorn_backup("backup-b", "pvc-1", "2026-12-09T09:00:00Z", "1300000000", &csi));
        // c-other's newest nightly backup: never c-shop's.
        self.put(lh_backups, longhorn_backup("backup-x", "pvc-9", "2026-12-09T10:00:00Z", "999", &daily));
    }
}

impl Drop for FakeApi {
    fn drop(&mut self) {
        if let Some(dir) = std::path::Path::new(&self.token_file).parent() {
            let _ = std::fs::remove_dir_all(dir);
        }
    }
}

fn claim(ns: &str, name: &str, class: &str, size: &str, volume: &str) -> Value {
    json!({
        "apiVersion": "v1", "kind": "PersistentVolumeClaim",
        "metadata": {"name": name, "namespace": ns, "creationTimestamp": "2026-11-20T09:00:00Z"},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": size}},
                 "storageClassName": class, "volumeName": volume, "volumeMode": "Filesystem"},
        "status": {"phase": "Bound", "accessModes": ["ReadWriteOnce"], "capacity": {"storage": size}}
    })
}

fn cnpg_backup(name: &str, phase: &str, started: &str, stopped: &str) -> Value {
    json!({
        "apiVersion": "postgresql.cnpg.io/v1", "kind": "Backup",
        "metadata": {"name": name, "namespace": "c-shop", "creationTimestamp": started},
        "spec": {"cluster": {"name": "shop-db"}, "method": "plugin",
                 "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"}},
        "status": {"phase": phase, "startedAt": started, "stoppedAt": stopped, "serverName": "shop-db"}
    })
}

/// The PostgreSQL image shop-db runs (its status.image: no imageName).
pub const SHOP_DB_IMAGE: &str = "ghcr.io/cloudnative-pg/postgresql:18.7-standard-trixie";

pub fn longhorn_volume(name: &str, ns: &str, claim: &str, last_backup_at: &str) -> Value {
    json!({
        "apiVersion": "longhorn.io/v1beta2", "kind": "Volume",
        "metadata": {"name": name, "namespace": "longhorn-system",
                     "labels": {"recurring-job-group.longhorn.io/backup": "enabled"}},
        "spec": {"numberOfReplicas": 2},
        "status": {"state": "attached", "lastBackupAt": last_backup_at,
                   "kubernetesStatus": {"namespace": ns, "pvcName": claim, "pvName": name, "pvStatus": "Bound"}}
    })
}

pub fn longhorn_backup(name: &str, volume: &str, created: &str, size: &str, labels: &Value) -> Value {
    json!({
        "apiVersion": "longhorn.io/v1beta2", "kind": "Backup",
        "metadata": {"name": name, "namespace": "longhorn-system",
                     "labels": {"backup-volume": volume, "backup-target": "default"}},
        "status": {"state": "Completed", "size": size, "backupCreatedAt": created, "volumeName": volume,
                   "labels": labels}
    })
}

/// A Status answer, as the API server writes one.
fn status(code: u16, reason: &str, message: &str) -> Response {
    json(
        code,
        &json!({"kind": "Status", "apiVersion": "v1", "metadata": {}, "status": "Failure",
                "message": message, "reason": reason, "code": code}),
    )
}

/// What a path names.
struct Target {
    group: String,
    ns: String,
    resource: String,
    name: Option<String>,
    collection: String,
}

fn target(path: &str) -> Option<Target> {
    let segs: Vec<&str> = path.trim_start_matches('/').split('/').collect();
    let (group, prefix, rest): (&str, String, &[&str]) = match segs.as_slice() {
        ["api", "v1", rest @ ..] => ("", "/api/v1".to_string(), rest),
        ["apis", g, v, rest @ ..] => (g, format!("/apis/{g}/{v}"), rest),
        _ => return None,
    };
    let t = |ns: &str, resource: &str, name: Option<&str>, collection: String| Target {
        group: group.to_string(),
        ns: ns.to_string(),
        resource: resource.to_string(),
        name: name.map(String::from),
        collection,
    };
    match rest {
        ["namespaces"] if group.is_empty() => Some(t("", "namespaces", None, "/api/v1/namespaces".to_string())),
        ["namespaces", name] if group.is_empty() => {
            Some(t("", "namespaces", Some(name), "/api/v1/namespaces".to_string()))
        }
        ["namespaces", ns, res] => Some(t(ns, res, None, format!("{prefix}/namespaces/{ns}/{res}"))),
        ["namespaces", ns, res, name] => Some(t(ns, res, Some(name), format!("{prefix}/namespaces/{ns}/{res}"))),
        _ => None,
    }
}

/// persistentvolumeclaims, volumesnapshots.snapshot.storage.k8s.io: how
/// the API server names a resource in its messages.
fn shown(t: &Target) -> String {
    if t.group.is_empty() { t.resource.clone() } else { format!("{}.{}", t.resource, t.group) }
}

fn allowed(st: &State, token: &str, ns: &str, verb: &str, group: &str, resource: &str) -> bool {
    st.rules.iter().any(|r| {
        r.token == token
            && (r.ns.is_empty() || r.ns == ns)
            && (r.verb == verb || r.verb == "*")
            && (r.group == group || r.group == "*")
            && (r.resource == resource || r.resource == "*")
    })
}

fn forbidden(user: &str, t: &Target, verb: &str) -> Response {
    let subject = match &t.name {
        Some(n) => format!("{} \"{n}\"", shown(t)),
        None => shown(t),
    };
    let scope =
        if t.ns.is_empty() { "at the cluster scope".to_string() } else { format!("in the namespace \"{}\"", t.ns) };
    status(
        403,
        "Forbidden",
        &format!(
            "{subject} is forbidden: User \"{user}\" cannot {verb} resource \"{}\" in API group \"{}\" {scope}",
            t.resource, t.group
        ),
    )
}

/// k=v, k==v, k!=v and k, comma-separated.
fn selected(obj: &Value, selector: &str) -> bool {
    let labels = &obj["metadata"]["labels"];
    selector.split(',').filter(|s| !s.is_empty()).all(|term| {
        if let Some((k, v)) = term.split_once("!=") {
            labels[k.trim()].as_str() != Some(v.trim())
        } else if let Some((k, v)) = term.split_once("==").or_else(|| term.split_once('=')) {
            labels[k.trim()].as_str() == Some(v.trim())
        } else {
            labels.get(term.trim()).is_some()
        }
    })
}

/// A ValidatingAdmissionPolicy of ADR-0045 per kind, for the refusal's words.
fn policy(kind: &str) -> &'static str {
    match kind {
        "Cluster" => "mainbus-customer-databases",
        "ObjectStore" => "mainbus-customer-object-stores",
        "VolumeSnapshot" => "mainbus-customer-volume-snapshots",
        "PersistentVolumeClaim" => "mainbus-customer-volume-sources",
        _ => "mainbus-customer-test-policy",
    }
}

fn serve(state: &Mutex<State>, r: &Request) -> Response {
    let mut st = state.lock().unwrap();
    let token = r.header("Authorization").strip_prefix("Bearer ").unwrap_or("").to_string();
    st.seen.push(Seen {
        method: r.method.clone(),
        path: r.path.clone(),
        query: r.query.clone(),
        token: token.clone(),
        accept: r.header("Accept").to_string(),
        body: String::from_utf8_lossy(&r.body).into_owned(),
    });
    let Some(user) = st.users.get(&token) else {
        return status(401, "Unauthorized", "Unauthorized");
    };
    let (username, groups, display) = (user.username.clone(), user.groups.clone(), user.display.clone());
    if r.method != "GET" && r.method != "POST" {
        return status(
            405,
            "MethodNotAllowed",
            &format!("the server does not allow this method on the requested resource ({})", r.method),
        );
    }
    if r.method == "POST" && r.path == "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews" {
        let Ok(review) = serde_json::from_slice::<Value>(&r.body) else {
            return status(400, "BadRequest", "the body is no JSON");
        };
        let a = &review["spec"]["resourceAttributes"];
        let s = |k: &str| a[k].as_str().unwrap_or("").to_string();
        let ok = allowed(&st, &token, &s("namespace"), &s("verb"), &s("group"), &s("resource"));
        let mut answer = review.clone();
        answer["status"] = json!({"allowed": ok});
        return json(201, &answer);
    }
    if r.method == "POST" && r.path == "/apis/authentication.k8s.io/v1/selfsubjectreviews" {
        let mut info = json!({"username": username, "uid": username, "groups": groups});
        if !display.is_empty() {
            info["extra"] = json!({"mainbus.hardstaq.com/username": [display]});
        }
        return json(
            201,
            &json!({"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview",
                    "metadata": {"creationTimestamp": null}, "status": {"userInfo": info}}),
        );
    }
    let Some(t) = target(&r.path) else {
        return status(404, "NotFound", "the server could not find the requested resource");
    };
    if r.method == "POST" {
        return create(&mut st, r, &t, &token, &username);
    }
    let verb = if t.name.is_some() { "get" } else { "list" };
    if !allowed(&st, &token, &t.ns, verb, &t.group, &t.resource) {
        return forbidden(&username, &t, verb);
    }
    let partial = r.header("Accept").contains("as=PartialObjectMetadata");
    let collection = st.objects.get(&t.collection).cloned().unwrap_or_default();
    match &t.name {
        Some(name) => {
            let Some(obj) = collection.get(name) else {
                return status(404, "NotFound", &format!("{} \"{name}\" not found", shown(&t)));
            };
            if partial {
                return json(
                    200,
                    &json!({"kind": "PartialObjectMetadata", "apiVersion": "meta.k8s.io/v1", "metadata": obj["metadata"]}),
                );
            }
            if t.resource == "secrets" {
                st.secret_data_sent = true;
            }
            json(200, obj)
        }
        None => {
            let selector = r.query_value("labelSelector");
            let all: Vec<&Value> = collection.values().filter(|o| selected(o, &selector)).collect();
            let limit = r.query_value("limit").parse::<usize>().unwrap_or(usize::MAX).min(st.page_size);
            let from = r.query_value("continue").parse::<usize>().unwrap_or(0).min(all.len());
            let to = from.saturating_add(limit).min(all.len());
            let items: Vec<Value> = all[from..to].iter().map(|v| (*v).clone()).collect();
            if t.resource == "secrets" && !items.is_empty() {
                st.secret_data_sent = true;
            }
            let mut meta = json!({"resourceVersion": "1"});
            if to < all.len() {
                meta["continue"] = json!(to.to_string());
            }
            json(200, &json!({"kind": "List", "apiVersion": "v1", "metadata": meta, "items": items}))
        }
    }
}

fn create(st: &mut State, r: &Request, t: &Target, token: &str, username: &str) -> Response {
    if t.name.is_some() {
        return status(405, "MethodNotAllowed", "the server does not allow this method on the requested resource");
    }
    if !allowed(st, token, &t.ns, "create", &t.group, &t.resource) {
        return forbidden(username, t, "create");
    }
    let Ok(mut obj) = serde_json::from_slice::<Value>(&r.body) else {
        return status(400, "BadRequest", "the body is no JSON");
    };
    let kind = obj["kind"].as_str().unwrap_or("").to_string();
    let ns = obj["metadata"]["namespace"].as_str().unwrap_or("").to_string();
    if !ns.is_empty() && ns != t.ns {
        return status(
            400,
            "BadRequest",
            "the namespace of the provided object does not match the namespace sent on the request",
        );
    }
    let name = obj["metadata"]["name"].as_str().unwrap_or("").to_string();
    if name.is_empty() {
        return status(
            422,
            "Invalid",
            &format!("{kind} \"\" is invalid: metadata.name: Required value: name or generateName is required"),
        );
    }
    if let Some(message) = st.refusals.get(&kind) {
        let p = policy(&kind);
        return status(
            422,
            "Invalid",
            &format!(
                "{} \"{name}\" is forbidden: ValidatingAdmissionPolicy '{p}' with binding '{p}' denied request: {message}",
                shown(t)
            ),
        );
    }
    if st.objects.get(&t.collection).is_some_and(|c| c.contains_key(&name)) {
        return status(409, "AlreadyExists", &format!("{} \"{name}\" already exists", shown(t)));
    }
    st.uid += 1;
    obj["metadata"]["namespace"] = json!(t.ns);
    obj["metadata"]["uid"] = json!(format!("00000000-0000-0000-0000-{:012}", st.uid));
    obj["metadata"]["creationTimestamp"] = json!(crate::clock::rfc3339(NOW));
    let dry_run = crate::form::parse_query(&r.query).iter().any(|(k, v)| k == "dryRun" && v == "All");
    if !dry_run {
        st.objects.entry(t.collection.clone()).or_default().insert(name, obj.clone());
    }
    json(201, &obj)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backups::Cred;
    use std::time::{Duration, Instant};

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    /// Only GET and POST: anything else is refused and recorded, so a test
    /// can see it was tried.
    #[test]
    fn other_methods_refused() {
        let fake = FakeApi::new();
        let url = format!("{}/api/v1/namespaces/c-shop/secrets/db-backup", fake.server.url);
        for m in ["PUT", "PATCH", "DELETE"] {
            let call = crate::client::Call::new(m, &url).header("Authorization", format!("Bearer {PERSON}"));
            let a = fake.api().http.send(call).unwrap();
            assert_eq!(a.status, 405, "{m}");
        }
        let methods: Vec<String> = fake.requests().into_iter().map(|s| s.method).collect();
        assert_eq!(methods, vec!["PUT", "PATCH", "DELETE"]);
    }

    #[test]
    fn secrets_with_data_only_when_asked() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        let path = "/api/v1/namespaces/c-shop/secrets/db-backup";
        assert!(api.exists(&p, path, soon()).unwrap());
        assert!(!fake.secret_data_sent());
        let full = api.get(&p, path, soon()).unwrap();
        assert!(full["data"].is_object());
        assert!(fake.secret_data_sent());
    }

    #[test]
    fn paths_and_selectors() {
        let t = target("/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters/shop-db").unwrap();
        assert_eq!(
            (t.group.as_str(), t.ns.as_str(), t.resource.as_str()),
            ("postgresql.cnpg.io", "c-shop", "clusters")
        );
        assert_eq!(
            (t.name.as_deref(), t.collection.as_str()),
            (Some("shop-db"), "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters")
        );
        assert_eq!(shown(&t), "clusters.postgresql.cnpg.io");
        let ns = target("/api/v1/namespaces/c-shop").unwrap();
        assert_eq!((ns.resource.as_str(), ns.name.as_deref(), ns.ns.as_str()), ("namespaces", Some("c-shop"), ""));
        assert!(target("/apis/x/v1/namespaces").is_none() && target("/healthz").is_none());
        let o = json!({"metadata": {"labels": {"a": "1", "b": "2"}}});
        assert!(selected(&o, "a=1") && selected(&o, "a==1,b") && selected(&o, "a!=2") && selected(&o, ""));
        assert!(!selected(&o, "a=2") && !selected(&o, "c") && !selected(&o, "b!=2"));
    }
}
