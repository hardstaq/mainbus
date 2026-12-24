//! The Kubernetes API, with the token each call names: the signed-in
//! person's (everything in a customer namespace and at cluster scope) or
//! the UI's ServiceAccount's (Longhorn's objects in longhorn-system only).
//!
//! Two methods exist here, GET and POST; a write is a creation, nothing
//! else. The token never leaves through this module but in the
//! Authorization header to the API server: not in an error, not in a log
//! line (there are none here), not in Debug output.

use super::FIELD_MANAGER;
use crate::client::{Answer, Call, Client};
use crate::form::{path_escape, query_escape};
use serde_json::{Value, json};
use std::time::Instant;

/// The API server: https://<KUBERNETES_SERVICE_HOST>:<port>, and a client
/// trusting the cluster's CA.
pub struct Api {
    pub url: String,
    pub http: Client,
}

/// Whose token a call carries.
#[derive(Clone, Copy)]
pub enum Cred<'a> {
    /// The person's ID token, as the sign-in received it.
    Person(&'a str),
    /// The file of the UI's projected ServiceAccount token: the kubelet
    /// rotates it, so it is read for every call.
    ServiceAccount(&'a str),
}

/// Debug without the token, so no {:?} anywhere can print it.
impl std::fmt::Debug for Cred<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Cred::Person(_) => f.write_str("Person(..)"),
            Cred::ServiceAccount(file) => write!(f, "ServiceAccount({file:?})"),
        }
    }
}

/// What went wrong, as the API server said it.
#[derive(Clone, Debug, PartialEq)]
pub struct ApiError {
    /// The HTTP status; 0 when no answer came (connection, TLS, timeout,
    /// an unreadable token file, an object without a collection).
    pub status: u16,
    /// The Status object's reason (Forbidden, Invalid, AlreadyExists...),
    /// else the status text.
    pub reason: String,
    /// The Status object's message verbatim (an admission policy's words),
    /// else the start of the body, else what failed locally.
    pub message: String,
}

impl std::fmt::Display for ApiError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.status == 0 {
            f.write_str(&self.message)
        } else {
            let text = crate::http::status_text(self.status);
            write!(f, "{} {}: {}", self.status, text, self.message)
        }
    }
}

impl ApiError {
    fn local(reason: &str, message: String) -> ApiError {
        ApiError { status: 0, reason: reason.to_string(), message }
    }
}

/// Who the API server says the token is (SelfSubjectReview).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct UserInfo {
    /// oidc:<sub> for a person.
    pub username: String,
    /// oidc:customer-admins and the like, plus system:authenticated.
    pub groups: Vec<String>,
    /// The extra mainbus.hardstaq.com/username (authentik's
    /// preferred_username), else the username.
    pub display: String,
}

/// The collection of a kind in a namespace, for the kinds the backups pages
/// read or create; None for any other kind or a namespace that is no DNS
/// label (nothing else is ever put into a path).
pub fn collection_path(api_version: &str, kind: &str, ns: &str) -> Option<String> {
    if !dns_label(ns) {
        return None;
    }
    let resource = match (api_version, kind) {
        ("v1", "PersistentVolumeClaim") => "persistentvolumeclaims",
        ("v1", "ResourceQuota") => "resourcequotas",
        ("v1", "Secret") => "secrets",
        ("snapshot.storage.k8s.io/v1", "VolumeSnapshot") => "volumesnapshots",
        ("postgresql.cnpg.io/v1", "Cluster") => "clusters",
        ("postgresql.cnpg.io/v1", "Backup") => "backups",
        ("postgresql.cnpg.io/v1", "ScheduledBackup") => "scheduledbackups",
        ("barmancloud.cnpg.io/v1", "ObjectStore") => "objectstores",
        ("longhorn.io/v1beta2", "Volume") => "volumes",
        ("longhorn.io/v1beta2", "Backup") => "backups",
        _ => return None,
    };
    let prefix = if api_version == "v1" { "/api/v1".to_string() } else { format!("/apis/{api_version}") };
    Some(format!("{prefix}/namespaces/{ns}/{resource}"))
}

/// The kinds the forms create, the only ones `create` sends: the read list
/// of collection_path also holds Secrets, the quota, CloudNativePG's
/// Backups and Longhorn's objects, which the UI never writes.
pub const CREATED_KINDS: [(&str, &str); 5] = [
    ("snapshot.storage.k8s.io/v1", "VolumeSnapshot"),
    ("v1", "PersistentVolumeClaim"),
    ("barmancloud.cnpg.io/v1", "ObjectStore"),
    ("postgresql.cnpg.io/v1", "Cluster"),
    ("postgresql.cnpg.io/v1", "ScheduledBackup"),
];

/// A lowercase RFC 1123 label: what a namespace's name is.
pub(crate) fn dns_label(s: &str) -> bool {
    let b = s.as_bytes();
    let edge = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    !b.is_empty() && b.len() <= 63 && edge(b[0]) && edge(b[b.len() - 1]) && b.iter().all(|&c| edge(c) || c == b'-')
}

/// The path of one object of a collection.
pub fn object_path(collection: &str, name: &str) -> String {
    format!("{collection}/{}", path_escape(name))
}

/// Pages of a list: 500 objects each, at most 20 pages (10,000 objects, far
/// more than a namespace holds). Past that the list is cut; the API server
/// still refuses a name taken by an object the list did not show (409).
const PAGE: usize = 500;
const MAX_PAGES: usize = 20;
/// Bytes kept of an answer: a page of 500 CloudNativePG Clusters fits.
const LIMIT: u64 = 32 << 20;
const PARTIAL_METADATA: &str = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1";

impl Api {
    /// One call. Err when no answer came, or the answer is not a 2xx.
    fn call(
        &self,
        c: &Cred,
        method: &str,
        path_and_query: &str,
        accept: &str,
        body: Option<Vec<u8>>,
        deadline: Instant,
    ) -> Result<Answer, ApiError> {
        let token = match c {
            Cred::Person(t) => t.to_string(),
            Cred::ServiceAccount(file) => std::fs::read_to_string(file)
                .map_err(|e| ApiError::local("TokenFile", format!("open {file}: {}", crate::log::os_error(&e))))?
                .trim()
                .to_string(),
        };
        // An empty bearer token could reach the API server as anonymous.
        if token.is_empty() {
            return Err(ApiError::local("NoToken", "no token to send".to_string()));
        }
        let url = format!("{}{path_and_query}", self.url.trim_end_matches('/'));
        let mut call = Call::new(method, &url)
            .header("Authorization", format!("Bearer {token}"))
            .header("Accept", accept)
            .limit(LIMIT)
            .deadline(Some(deadline));
        if let Some(b) = body {
            call = call.header("Content-Type", "application/json").body(b);
        }
        let answer = self.http.send(call).map_err(|e| ApiError::local("NoAnswer", scrub(e, &token)))?;
        if (200..300).contains(&answer.status) {
            return Ok(answer);
        }
        Err(answer_error(&answer, &token))
    }

    fn json_call(
        &self,
        c: &Cred,
        method: &str,
        path_and_query: &str,
        body: Option<Vec<u8>>,
        deadline: Instant,
    ) -> Result<Value, ApiError> {
        let answer = self.call(c, method, path_and_query, "application/json", body, deadline)?;
        serde_json::from_slice(&answer.body).map_err(|e| ApiError {
            status: answer.status,
            reason: "BadAnswer".to_string(),
            message: format!("{method} {}: the answer is no JSON: {e}", strip_query(path_and_query)),
        })
    }

    /// One object.
    pub fn get(&self, c: &Cred, path: &str, deadline: Instant) -> Result<Value, ApiError> {
        self.json_call(c, "GET", path, None, deadline)
    }

    /// Every object of a collection matching label_selector ("" for all),
    /// following metadata.continue.
    pub fn list(&self, c: &Cred, path: &str, label_selector: &str, deadline: Instant) -> Result<Vec<Value>, ApiError> {
        let mut items = Vec::new();
        let mut cont = String::new();
        for _ in 0..MAX_PAGES {
            let mut q = format!("{path}?limit={PAGE}");
            if !label_selector.is_empty() {
                q.push_str(&format!("&labelSelector={}", query_escape(label_selector)));
            }
            if !cont.is_empty() {
                q.push_str(&format!("&continue={}", query_escape(&cont)));
            }
            let page = self.json_call(c, "GET", &q, None, deadline)?;
            if let Some(a) = page["items"].as_array() {
                items.extend(a.iter().cloned());
            }
            cont = page["metadata"]["continue"].as_str().unwrap_or("").to_string();
            if cont.is_empty() {
                break;
            }
        }
        Ok(items)
    }

    /// Whether an object exists, reading its metadata only: for the Secret
    /// db-backup, whose data the UI must never receive.
    pub fn exists(&self, c: &Cred, path: &str, deadline: Instant) -> Result<bool, ApiError> {
        match self.call(c, "GET", path, PARTIAL_METADATA, None, deadline) {
            Ok(_) => Ok(true),
            Err(e) if e.status == 404 => Ok(false),
            Err(e) => Err(e),
        }
    }

    /// Whether the token may do verb on resource in ns (a
    /// SelfSubjectAccessReview, which every authenticated user may create).
    pub fn can_i(
        &self,
        c: &Cred,
        ns: &str,
        verb: &str,
        group: &str,
        resource: &str,
        deadline: Instant,
    ) -> Result<bool, ApiError> {
        let review = json!({
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": {"namespace": ns, "verb": verb, "group": group, "resource": resource}}
        });
        let path = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews";
        let v = self.json_call(c, "POST", path, Some(review.to_string().into_bytes()), deadline)?;
        Ok(v["status"]["allowed"].as_bool().unwrap_or(false))
    }

    /// Who the API server takes the token for (a SelfSubjectReview): the
    /// live proof that it accepts the person's token at all.
    pub fn who_am_i(&self, c: &Cred, deadline: Instant) -> Result<UserInfo, ApiError> {
        let review = json!({"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"});
        let path = "/apis/authentication.k8s.io/v1/selfsubjectreviews";
        let v = self.json_call(c, "POST", path, Some(review.to_string().into_bytes()), deadline)?;
        let u = &v["status"]["userInfo"];
        let username = u["username"].as_str().unwrap_or("").to_string();
        let groups = u["groups"].as_array().map(|a| a.iter().filter_map(|g| g.as_str()).map(String::from).collect());
        let display = u["extra"][super::USERNAME_EXTRA][0].as_str().filter(|s| !s.is_empty()).unwrap_or(&username);
        Ok(UserInfo { display: display.to_string(), username, groups: groups.unwrap_or_default() })
    }

    /// Creates obj in the collection its apiVersion, kind and namespace
    /// name, for the kinds of CREATED_KINDS only; with dry_run the API
    /// server runs every check (RBAC, admission, quota) and stores nothing.
    /// Strict field validation: a field the kind does not know is refused,
    /// never dropped.
    pub fn create(&self, c: &Cred, obj: &Value, dry_run: bool, deadline: Instant) -> Result<Value, ApiError> {
        let api_version = obj["apiVersion"].as_str().unwrap_or("");
        let kind = obj["kind"].as_str().unwrap_or("");
        let ns = obj["metadata"]["namespace"].as_str().unwrap_or("");
        let created = CREATED_KINDS.contains(&(api_version, kind));
        let Some(path) = collection_path(api_version, kind, ns).filter(|_| created) else {
            return Err(ApiError::local(
                "NotSent",
                format!("{api_version} {kind} in {ns:?}: not a kind the UI creates"),
            ));
        };
        let mut q = format!("{path}?fieldManager={FIELD_MANAGER}&fieldValidation=Strict");
        if dry_run {
            q.push_str("&dryRun=All");
        }
        self.json_call(c, "POST", &q, Some(obj.to_string().into_bytes()), deadline)
    }
}

/// The error of a non-2xx answer: the Status object's message verbatim,
/// else the body's first 500 bytes.
fn answer_error(a: &Answer, token: &str) -> ApiError {
    let status = serde_json::from_slice::<Value>(&a.body).ok().filter(|v| v["message"].is_string());
    let (reason, message) = match status {
        Some(v) => (
            v["reason"].as_str().filter(|r| !r.is_empty()).unwrap_or(crate::http::status_text(a.status)).to_string(),
            v["message"].as_str().unwrap_or("").to_string(),
        ),
        None => (crate::http::status_text(a.status).to_string(), a.body_start(500)),
    };
    ApiError { status: a.status, reason, message: scrub(message, token) }
}

/// The token taken out of a text, in case a server or a library ever
/// echoes it: an error is shown on a page and logged.
fn scrub(text: String, token: &str) -> String {
    if token.is_empty() || !text.contains(token) { text } else { text.replace(token, "[token]") }
}

fn strip_query(p: &str) -> &str {
    p.split('?').next().unwrap_or(p)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::kube_api::{FakeApi, PERSON, SA_TOKEN};
    use std::time::Duration;

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    const PVCS: &str = "/api/v1/namespaces/c-shop/persistentvolumeclaims";

    #[test]
    fn collection_paths() {
        for (v, k, want) in [
            ("v1", "PersistentVolumeClaim", "/api/v1/namespaces/c-shop/persistentvolumeclaims"),
            ("v1", "ResourceQuota", "/api/v1/namespaces/c-shop/resourcequotas"),
            ("v1", "Secret", "/api/v1/namespaces/c-shop/secrets"),
            (
                "snapshot.storage.k8s.io/v1",
                "VolumeSnapshot",
                "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots",
            ),
            ("postgresql.cnpg.io/v1", "Cluster", "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters"),
            ("postgresql.cnpg.io/v1", "Backup", "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/backups"),
            (
                "postgresql.cnpg.io/v1",
                "ScheduledBackup",
                "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/scheduledbackups",
            ),
            ("barmancloud.cnpg.io/v1", "ObjectStore", "/apis/barmancloud.cnpg.io/v1/namespaces/c-shop/objectstores"),
            ("longhorn.io/v1beta2", "Volume", "/apis/longhorn.io/v1beta2/namespaces/c-shop/volumes"),
            ("longhorn.io/v1beta2", "Backup", "/apis/longhorn.io/v1beta2/namespaces/c-shop/backups"),
        ] {
            assert_eq!(collection_path(v, k, "c-shop").as_deref(), Some(want), "{v} {k}");
        }
        assert_eq!(collection_path("v1", "Pod", "c-shop"), None);
        assert_eq!(collection_path("apps/v1", "Deployment", "c-shop"), None);
        assert_eq!(collection_path("postgresql.cnpg.io/v2", "Cluster", "c-shop"), None);
        for ns in ["", "C-shop", "c-shop/../kube-system", "c-shop?x=1", "-c", &"a".repeat(64)] {
            assert_eq!(collection_path("v1", "Secret", ns), None, "{ns:?}");
        }
        assert_eq!(object_path(PVCS, "data"), format!("{PVCS}/data"));
    }

    #[test]
    fn get_and_list() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        let data = api.get(&p, &object_path(PVCS, "data"), soon()).unwrap();
        assert_eq!(data["spec"]["volumeName"], "pvc-1");
        let all = api.list(&p, PVCS, "", soon()).unwrap();
        let names: Vec<&str> = all.iter().filter_map(|v| v["metadata"]["name"].as_str()).collect();
        assert_eq!(names, vec!["data", "db"]);
        let ns = api.list(&p, "/api/v1/namespaces", crate::backups::CUSTOMER_LAYER_SELECTOR, soon()).unwrap();
        let names: Vec<&str> = ns.iter().filter_map(|v| v["metadata"]["name"].as_str()).collect();
        assert_eq!(names, vec!["c-other", "c-shop"]);
        let seen = fake.requests();
        let last = seen.last().unwrap();
        assert_eq!(last.method, "GET");
        assert_eq!(last.query, "limit=500&labelSelector=mainbus.hardstaq.com%2Flayer%3Dcustomer");
        assert_eq!(last.token, PERSON);
        assert_eq!(last.accept, "application/json");
    }

    #[test]
    fn list_follows_continue() {
        let fake = FakeApi::new();
        fake.allow(PERSON, "c-shop", "list", "", "persistentvolumeclaims");
        for i in 0..7 {
            fake.put(PVCS, json!({"metadata": {"name": format!("claim-{i}"), "namespace": "c-shop"}}));
        }
        fake.set_page_size(3);
        let all = fake.api().list(&Cred::Person(PERSON), PVCS, "", soon()).unwrap();
        assert_eq!(all.len(), 7);
        let queries: Vec<String> = fake.requests().into_iter().map(|s| s.query).collect();
        assert_eq!(queries, vec!["limit=500", "limit=500&continue=3", "limit=500&continue=6"]);
    }

    #[test]
    fn exists_reads_metadata_only() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        let secrets = collection_path("v1", "Secret", "c-shop").unwrap();
        assert!(api.exists(&p, &object_path(&secrets, "db-backup"), soon()).unwrap());
        assert!(!api.exists(&p, &object_path(&secrets, "other"), soon()).unwrap());
        assert!(!fake.secret_data_sent(), "the Secret's data reached the client");
        for s in fake.requests() {
            assert_eq!(s.accept, PARTIAL_METADATA);
        }
        // Not allowed is an error, not a "no".
        let e = api.exists(&p, &object_path("/api/v1/namespaces/c-other/secrets", "db-backup"), soon()).unwrap_err();
        assert_eq!(e.status, 403);
    }

    #[test]
    fn can_i_and_who_am_i() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        assert!(api.can_i(&p, "c-shop", "create", "snapshot.storage.k8s.io", "volumesnapshots", soon()).unwrap());
        assert!(!api.can_i(&p, "c-other", "create", "snapshot.storage.k8s.io", "volumesnapshots", soon()).unwrap());
        let last = fake.requests().pop().unwrap();
        assert_eq!(
            (last.method.as_str(), last.path.as_str()),
            ("POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews")
        );
        let body: Value = serde_json::from_str(&last.body).unwrap();
        assert_eq!(
            body["spec"]["resourceAttributes"],
            json!({"namespace": "c-other", "verb": "create", "group": "snapshot.storage.k8s.io", "resource": "volumesnapshots"})
        );
        let me = api.who_am_i(&p, soon()).unwrap();
        assert_eq!(me.username, "oidc:3c1e6a0f");
        assert_eq!(me.display, "ada");
        assert!(me.groups.contains(&"oidc:customer-admins".to_string()), "{me:?}");
        fake.user("other-token", "oidc:77aa", &["oidc:customer-developers"]);
        let other = api.who_am_i(&Cred::Person("other-token"), soon()).unwrap();
        assert_eq!((other.username.as_str(), other.display.as_str()), ("oidc:77aa", "oidc:77aa"));
    }

    #[test]
    fn create_dry_run_and_real() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        let snap = crate::backups::objects::volume_snapshot("c-shop", "data-now", "data");
        let snaps = collection_path("snapshot.storage.k8s.io/v1", "VolumeSnapshot", "c-shop").unwrap();
        let v = api.create(&p, &snap, true, soon()).unwrap();
        assert_eq!(v["metadata"]["name"], "data-now");
        assert!(api.get(&p, &object_path(&snaps, "data-now"), soon()).is_err(), "a dry run stored the object");
        let seen = fake.requests();
        let dry = seen.iter().find(|s| s.method == "POST").unwrap();
        assert_eq!(dry.path, snaps);
        assert_eq!(dry.query, "fieldManager=mainbus-ui&fieldValidation=Strict&dryRun=All");
        assert_eq!(serde_json::from_str::<Value>(&dry.body).unwrap(), snap);
        api.create(&p, &snap, false, soon()).unwrap();
        assert_eq!(api.get(&p, &object_path(&snaps, "data-now"), soon()).unwrap()["spec"], snap["spec"]);
        let real = fake.requests().into_iter().filter(|s| s.method == "POST").nth(1).unwrap();
        assert_eq!(real.query, "fieldManager=mainbus-ui&fieldValidation=Strict");
        // A second create of the name: 409, the API server's words.
        let e = api.create(&p, &snap, false, soon()).unwrap_err();
        assert_eq!((e.status, e.reason.as_str()), (409, "AlreadyExists"));
        assert_eq!(e.message, r#"volumesnapshots.snapshot.storage.k8s.io "data-now" already exists"#);
        // A kind the UI never creates is not sent at all, even one it reads.
        let before = fake.requests().len();
        for (v, k) in [
            ("v1", "Pod"),
            ("v1", "Secret"),
            ("v1", "ResourceQuota"),
            ("postgresql.cnpg.io/v1", "Backup"),
            ("longhorn.io/v1beta2", "Volume"),
            ("longhorn.io/v1beta2", "Backup"),
        ] {
            let obj = json!({"apiVersion": v, "kind": k, "metadata": {"name": "x", "namespace": "c-shop"}});
            let e = api.create(&p, &obj, false, soon()).unwrap_err();
            assert_eq!((e.status, e.reason.as_str()), (0, "NotSent"), "{v} {k}");
            assert!(e.message.contains("not a kind the UI creates"), "{v} {k}: {}", e.message);
        }
        assert_eq!(fake.requests().len(), before);
    }

    /// An admission policy's refusal comes back exactly as the API server
    /// wrote it, for a dry run and a real create alike.
    #[test]
    fn refusals_verbatim() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let words = "A customer ObjectStore sets spec.retentionPolicy, at most 30 days: for example 7d (recommended), \
                     30d, 4w or 1m (ADR-0045).";
        fake.refuse("ObjectStore", words);
        let api = fake.api();
        let store = crate::backups::objects::object_store("c-shop", 40);
        for dry in [true, false] {
            let e = api.create(&Cred::Person(PERSON), &store, dry, soon()).unwrap_err();
            assert_eq!((e.status, e.reason.as_str()), (422, "Invalid"));
            assert_eq!(
                e.message,
                format!(
                    "objectstores.barmancloud.cnpg.io \"db-backup\" is forbidden: ValidatingAdmissionPolicy \
                     'mainbus-customer-object-stores' with binding 'mainbus-customer-object-stores' denied request: {words}"
                )
            );
            assert_eq!(e.to_string(), format!("422 Unprocessable Entity: {}", e.message));
        }
    }

    #[test]
    fn errors_never_carry_the_token() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        // 401: a token the API server does not know.
        let stranger = "stranger-token-9";
        let e = api.who_am_i(&Cred::Person(stranger), soon()).unwrap_err();
        assert_eq!((e.status, e.reason.as_str()), (401, "Unauthorized"));
        // 403: the person in another namespace.
        let e403 = api.list(&Cred::Person(PERSON), "/api/v1/namespaces/c-other/persistentvolumeclaims", "", soon());
        let e403 = e403.unwrap_err();
        assert_eq!(e403.status, 403);
        assert!(e403.message.starts_with(r#"persistentvolumeclaims is forbidden: User "oidc:3c1e6a0f" cannot list"#));
        // No answer at all: a closed port.
        let closed = Api { url: "https://127.0.0.1:1".to_string(), http: fake.api().http };
        let e0 = closed.get(&Cred::Person(PERSON), PVCS, soon()).unwrap_err();
        assert_eq!(e0.status, 0);
        // A token file that is gone.
        let e_file = api.get(&Cred::ServiceAccount("/nonexistent/token"), PVCS, soon()).unwrap_err();
        assert_eq!(e_file.status, 0);
        assert_eq!(e_file.message, "open /nonexistent/token: no such file or directory");
        // No token: nothing is sent, never an anonymous request.
        let before = fake.requests().len();
        let e_none = api.get(&Cred::Person(""), PVCS, soon()).unwrap_err();
        assert_eq!((e_none.status, e_none.reason.as_str()), (0, "NoToken"));
        assert_eq!(fake.requests().len(), before);
        for (e, token) in [(&e, stranger), (&e403, PERSON), (&e0, PERSON)] {
            for text in [format!("{e:?}"), e.to_string()] {
                assert!(!text.contains(token), "{text}");
            }
        }
        assert!(!format!("{:?}", Cred::Person(PERSON)).contains(PERSON));
        // A server echoing the token gets it scrubbed.
        let echo = Answer { status: 500, body: format!("oops {PERSON}").into_bytes() };
        let e = answer_error(&echo, PERSON);
        assert_eq!(e.message, "oops [token]");
    }

    #[test]
    fn service_account_token_read_per_call() {
        let fake = FakeApi::new();
        fake.seed_shop();
        fake.allow_longhorn_reader();
        let api = fake.api();
        let file = fake.sa_token_file();
        let volumes = collection_path("longhorn.io/v1beta2", "Volume", "longhorn-system").unwrap();
        api.list(&Cred::ServiceAccount(&file), &volumes, "", soon()).unwrap();
        std::fs::write(&file, "rotated-token\n").unwrap();
        let e = api.list(&Cred::ServiceAccount(&file), &volumes, "", soon()).unwrap_err();
        assert_eq!(e.status, 401);
        let tokens: Vec<String> = fake.requests().into_iter().map(|s| s.token).collect();
        assert_eq!(tokens, vec![SA_TOKEN.to_string(), "rotated-token".to_string()]);
    }

    #[test]
    fn non_status_errors_keep_the_body_start() {
        let a = Answer { status: 502, body: format!("<html>{}</html>", "x".repeat(600)).into_bytes() };
        let e = answer_error(&a, PERSON);
        assert_eq!((e.status, e.reason.as_str()), (502, "Bad Gateway"));
        assert_eq!(e.message.len(), 500);
        assert!(e.message.starts_with("<html>x"));
    }
}
