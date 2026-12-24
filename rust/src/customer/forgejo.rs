use crate::client::{Answer, Call, Client, url_path};
use crate::form::{path_escape, query_escape};
use base64::Engine;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::time::Instant;

/// The branch the UI writes and Flux's GitRepository customer-objects reads
/// (platform/customer-namespaces/sync/customer-objects.yaml; the bootstrap
/// renames an older installation's main to it, platform/forgejo/customer-objects).
pub const BRANCH: &str = "master";

/// The customer repository in Forgejo (API v1), written as the UI's machine
/// account mainbus-ui (platform/forgejo/customer-objects): a local account,
/// restricted, with write access to this repository alone.
pub struct Repo {
    /// http://forgejo-http.mainbus-forgejo.svc:3000
    pub url: String,
    /// mainbus-operator
    pub owner: String,
    /// customer-objects
    pub name: String,
    /// BRANCH, master
    pub branch: String,
    pub user: String,
    pub password: String,
    pub http: Client,
}

/// Who asked for a change, from the session's authentik claims: the commit's
/// author, while the machine account is its committer.
#[derive(Clone, Debug, Default)]
pub struct Person {
    pub name: String,
    pub email: String,
    pub username: String,
}

/// Why Create committed nothing.
#[derive(Debug, PartialEq)]
pub enum CreateError {
    /// The namespace is already in the repository.
    Exists,
    /// Forgejo could not be reached or refused; the text says why.
    Failed(String),
}

#[derive(Deserialize)]
struct Entry {
    #[serde(default)]
    name: Option<String>,
    #[serde(default, rename = "type")]
    kind: Option<String>,
}

impl Repo {
    /// The customer namespaces in the repository: the directories c-* under
    /// namespaces/, sorted.
    pub fn namespaces(&self, deadline: Instant) -> Result<Vec<String>, String> {
        let entries: Vec<Entry> = self.call("GET", &self.contents("namespaces"), None, deadline)?.1?;
        let mut out: Vec<String> = entries
            .into_iter()
            .filter(|e| e.kind.as_deref() == Some("dir"))
            .filter_map(|e| e.name)
            .filter(|n| n.starts_with("c-"))
            .collect();
        out.sort();
        Ok(out)
    }

    /// The commit the branch points at.
    pub fn head(&self, deadline: Instant) -> Result<String, String> {
        #[derive(Deserialize)]
        struct Commit {
            #[serde(default)]
            id: Option<String>,
        }
        #[derive(Deserialize)]
        struct Branch {
            #[serde(default)]
            commit: Option<Commit>,
        }
        let path = format!("{}/branches/{}", self.repo(), path_escape(&self.branch));
        let b: Branch = self.call("GET", &path, None, deadline)?.1?;
        Ok(b.commit.and_then(|c| c.id).unwrap_or_default())
    }

    /// Commits files in one commit on the branch, for a namespace not yet in
    /// the repository, and returns the commit's SHA. Forgejo refuses the
    /// commit if any file exists meanwhile, so two people cannot both
    /// create one.
    pub fn create(
        &self,
        ns: &str,
        files: &BTreeMap<String, String>,
        who: &Person,
        deadline: Instant,
    ) -> Result<String, CreateError> {
        let (status, found) = self
            .call::<serde_json::Value>("GET", &self.contents(&format!("namespaces/{ns}")), None, deadline)
            .map_err(CreateError::Failed)?;
        match status {
            200 => return Err(CreateError::Exists),
            404 => {}
            _ => {
                return Err(CreateError::Failed(found.err().unwrap_or_else(|| format!("status {status}"))));
            }
        }
        #[derive(Serialize)]
        struct File<'a> {
            operation: &'a str,
            path: &'a str,
            content: String,
        }
        #[derive(Serialize)]
        struct Identity {
            name: String,
            email: String,
        }
        #[derive(Serialize)]
        struct Body<'a> {
            branch: &'a str,
            message: String,
            #[serde(skip_serializing_if = "Option::is_none")]
            author: Option<Identity>,
            files: Vec<File<'a>>,
        }
        // Without an e-mail Forgejo would refuse the author: it is then the
        // machine account, and the message still says who asked.
        let author = (!who.email.is_empty()).then(|| Identity {
            name: if who.name.is_empty() { who.username.clone() } else { who.name.clone() },
            email: who.email.clone(),
        });
        let body = Body {
            branch: &self.branch,
            message: format!("Create the namespace {ns}\n\nRequested by {} in the MainBus UI.\n", who.username),
            author,
            // A BTreeMap: sorted by path.
            files: files
                .iter()
                .map(|(p, c)| File {
                    operation: "create",
                    path: p,
                    content: base64::engine::general_purpose::STANDARD.encode(c),
                })
                .collect(),
        };
        let b = serde_json::to_vec(&body).map_err(|e| CreateError::Failed(e.to_string()))?;
        #[derive(Deserialize)]
        struct Sha {
            #[serde(default)]
            sha: Option<String>,
        }
        #[derive(Deserialize)]
        struct Answer {
            #[serde(default)]
            commit: Option<Sha>,
        }
        let path = format!("{}/contents", self.repo());
        let a: Answer =
            self.call("POST", &path, Some(b), deadline).map_err(CreateError::Failed)?.1.map_err(CreateError::Failed)?;
        Ok(a.commit.and_then(|c| c.sha).unwrap_or_default())
    }

    fn repo(&self) -> String {
        format!("/api/v1/repos/{}/{}", path_escape(&self.owner), path_escape(&self.name))
    }

    fn contents(&self, path: &str) -> String {
        format!("{}/contents/{path}?ref={}", self.repo(), query_escape(&self.branch))
    }

    /// Sends one request with basic authentication. The outer Err: no
    /// answer at all. Otherwise the status, and the decoded 2xx answer or an
    /// error carrying the status and the start of the body, never the
    /// credentials.
    fn call<T: serde::de::DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Vec<u8>>,
        deadline: Instant,
    ) -> Result<(u16, Result<T, String>), String> {
        let url = format!("{}{path}", self.url.trim_end_matches('/'));
        let mut call = Call::new(method, &url)
            .basic_auth(&self.user, &self.password)
            .header("Content-Type", "application/json")
            .limit(4 << 20)
            .deadline(Some(deadline));
        if let Some(b) = body {
            call = call.body(b);
        }
        let a = self.http.send(call)?;
        Ok((a.status, decode(method, &url, &a)))
    }
}

/// A 2xx answer decoded, or the error Go's customer package wrote:
/// "GET /api/...: 401 Unauthorized: <start of the body>".
pub(super) fn decode<T: serde::de::DeserializeOwned>(method: &str, url: &str, a: &Answer) -> Result<T, String> {
    if a.status / 100 != 2 {
        return Err(format!("{method} {}: {}: {}", url_path(url), a.status_line(), a.body_start(300)));
    }
    serde_json::from_slice(&a.body).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::customer::{Developers, Quota, files};
    use crate::testing::customer::{Forgejo, PASSWORD, USER};
    use std::time::Duration;

    fn quota() -> Quota {
        Quota {
            cpu: "2".into(),
            memory: "4Gi".into(),
            storage: "20Gi".into(),
            container_cpu: "50m".into(),
            container_memory: "128Mi".into(),
        }
    }

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    pub fn repo(f: &Forgejo) -> Repo {
        Repo {
            url: f.url(),
            owner: "mainbus-operator".into(),
            name: "customer-objects".into(),
            branch: BRANCH.into(),
            user: USER.into(),
            password: PASSWORD.into(),
            http: f.client(),
        }
    }

    #[test]
    fn repo_namespaces() {
        let r = repo(&Forgejo::new());
        assert_eq!(r.namespaces(soon()).unwrap(), vec!["c-example", "c-shop"]);
        assert_eq!(r.head(soon()).unwrap(), "a".repeat(40));
    }

    // The UI writes master; a repository still on main
    // would refuse the write, which the fake's lone master branch shows.
    #[test]
    fn writes_go_to_master_not_main() {
        assert_eq!(BRANCH, "master");
        let f = Forgejo::new();
        let who = Person { name: "Ada".into(), email: "ada@example.test".into(), username: "ada".into() };
        let r = repo(&f);
        assert_eq!(r.branch, "master");
        r.create("c-web", &files("c-web", &quota(), Developers::Deploy), &who, soon()).unwrap();
        let mut old = repo(&f);
        old.branch = "main".into();
        assert!(old.create("c-old", &files("c-old", &quota(), Developers::Deploy), &who, soon()).is_err());
        let st = f.state();
        assert!(st.commits.len() == 1 && st.commits[0]["branch"] == "master", "{:?}", st.commits);
    }

    #[test]
    fn create_commits_as_the_machine_account_for_the_person() {
        let f = Forgejo::new();
        let r = repo(&f);
        let who = Person { name: "Ada Lovelace".into(), email: "ada@example.test".into(), username: "ada".into() };
        let sha = r.create("c-web", &files("c-web", &quota(), Developers::Deploy), &who, soon()).unwrap();
        let st = f.state();
        assert!(sha == st.head && st.commits.len() == 1, "sha {sha:?}, {} commits", st.commits.len());
        let c = &st.commits[0];
        assert_eq!(c["branch"], "master");
        assert_eq!(c["author"]["name"], "Ada Lovelace");
        assert_eq!(c["author"]["email"], "ada@example.test");
        let msg = c["message"].as_str().unwrap();
        assert!(
            msg.starts_with("Create the namespace c-web\n") && msg.contains("Requested by ada in the MainBus UI."),
            "{msg:?}"
        );
        let fs = c["files"].as_array().unwrap();
        assert_eq!(fs.len(), 5);
        for file in fs {
            assert_eq!(file["operation"], "create");
            assert!(file["path"].as_str().unwrap().starts_with("namespaces/c-web/"), "{file}");
        }
        assert!(st.files["namespaces/c-web/namespace.yaml"].contains("name: c-web\n"));
    }

    #[test]
    fn create_without_email_leaves_the_author_to_forgejo() {
        let f = Forgejo::new();
        let r = repo(&f);
        let who = Person { username: "ada".into(), ..Default::default() };
        r.create("c-web", &files("c-web", &quota(), Developers::Deploy), &who, soon()).unwrap();
        assert!(f.state().commits[0].get("author").is_none(), "an author was sent");
    }

    #[test]
    fn create_refuses_an_existing_namespace() {
        let f = Forgejo::new();
        let r = repo(&f);
        let who = Person { username: "ada".into(), ..Default::default() };
        assert_eq!(
            r.create("c-shop", &files("c-shop", &quota(), Developers::Deploy), &who, soon()),
            Err(CreateError::Exists)
        );
        assert!(f.state().commits.is_empty(), "committed anyway");
    }

    #[test]
    fn errors_never_carry_the_password() {
        let f = Forgejo::new();
        let mut r = repo(&f);
        r.password = "wrong-secret".into();
        let err = r.namespaces(soon()).unwrap_err();
        assert!(!err.contains("wrong-secret") && err.contains("401"), "{err}");
    }
}
