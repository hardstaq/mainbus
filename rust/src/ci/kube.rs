//! The spawner's calls to the Kubernetes API, with its pod's service
//! account token, in its own namespace only (platform/ci-runners/rbac.yaml):
//! Jobs (create, list, delete) and Secrets (create; never read).

use crate::client::{Answer, Call, Client, url_path};
use crate::form::query_escape;
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeMap;
use std::time::Instant;

pub struct Kube {
    /// https://<KUBERNETES_SERVICE_HOST>:<port>
    pub url: String,
    /// The projected token, read for every call (the kubelet rotates it).
    pub token_file: String,
    pub namespace: String,
    pub http: Client,
}

/// What the spawner needs of one of its Jobs.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct JobState {
    pub name: String,
    pub annotations: BTreeMap<String, String>,
    /// Complete or Failed: its pod is gone or going.
    pub finished: bool,
}

#[derive(Deserialize, Default)]
struct Condition {
    #[serde(default, rename = "type")]
    kind: String,
    #[serde(default)]
    status: String,
}

#[derive(Deserialize, Default)]
struct Meta {
    #[serde(default)]
    name: String,
    #[serde(default)]
    uid: String,
    #[serde(default)]
    annotations: BTreeMap<String, String>,
}

#[derive(Deserialize, Default)]
struct Status {
    #[serde(default)]
    conditions: Vec<Condition>,
}

#[derive(Deserialize, Default)]
struct Object {
    #[serde(default)]
    metadata: Meta,
    #[serde(default)]
    status: Option<Status>,
}

#[derive(Deserialize, Default)]
struct ListMeta {
    #[serde(default, rename = "continue")]
    cont: String,
}

#[derive(Deserialize, Default)]
struct List {
    #[serde(default)]
    items: Vec<Object>,
    #[serde(default)]
    metadata: ListMeta,
}

fn decode<T: serde::de::DeserializeOwned>(method: &str, url: &str, a: &Answer) -> Result<T, String> {
    if a.status / 100 != 2 {
        return Err(format!("{method} {}: {}: {}", url_path(url), a.status_line(), a.body_start(300)));
    }
    serde_json::from_slice(&a.body).map_err(|e| format!("{method} {}: {e}", url_path(url)))
}

impl Kube {
    fn send(&self, method: &str, url: &str, body: Option<&Value>, deadline: Instant) -> Result<Answer, String> {
        let token = std::fs::read_to_string(&self.token_file)
            .map_err(|e| format!("open {}: {}", self.token_file, crate::log::os_error(&e)))?;
        let mut c = Call::new(method, url)
            .header("Authorization", format!("Bearer {}", token.trim()))
            .header("Accept", "application/json")
            .limit(8 << 20)
            .deadline(Some(deadline));
        if let Some(b) = body {
            c = c.header("Content-Type", "application/json").body(b.to_string().into_bytes());
        }
        self.http.send(c)
    }

    fn collection(&self, group_version: &str, resource: &str) -> String {
        let base = self.url.trim_end_matches('/');
        let prefix = if group_version == "v1" { "/api/v1".to_string() } else { format!("/apis/{group_version}") };
        format!("{base}{prefix}/namespaces/{}/{resource}", self.namespace)
    }

    /// The namespace's Jobs with these labels (k=v,...).
    pub fn jobs(&self, selector: &str, deadline: Instant) -> Result<Vec<JobState>, String> {
        let mut out = Vec::new();
        let mut cont = String::new();
        loop {
            let mut url =
                format!("{}?labelSelector={}&limit=200", self.collection("batch/v1", "jobs"), query_escape(selector));
            if !cont.is_empty() {
                url.push_str(&format!("&continue={}", query_escape(&cont)));
            }
            let l: List = decode("GET", &url, &self.send("GET", &url, None, deadline)?)?;
            for o in l.items {
                let finished = o.status.unwrap_or_default().conditions.iter().any(|c| {
                    (c.kind == "Complete" || c.kind == "Failed" || c.kind == "FailureTarget") && c.status == "True"
                });
                out.push(JobState { name: o.metadata.name, annotations: o.metadata.annotations, finished });
            }
            if l.metadata.cont.is_empty() {
                break;
            }
            cont = l.metadata.cont;
        }
        Ok(out)
    }

    /// Creates a Job; its uid, for the Secret's owner reference.
    pub fn create_job(&self, job: &Value, deadline: Instant) -> Result<String, String> {
        let url = self.collection("batch/v1", "jobs");
        let o: Object = decode("POST", &url, &self.send("POST", &url, Some(job), deadline)?)?;
        if o.metadata.uid.is_empty() {
            return Err(format!("POST {}: no uid in the answer", url_path(&url)));
        }
        Ok(o.metadata.uid)
    }

    pub fn create_secret(&self, secret: &Value, deadline: Instant) -> Result<(), String> {
        let url = self.collection("v1", "secrets");
        let a = self.send("POST", &url, Some(secret), deadline)?;
        if a.status / 100 != 2 {
            return Err(format!("POST {}: {}: {}", url_path(&url), a.status_line(), a.body_start(300)));
        }
        Ok(())
    }

    /// Deletes a Job and, in the background, its pod and Secret. One
    /// already gone is not an error.
    pub fn delete_job(&self, name: &str, deadline: Instant) -> Result<(), String> {
        let url = format!("{}/{name}?propagationPolicy=Background", self.collection("batch/v1", "jobs"));
        let a = self.send("DELETE", &url, None, deadline)?;
        if a.status / 100 != 2 && a.status != 404 {
            return Err(format!("DELETE {}: {}: {}", url_path(&url), a.status_line(), a.body_start(300)));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::ci::FakeKube;
    use serde_json::json;
    use std::time::Duration;

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    #[test]
    fn create_list_delete() {
        let k = FakeKube::new();
        let kube = k.kube();
        let job = json!({"metadata": {"name": "ci-1", "labels": {"a": "b"}, "annotations": {"x": "y"}}});
        let uid = kube.create_job(&job, soon()).unwrap();
        assert!(!uid.is_empty());
        kube.create_secret(&json!({"metadata": {"name": "ci-1"}}), soon()).unwrap();
        let jobs = kube.jobs("a=b", soon()).unwrap();
        assert_eq!(jobs.len(), 1);
        assert_eq!(jobs[0].annotations["x"], "y");
        assert!(!jobs[0].finished);
        k.finish("ci-1", "Failed");
        assert!(kube.jobs("a=b", soon()).unwrap()[0].finished);
        assert!(kube.jobs("a=c", soon()).unwrap().is_empty());
        kube.delete_job("ci-1", soon()).unwrap();
        kube.delete_job("ci-1", soon()).unwrap();
        assert!(kube.jobs("a=b", soon()).unwrap().is_empty());
        assert_eq!(k.secrets(), vec!["ci-1".to_string()]);
    }

    #[test]
    fn errors_name_the_call() {
        let k = FakeKube::new();
        k.refuse_secrets();
        let err = k.kube().create_secret(&json!({"metadata": {"name": "s"}}), soon()).unwrap_err();
        assert!(err.contains("403") && err.contains("/api/v1/namespaces/mainbus-ci/secrets"), "{err}");
    }
}
