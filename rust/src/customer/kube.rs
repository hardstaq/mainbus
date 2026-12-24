use crate::client::{Call, Client};
use serde::Deserialize;
use std::collections::BTreeSet;
use std::time::Instant;

/// Reads the Flux Kustomization that applies the customer repository
/// (flux-system/customer-objects, platform/customer-namespaces/sync) from
/// the Kubernetes API, with the pod's service account token. Its Role may
/// get that one object and nothing else (platform/mainbus-ui/rbac.yaml).
pub struct Kube {
    /// https://<KUBERNETES_SERVICE_HOST>:<port>
    pub url: String,
    /// The projected token; the kubelet rotates it, so it is read for
    /// every call.
    pub token_file: String,
    /// Default flux-system.
    pub namespace: String,
    /// Default customer-objects.
    pub name: String,
    pub http: Client,
}

/// What the UI shows of the Kustomization.
#[derive(Clone, Debug, Default)]
pub struct Status {
    /// The Ready condition's status: True, False or Unknown.
    pub ready: String,
    pub reason: String,
    pub message: String,
    /// The commit SHA Flux last applied.
    pub applied_revision: String,
    /// The commit SHA Flux last tried.
    pub attempted_revision: String,
    /// The namespaces in Flux's inventory: applied, and still in the
    /// repository.
    pub applied: BTreeSet<String>,
}

#[derive(Deserialize, Default)]
struct Condition {
    #[serde(default, rename = "type")]
    kind: Option<String>,
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    message: Option<String>,
}

#[derive(Deserialize, Default)]
struct Entry {
    #[serde(default)]
    id: Option<String>,
}

#[derive(Deserialize, Default)]
struct Inventory {
    #[serde(default)]
    entries: Option<Vec<Entry>>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct KsStatus {
    #[serde(default)]
    conditions: Option<Vec<Condition>>,
    #[serde(default)]
    last_applied_revision: Option<String>,
    #[serde(default)]
    last_attempted_revision: Option<String>,
    #[serde(default)]
    inventory: Option<Inventory>,
}

#[derive(Deserialize, Default)]
struct Kustomization {
    #[serde(default)]
    status: Option<KsStatus>,
}

impl Kube {
    pub fn new(url: &str, token_file: &str, http: Client) -> Self {
        Kube {
            url: url.to_string(),
            token_file: token_file.to_string(),
            namespace: String::new(),
            name: String::new(),
            http,
        }
    }

    /// Reads the Kustomization once.
    pub fn status(&self, deadline: Instant) -> Result<Status, String> {
        let ns = if self.namespace.is_empty() { "flux-system" } else { &self.namespace };
        let name = if self.name.is_empty() { "customer-objects" } else { &self.name };
        let token = std::fs::read_to_string(&self.token_file)
            .map_err(|e| format!("open {}: {}", self.token_file, crate::log::os_error(&e)))?;
        let url = format!(
            "{}/apis/kustomize.toolkit.fluxcd.io/v1/namespaces/{ns}/kustomizations/{name}",
            self.url.trim_end_matches('/')
        );
        let call = Call::new("GET", &url)
            .header("Authorization", format!("Bearer {}", token.trim()))
            .header("Accept", "application/json")
            .limit(4 << 20)
            .deadline(Some(deadline));
        let a = self.http.send(call)?;
        let ks: Kustomization = super::forgejo::decode("GET", &url, &a)?;
        let s = ks.status.unwrap_or_default();
        let mut st = Status {
            ready: "Unknown".to_string(),
            applied_revision: sha(s.last_applied_revision.as_deref().unwrap_or("")),
            attempted_revision: sha(s.last_attempted_revision.as_deref().unwrap_or("")),
            ..Default::default()
        };
        for c in s.conditions.unwrap_or_default() {
            if c.kind.as_deref() == Some("Ready") {
                st.ready = c.status.unwrap_or_default();
                st.reason = c.reason.unwrap_or_default();
                st.message = c.message.unwrap_or_default();
            }
        }
        // Inventory IDs are <namespace>_<name>_<group>_<kind>; a Namespace
        // has no namespace and no group: _c-shop__Namespace.
        for e in s.inventory.and_then(|i| i.entries).unwrap_or_default() {
            let id = e.id.unwrap_or_default();
            if let Some(n) = id.strip_prefix('_').and_then(|r| r.strip_suffix("__Namespace")) {
                st.applied.insert(n.to_string());
            }
        }
        Ok(st)
    }
}

/// The commit out of a Flux revision, master@sha1:<sha>.
fn sha(rev: &str) -> String {
    match rev.rfind(':') {
        Some(i) => rev[i + 1..].to_string(),
        None => rev.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::customer::FakeKube;
    use std::time::Duration;

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    #[test]
    fn status() {
        let fake = FakeKube::new();
        let st = fake.kube().status(soon()).unwrap();
        assert!(
            st.ready == "False"
                && st.reason == "ReconciliationFailed"
                && st.message.contains("mainbus-customer-namespace"),
            "{st:?}"
        );
        assert_eq!(st.applied_revision, "a".repeat(40));
        assert_eq!(st.attempted_revision, "b".repeat(40));
        assert_eq!(st.applied.iter().collect::<Vec<_>>(), vec!["c-example", "c-shop"]);
    }

    /// The kubelet rotates the projected token: it is read again for every call.
    #[test]
    fn reads_the_token_every_time() {
        let fake = FakeKube::new();
        let k = fake.kube();
        k.status(soon()).unwrap();
        std::fs::write(&k.token_file, "token-2").unwrap();
        k.status(soon()).unwrap();
        assert_eq!(fake.tokens(), vec!["token-1", "token-2"]);
    }

    #[test]
    fn status_error() {
        let fake = FakeKube::new();
        let mut k = fake.kube();
        k.name = "other".into();
        let err = k.status(soon()).unwrap_err();
        assert!(err.contains("403"), "{err}");
    }

    #[test]
    fn sha_of_a_revision() {
        assert_eq!(sha("master@sha1:abc"), "abc");
        assert_eq!(sha("abc"), "abc");
    }
}
