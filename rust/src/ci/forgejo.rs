//! The spawner's calls to Forgejo 15's API v1, as the account mainbus-ci
//! (platform/forgejo/customer-objects), through https://git.<domain>.
//!
//! In Forgejo 15.0.12 every organisation runner call (list the waiting
//! jobs, register, list and delete runners) requires an owner of the
//! organisation (routers/api/v1/api.go, addActionsRoutes with
//! reqOrgOwnership) and a token with the organization scope; listing the
//! account's organisations (GET /user/orgs) needs the user scope too. So the
//! token has exactly write:organization (which reads too) and read:user, and
//! an organisation opts in by adding mainbus-ci to its Owners team.
//!
//! `make_token` (the pod's init container) trades the account's password
//! for that token: the password never reaches the spawner's own container.

use crate::client::{Answer, Call, Client, url_path};
use crate::form::{path_escape, query_escape};
use serde::Deserialize;
use serde_json::json;
use std::time::Instant;

/// The scopes of the spawner's token, and nothing more.
pub const TOKEN_SCOPES: [&str; 2] = ["write:organization", "read:user"];
/// Organisations and runners asked per page (Forgejo's default maximum).
const PAGE: usize = 50;
/// The description of every runner the spawner registers: with the name's
/// prefix and `ephemeral`, what tells its runners from an organisation's own.
pub const RUNNER_DESCRIPTION: &str = "MainBus CI (mainbus-ci), one job";

/// Forgejo as the spawner's token.
pub struct Forgejo {
    /// https://git.<domain>
    pub url: String,
    pub token: String,
    pub http: Client,
}

/// A job attempt waiting for a runner.
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct RunJob {
    #[serde(default)]
    pub id: i64,
    #[serde(default)]
    pub handle: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub runs_on: Vec<String>,
}

/// A runner of an organisation.
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Runner {
    pub id: i64,
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub ephemeral: bool,
}

/// What registering a runner answers.
#[derive(Clone, Debug, Deserialize)]
pub struct Registered {
    pub id: i64,
    pub uuid: String,
    pub token: String,
}

#[derive(Deserialize)]
struct Org {
    #[serde(default)]
    username: String,
}

#[derive(Deserialize)]
struct User {
    #[serde(default)]
    login: String,
    #[serde(default)]
    is_admin: bool,
}

#[derive(Deserialize)]
struct Token {
    #[serde(default)]
    sha1: String,
}

fn decode<T: serde::de::DeserializeOwned>(method: &str, url: &str, a: &Answer) -> Result<T, String> {
    if a.status / 100 != 2 {
        return Err(format!("{method} {}: {}: {}", url_path(url), a.status_line(), a.body_start(300)));
    }
    serde_json::from_slice(&a.body).map_err(|e| format!("{method} {}: {e}", url_path(url)))
}

impl Forgejo {
    fn api(&self, path: &str) -> String {
        format!("{}/api/v1{path}", self.url.trim_end_matches('/'))
    }

    fn send(
        &self,
        method: &str,
        url: &str,
        body: Option<serde_json::Value>,
        deadline: Instant,
    ) -> Result<Answer, String> {
        let mut c = Call::new(method, url)
            .header("Authorization", format!("token {}", self.token))
            .header("Accept", "application/json")
            .https_only(url.starts_with("https://"))
            .max_redirects(0)
            .deadline(Some(deadline));
        if let Some(b) = body {
            c = c.header("Content-Type", "application/json").body(b.to_string().into_bytes());
        }
        self.http.send(c)
    }

    fn get<T: serde::de::DeserializeOwned>(&self, path: &str, deadline: Instant) -> Result<T, String> {
        let url = self.api(path);
        decode("GET", &url, &self.send("GET", &url, None, deadline)?)
    }

    /// The account itself; refuses a site administrator (never that
    /// credential in a namespace that runs customer code).
    pub fn check_account(&self, deadline: Instant) -> Result<String, String> {
        let u: User = self.get("/user", deadline)?;
        if u.is_admin {
            return Err(format!("the account {} is a site administrator: refused", u.login));
        }
        Ok(u.login)
    }

    /// Every organisation the account belongs to: those that opted in.
    pub fn orgs(&self, deadline: Instant) -> Result<Vec<String>, String> {
        let mut out = Vec::new();
        for page in 1.. {
            let orgs: Vec<Org> = self.get(&format!("/user/orgs?page={page}&limit={PAGE}"), deadline)?;
            let n = orgs.len();
            out.extend(orgs.into_iter().map(|o| o.username).filter(|n| !n.is_empty()));
            if n < PAGE {
                break;
            }
        }
        out.sort();
        out.dedup();
        Ok(out)
    }

    /// The organisation's job attempts that wait for a runner with label,
    /// oldest first. Forgejo answers waiting and running ones whose runs-on
    /// the label satisfies; only the waiting ones are kept. Ok(None) when
    /// Forgejo answers 403: the account is a member of the organisation but
    /// not in its Owners team, so the organisation has not opted in.
    pub fn waiting_jobs(&self, org: &str, label: &str, deadline: Instant) -> Result<Option<Vec<RunJob>>, String> {
        let url = self.api(&format!("/orgs/{}/actions/runners/jobs?labels={}", path_escape(org), query_escape(label)));
        let a = self.send("GET", &url, None, deadline)?;
        if a.status == 403 {
            return Ok(None);
        }
        let jobs: Option<Vec<RunJob>> = decode("GET", &url, &a)?;
        let mut jobs: Vec<RunJob> =
            jobs.unwrap_or_default().into_iter().filter(|j| j.status == "waiting" && !j.handle.is_empty()).collect();
        jobs.sort_by_key(|j| j.id);
        Ok(Some(jobs))
    }

    /// Registers an ephemeral runner for the organisation: Forgejo deletes
    /// it after its one job.
    pub fn register(&self, org: &str, name: &str, deadline: Instant) -> Result<Registered, String> {
        let url = self.api(&format!("/orgs/{}/actions/runners", path_escape(org)));
        let body = json!({"name": name, "description": RUNNER_DESCRIPTION, "ephemeral": true});
        decode("POST", &url, &self.send("POST", &url, Some(body), deadline)?)
    }

    /// The organisation's runners.
    pub fn runners(&self, org: &str, deadline: Instant) -> Result<Vec<Runner>, String> {
        let mut out = Vec::new();
        for page in 1.. {
            let path = format!("/orgs/{}/actions/runners?page={page}&limit={PAGE}", path_escape(org));
            let rs: Option<Vec<Runner>> = self.get(&path, deadline)?;
            let rs = rs.unwrap_or_default();
            let n = rs.len();
            out.extend(rs);
            if n < PAGE {
                break;
            }
        }
        Ok(out)
    }

    /// Deletes a runner; one already gone (Forgejo deletes an ephemeral
    /// runner after its job) is not an error. Ok(true) if it was there.
    pub fn delete_runner(&self, org: &str, id: i64, deadline: Instant) -> Result<bool, String> {
        let url = self.api(&format!("/orgs/{}/actions/runners/{id}", path_escape(org)));
        let a = self.send("DELETE", &url, None, deadline)?;
        match a.status {
            204 | 200 => Ok(true),
            404 => Ok(false),
            _ => Err(format!("DELETE {}: {}: {}", url_path(&url), a.status_line(), a.body_start(300))),
        }
    }
}

/// Trades the account's password for a token of TOKEN_SCOPES named name,
/// deleting the account's previous token of that name first (each start of
/// the spawner gets a new one; the old one stops working).
pub fn make_token(
    url: &str,
    user: &str,
    password: &str,
    name: &str,
    http: &Client,
    deadline: Instant,
) -> Result<String, String> {
    let base = format!("{}/api/v1/users/{}/tokens", url.trim_end_matches('/'), path_escape(user));
    fn call<'a>(method: &'a str, u: &'a str, user: &str, password: &str, https: bool, deadline: Instant) -> Call<'a> {
        Call::new(method, u)
            .basic_auth(user, password)
            .header("Accept", "application/json")
            .https_only(https)
            .max_redirects(0)
            .deadline(Some(deadline))
    }
    let https = url.starts_with("https://");
    let del = format!("{base}/{}", path_escape(name));
    let a = http.send(call("DELETE", &del, user, password, https, deadline))?;
    if !matches!(a.status, 204 | 404) {
        return Err(format!("DELETE {}: {}: {}", url_path(&del), a.status_line(), a.body_start(300)));
    }
    let body = json!({"name": name, "scopes": TOKEN_SCOPES});
    let a = http.send(
        call("POST", &base, user, password, https, deadline)
            .header("Content-Type", "application/json")
            .body(body.to_string().into_bytes()),
    )?;
    let t: Token = decode("POST", &base, &a)?;
    if t.sha1.is_empty() {
        return Err(format!("POST {}: no token in the answer", url_path(&base)));
    }
    Ok(t.sha1)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::ci::{FakeForgejo, ORG, PASSWORD, TOKEN, USER};
    use std::time::Duration;

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    #[test]
    fn token_with_the_least_scopes() {
        let f = FakeForgejo::new();
        let t = make_token(&f.url(), USER, PASSWORD, "runner-spawner", &f.client(), soon()).unwrap();
        assert_eq!(t, TOKEN);
        let st = f.state();
        assert_eq!(st.tokens_made, vec![("runner-spawner".to_string(), vec!["write:organization", "read:user"])]);
        assert_eq!(st.tokens_deleted, vec!["runner-spawner".to_string()]);
    }

    #[test]
    fn token_refused_with_a_wrong_password() {
        let f = FakeForgejo::new();
        let err = make_token(&f.url(), USER, "nope", "runner-spawner", &f.client(), soon()).unwrap_err();
        assert!(err.contains("401"), "{err}");
    }

    #[test]
    fn a_site_administrator_is_refused() {
        let f = FakeForgejo::new();
        let fj = f.forgejo();
        assert_eq!(fj.check_account(soon()).unwrap(), USER);
        f.state().admin = true;
        assert!(fj.check_account(soon()).unwrap_err().contains("site administrator"));
    }

    #[test]
    fn orgs_jobs_and_runners() {
        let f = FakeForgejo::new();
        f.add_job(ORG, 7, "h-7", "waiting", &["mainbus"]);
        f.add_job(ORG, 3, "h-3", "waiting", &["mainbus"]);
        f.add_job(ORG, 5, "h-5", "running", &["mainbus"]);
        f.add_job(ORG, 6, "h-6", "waiting", &["ubuntu-latest"]);
        let fj = f.forgejo();
        assert_eq!(fj.orgs(soon()).unwrap(), vec![ORG.to_string()]);
        let ids: Vec<i64> = fj.waiting_jobs(ORG, "mainbus", soon()).unwrap().unwrap().iter().map(|j| j.id).collect();
        assert_eq!(ids, vec![3, 7]);
        let r = fj.register(ORG, "ci-x", soon()).unwrap();
        assert!(r.id > 0 && !r.uuid.is_empty() && !r.token.is_empty());
        let listed = fj.runners(ORG, soon()).unwrap();
        assert_eq!(listed.iter().map(|r| r.name.as_str()).collect::<Vec<_>>(), ["ci-x"]);
        assert!(listed[0].ephemeral && listed[0].description == RUNNER_DESCRIPTION);
        assert!(fj.delete_runner(ORG, r.id, soon()).unwrap());
        assert!(!fj.delete_runner(ORG, r.id, soon()).unwrap());
        // A member outside the Owners team: Forgejo answers 403, not an error.
        f.add_member_only("guests");
        assert_eq!(fj.waiting_jobs("guests", "mainbus", soon()).unwrap(), None);
        // Every call carried the token, never a password.
        assert!(f.state().auth.iter().all(|a| a == &format!("token {TOKEN}")));
    }
}
