//! The self service of 1.0: creating a customer namespace (ADR-0024,
//! platform/customer-namespaces/README.md "What the UI writes"). The UI
//! commits it to the customer repository as its Forgejo machine account,
//! with the person as the commit's author; Flux applies it, the admission
//! policies judge it, and the page shows what Flux reports.

use super::cookie::Session;
use super::pages::{self, Page};
use super::{Server, short_sha};
use crate::customer::{self, CreateError, Developers, Kube, Person, Quota, Repo, Status};
use crate::http::{Request, Response};
use serde_json::json;
use std::time::{Duration, Instant};

pub struct Customer {
    pub repo: Repo,
    pub kube: Kube,
    pub quota: Quota,
}

/// The authentik groups that may create namespaces: the customer's admins and
/// the operator (whose mainbus-* groups only the operator's usernames
/// carry, platform/authentik/blueprints/claims.yaml).
const MANAGERS: [&str; 2] = ["customer-admins", "mainbus-admins"];

/// How old a sign-in may be when the person acts: older, and the UI sends
/// them through authentik again (silent while authentik's own session lasts), so
/// authentik checks their account and groups before the UI commits for them.
pub const FRESH_TTL: i64 = 10 * 60;

/// How long the calls to Forgejo and the Kubernetes API may take for one
/// page.
const BACKEND_TIMEOUT: Duration = Duration::from_secs(10);

/// The namespaces page.
#[derive(Default)]
pub struct NsView {
    pub rows: Vec<NsRow>,
    pub repo_error: bool,
    pub flux: Option<Status>,
    pub flux_error: bool,
    /// The repository's last commit.
    pub head: String,
    /// Flux applied the last commit.
    pub up_to_date: bool,
    /// The namespace just committed, and its commit.
    pub created: String,
    pub commit: String,
    pub input: String,
    /// The form's select, as last chosen (the default is "can deploy").
    pub developers: Developers,
    pub error: String,
    pub quota: Quota,
}

pub struct NsRow {
    pub name: String,
    pub state: String,
    pub applied: bool,
}

impl NsView {
    /// Flux has not applied the latest commit and has not refused it: it is
    /// still working, as far as the page can tell. Unknown (false) when the
    /// repository or Flux cannot be read.
    pub fn pending(&self) -> bool {
        let Some(f) = &self.flux else {
            return false;
        };
        !self.repo_error && !self.up_to_date && f.ready != "False"
    }

    /// The status page keeps reloading: pending, and for a followed
    /// namespace, that namespace is in the repository and not applied yet.
    pub(super) fn follow_pending(&self) -> bool {
        self.pending() && (self.created.is_empty() || self.rows.iter().any(|r| r.name == self.created && !r.applied))
    }
}

/// A name from a query that is a customer namespace and nothing else (c-
/// and a valid name), so a crafted link puts nothing in a page.
pub(super) fn namespace_param(c: String) -> Option<String> {
    let ok = !c.is_empty() && customer::namespace_name(c.strip_prefix("c-").unwrap_or(&c)).as_deref() == Ok(c.as_str());
    ok.then_some(c)
}

impl Server {
    pub(super) fn may_manage(&self, u: Option<&Session>) -> bool {
        let (Some(_), Some(u)) = (&self.cfg.customer, u) else {
            return false;
        };
        let groups = u.groups.as_deref().unwrap_or_default();
        MANAGERS.iter().any(|g| groups.iter().any(|x| x == g))
    }

    fn fresh(&self, u: &Session) -> bool {
        (self.now)() - u.auth_time < FRESH_TTL
    }

    /// Sends whoever may not act away, and a stale sign-in through authentik.
    fn guard(&self, req: &Request) -> Result<Session, Response> {
        let back = || Response::redirect(req, "/login?next=%2Fnamespaces", 303);
        match self.current_user(req) {
            None => Err(back()),
            // Nothing to see for everyone else, not even that the page exists.
            Some(u) if !self.may_manage(Some(&u)) => Err(self.not_found()),
            Some(u) if !self.fresh(&u) => Err(back()),
            Some(u) => Ok(u),
        }
    }

    pub(super) fn namespaces(&self, req: &Request) -> Response {
        let user = match self.guard(req) {
            Ok(u) => u,
            Err(r) => return r,
        };
        let mut v = self.load();
        if let Some(c) = namespace_param(req.query_value("created")) {
            v.created = c;
            v.commit = short_sha(&req.query_value("commit"));
        }
        self.render_ns(200, &user, &v)
    }

    /// Follows a namespace until Flux has applied or refused it: a page with
    /// no form, which reloads itself (the namespaces page, with the form,
    /// never does). The same right as the namespaces page, and read only.
    pub(super) fn namespace_status(&self, req: &Request) -> Response {
        let user = match self.guard(req) {
            Ok(u) => u,
            Err(r) => return r,
        };
        if self.cfg.customer.is_none() {
            return self.not_found();
        }
        let mut v = self.load();
        v.created = namespace_param(req.query_value("ns")).unwrap_or_default();
        let refresh = if v.follow_pending() { 10 } else { 0 };
        self.render(
            200,
            pages::ns_status,
            Page {
                title: "Namespace status",
                user: Some(&user),
                can_manage: true,
                refresh,
                ns: Some(&v),
                ..Default::default()
            },
        )
    }

    pub(super) fn create_namespace(&self, req: &Request) -> Response {
        let user = match self.guard(req) {
            Ok(u) => u,
            Err(r) => return r,
        };
        if !self.same_origin(req) {
            return self.render(
                403,
                pages::error,
                Page {
                    title: "Refused",
                    user: Some(&user),
                    message: "This form was sent from another site. Open the namespaces page and try again.",
                    ..Default::default()
                },
            );
        }
        let input = req.post_form_value("name");
        let choice = req.post_form_value("developers");
        let checked = customer::namespace_name(&input).and_then(|ns| Developers::from_form(&choice).map(|d| (ns, d)));
        let (ns, developers) = match checked {
            Ok(x) => x,
            Err(e) => {
                let mut v = self.load();
                v.input = input;
                // An unknown value shows the form as it was, "can deploy"
                // preselected: nothing is committed either way.
                v.developers = Developers::from_form(&choice).unwrap_or_default();
                v.error = e;
                return self.render_ns(422, &user, &v);
            }
        };
        let Some(c) = &self.cfg.customer else {
            return self.not_found();
        };
        let who = Person { name: user.name.clone(), email: user.email.clone(), username: user.username.clone() };
        let deadline = Instant::now() + BACKEND_TIMEOUT;
        match c.repo.create(&ns, &customer::files(&ns, &c.quota, developers), &who, deadline) {
            Ok(sha) => {
                self.cfg.log.info(
                    "namespace committed",
                    &[("user", json!(user.username)), ("namespace", json!(ns)), ("commit", json!(sha))],
                );
                Response::redirect(req, &format!("/namespaces?created={ns}&commit={}", short_sha(&sha)), 303)
            }
            Err(CreateError::Exists) => {
                let mut v = self.load();
                v.input = input;
                v.developers = developers;
                v.error = format!("{ns} already exists in the customer repository.");
                self.render_ns(409, &user, &v)
            }
            Err(CreateError::Failed(e)) => {
                self.cfg.log.error(
                    "namespace not committed",
                    &[("user", json!(user.username)), ("namespace", json!(ns)), ("err", json!(e))],
                );
                self.render(
                    502,
                    pages::error,
                    Page {
                        title: "Namespace not created",
                        user: Some(&user),
                        message: "The customer repository cannot be reached, so nothing was changed. Try again in a \
                                  minute; if it persists, contact support.",
                        ..Default::default()
                    },
                )
            }
        }
    }

    /// Refuses a form sent from another site. The session cookie is
    /// SameSite=Lax, which already keeps it off cross-site POSTs; this is
    /// the second check, from the headers every current browser sends.
    pub(super) fn same_origin(&self, req: &Request) -> bool {
        let origin = req.header("Origin");
        if !origin.is_empty() {
            return origin == self.cfg.external_url;
        }
        let site = req.header("Sec-Fetch-Site");
        if !site.is_empty() {
            return site == "same-origin";
        }
        true
    }

    /// Reads the repository and Flux's status; either may fail on its own
    /// and the page says so.
    fn load(&self) -> NsView {
        let Some(c) = &self.cfg.customer else {
            return NsView::default();
        };
        let deadline = Instant::now() + BACKEND_TIMEOUT;
        let mut v = NsView { quota: c.quota.clone(), ..Default::default() };
        let names = c.repo.namespaces(deadline).and_then(|names| {
            v.head = c.repo.head(deadline)?;
            Ok(names)
        });
        let names = names.unwrap_or_else(|e| {
            self.cfg.log.warn("customer repository not readable", &[("err", json!(e))]);
            v.repo_error = true;
            Vec::new()
        });
        match c.kube.status(deadline) {
            Ok(st) => v.flux = Some(st),
            Err(e) => {
                self.cfg.log.warn("Flux status not readable", &[("err", json!(e))]);
                v.flux_error = true;
            }
        }
        if let Some(f) = &v.flux
            && !v.head.is_empty()
        {
            v.up_to_date = f.applied_revision == v.head;
        }
        for n in names {
            let (state, applied) = match &v.flux {
                None => ("Committed", false),
                Some(f) if f.applied.contains(&n) => ("Applied", true),
                Some(f) if f.ready == "False" => ("Not applied: see Flux's message below", false),
                Some(_) => ("Waiting for Flux", false),
            };
            v.rows.push(NsRow { name: n, state: state.to_string(), applied });
        }
        v
    }

    fn render_ns(&self, status: u16, user: &Session, v: &NsView) -> Response {
        // This page holds the form, so it never reloads itself: a reload empties what a person is typing. Flux's
        // progress is on the status page, which has no form.
        self.render(
            status,
            pages::namespaces,
            Page { title: "Namespaces", user: Some(user), can_manage: true, ns: Some(v), ..Default::default() },
        )
    }
}

#[cfg(test)]
mod tests {
    use super::super::tests::{body, get, location, new_server, req};
    use super::super::{FLOW_COOKIE, SESSION_COOKIE, cookie::sign};
    use super::*;
    use crate::form;
    use crate::testing::SetCookie;
    use crate::testing::customer::{FakeKube, Forgejo, KUSTOMIZATION_APPLIED, KUSTOMIZATION_PENDING, PASSWORD, USER};
    use crate::testing::oidc::Provider;

    /// new_server with the namespaces page on, against fake Forgejo and
    /// Kubernetes API servers.
    fn new_customer_server() -> (Server, Provider, Forgejo, FakeKube) {
        let (mut s, p) = new_server();
        let f = Forgejo::new();
        let k = FakeKube::new();
        s.cfg.customer = Some(Customer {
            repo: Repo {
                url: f.url(),
                owner: "mainbus-operator".into(),
                name: "customer-objects".into(),
                branch: crate::customer::BRANCH.into(),
                user: USER.into(),
                password: PASSWORD.into(),
                http: f.client(),
            },
            kube: k.kube(),
            quota: Quota {
                cpu: "2".into(),
                memory: "4Gi".into(),
                storage: "20Gi".into(),
                container_cpu: "50m".into(),
                container_memory: "128Mi".into(),
            },
        });
        (s, p, f, k)
    }

    /// A session cookie as the callback would make it, signed in at auth_at.
    fn session_for(s: &Server, groups: &[&str], auth_at: i64) -> SetCookie {
        let sess = Session {
            sub: "u1".into(),
            name: "Ada Lovelace".into(),
            email: "ada@example.test".into(),
            username: "ada".into(),
            groups: Some(groups.iter().map(|g| g.to_string()).collect()),
            auth_time: auth_at,
            expiry: crate::clock::now_unix() + 3600,
        };
        SetCookie { name: SESSION_COOKIE.into(), value: sign(&s.cfg.session_secret, &sess), ..Default::default() }
    }

    const UI_ORIGIN: &str = "https://ui.example.test";

    fn post(s: &Server, path: &str, form_body: &str, origin: &str, c: &SetCookie) -> Response {
        let mut r = req("POST", path, &[c])
            .with_header("Content-Type", "application/x-www-form-urlencoded")
            .with_body(form_body.as_bytes());
        if !origin.is_empty() {
            r = r.with_header("Origin", origin);
        }
        s.handle(&r)
    }

    fn now() -> i64 {
        crate::clock::now_unix()
    }

    #[test]
    fn hidden_without_the_group() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-developers"], now());
        assert_eq!(get(&s, "/namespaces", &[&c]).status, 404, "GET");
        assert_eq!(post(&s, "/namespaces", "name=web", UI_ORIGIN, &c).status, 404, "POST");
        assert!(!body(&get(&s, "/", &[&c])).contains(r#"href="/namespaces""#), "home links the namespaces page");
        assert!(f.state().commits.is_empty(), "committed");
    }

    #[test]
    fn show_repository_and_flux_status() {
        let (s, _p, _f, _k) = new_customer_server();
        for group in ["customer-admins", "mainbus-admins"] {
            let c = session_for(&s, &[group], now());
            let resp = get(&s, "/namespaces", &[&c]);
            let b = body(&resp);
            assert_eq!(resp.status, 200, "{group}: {b}");
            for want in ["c-example", "c-shop", "Applied", "mainbus-customer-namespace", "aaaaaaa"] {
                assert!(b.contains(want), "{group}: page lacks {want:?}");
            }
            assert!(!b.contains("not-a-customer"), "{group}: page lists a directory that is not a customer namespace");
            assert!(
                body(&get(&s, "/", &[&c])).contains(r#"href="/namespaces""#),
                "{group}: home does not link the page"
            );
        }
    }

    #[test]
    fn create_commits_for_the_person() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        let resp = post(&s, "/namespaces", "name=web", UI_ORIGIN, &c);
        assert_eq!(
            (resp.status, location(&resp)),
            (303, "/namespaces?created=c-web&commit=0123456"),
            "{}",
            body(&resp)
        );
        {
            let st = f.state();
            assert_eq!(st.commits.len(), 1);
            assert_eq!(st.commits[0]["author"]["email"], "ada@example.test");
            assert_eq!(st.commits[0]["author"]["name"], "Ada Lovelace");
            assert!(st.files["namespaces/c-web/quota.yaml"].contains(r#"requests.cpu: "2""#));
            // The fifth file: developers deploy by default.
            let team = &st.files["namespaces/c-web/team-access.yaml"];
            assert!(
                team.contains("name: customer-developers-edit\n") && team.contains("name: customer-viewers-view\n"),
                "{team}"
            );
            assert!(st.files["namespaces/c-web/access.yaml"].contains("name: oidc:customer-admins\n"));
            assert_eq!(st.commits[0]["files"].as_array().unwrap().len(), 5);
        }
        let b = body(&get(&s, "/namespaces?created=c-web&commit=0123456", &[&c]));
        assert!(
            b.contains("c-web") && b.contains("0123456"),
            "page after the commit lacks the namespace or the commit:\n{b}"
        );
    }

    /// The notice after a commit only ever names a customer namespace: c-
    /// and a valid name, nothing a crafted link puts in front.
    #[test]
    fn created_notice_names_only_a_namespace() {
        let (s, _p, _f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        for created in ["xxweb", "Deleted-web", "c-Web"] {
            let b = body(&get(&s, &format!("/namespaces?created={}", form::query_escape(created)), &[&c]));
            assert!(!b.contains("was saved"), "created={created:?} shows a notice");
        }
    }

    #[test]
    fn create_refuses_what_the_policy_refuses() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        for (name, want) in [("ui", "platform name"), ("Web", "lowercase"), ("mainbus-x", "are the platform")] {
            let resp = post(&s, "/namespaces", &format!("name={name}"), UI_ORIGIN, &c);
            assert!(
                resp.status == 422 && body(&resp).contains(want),
                "{name:?}: {}, want 422 with {want:?}",
                resp.status
            );
        }
        let resp = post(&s, "/namespaces", "name=shop", UI_ORIGIN, &c);
        let b = body(&resp);
        assert!(resp.status == 409 && b.contains("c-shop already exists"), "existing: {} {b}", resp.status);
        assert!(f.state().commits.is_empty(), "committed");
    }

    /// The form's select: "can deploy" is preselected, "read only" is the
    /// other choice, and each reaches the repository as its own binding.
    #[test]
    fn form_offers_the_developers_choice() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        let b = body(&get(&s, "/namespaces", &[&c]));
        assert!(b.contains(r#"<select id="developers" name="developers""#), "no select:\n{b}");
        assert!(
            b.contains(r#"<option value="deploy" selected>"#) && b.contains(r#"<option value="readonly">"#),
            "options:\n{b}"
        );
        assert!(!b.contains(r#"<option value="readonly" selected>"#), "read only is the default");
        let resp = post(&s, "/namespaces", "name=prod&developers=readonly", UI_ORIGIN, &c);
        assert_eq!(resp.status, 303, "{}", body(&resp));
        let st = f.state();
        let team = &st.files["namespaces/c-prod/team-access.yaml"];
        assert!(team.contains("name: customer-developers-view\n") && !team.contains("edit"), "{team}");
        assert!(team.contains("name: customer-viewers-view\n"), "{team}");
    }

    /// An unknown value is an error, never "open to developers": the safer
    /// reading of a form that is not ours is no commit at all.
    #[test]
    fn create_refuses_an_unknown_developers_choice() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        for v in ["edit", "admin", "all", "Readonly"] {
            let resp = post(&s, "/namespaces", &format!("name=web&developers={v}"), UI_ORIGIN, &c);
            assert_eq!(resp.status, 422, "{v:?}: {}", body(&resp));
            assert!(body(&resp).contains(r#"<option value="deploy" selected>"#), "{v:?}: the form is not shown again");
        }
        assert!(f.state().commits.is_empty(), "committed");
    }

    #[test]
    fn create_refuses_another_origin() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        let resp = post(&s, "/namespaces", "name=web", "https://evil.example", &c);
        assert_eq!(resp.status, 403);
        assert!(f.state().commits.is_empty());
    }

    /// Without an Origin header the browser's Sec-Fetch-Site decides; an
    /// opaque origin ("null", a sandboxed frame or a data: page) is another
    /// site.
    #[test]
    fn create_checks_the_fetch_site() {
        let (s, _p, f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        for (origin, site, want) in
            [("null", "", 403), ("", "cross-site", 403), ("", "same-site", 403), ("", "same-origin", 303)]
        {
            let mut r = req("POST", "/namespaces", &[&c])
                .with_header("Content-Type", "application/x-www-form-urlencoded")
                .with_body(b"name=web");
            if !origin.is_empty() {
                r = r.with_header("Origin", origin);
            }
            if !site.is_empty() {
                r = r.with_header("Sec-Fetch-Site", site);
            }
            assert_eq!(s.handle(&r).status, want, "Origin {origin:?}, Sec-Fetch-Site {site:?}");
        }
        assert_eq!(f.state().commits.len(), 1, "want only the same-origin commit");
    }

    /// Groups come from the sign-in: before it acts, the UI has authentik check
    /// them again, through a sign-in no older than FRESH_TTL.
    #[test]
    fn stale_sign_in_goes_back_through_authentik() {
        let (s, p, f, _k) = new_customer_server();
        let old = session_for(&s, &["customer-admins"], now() - FRESH_TTL - 60);
        let resp = get(&s, "/namespaces", &[&old]);
        assert_eq!((resp.status, location(&resp)), (303, "/login?next=%2Fnamespaces"), "GET");
        let resp = post(&s, "/namespaces", "name=web", UI_ORIGIN, &old);
        assert_eq!((resp.status, location(&resp)), (303, "/login?next=%2Fnamespaces"), "POST");
        assert!(f.state().commits.is_empty());
        // The sign-in comes back to the namespaces page.
        let resp = get(&s, "/login?next=%2Fnamespaces", &[]);
        let flow = crate::testing::cookie(&resp, FLOW_COOKIE).unwrap();
        let q = form::parse_query(location(&resp).split_once('?').unwrap().1);
        let code = p.authorize(&q);
        let resp = get(
            &s,
            &format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))),
            &[&flow],
        );
        assert_eq!((resp.status, location(&resp)), (303, "/namespaces"), "callback");
        let sess = crate::testing::cookie(&resp, SESSION_COOKIE).unwrap();
        assert_eq!(get(&s, "/namespaces", &[&sess]).status, 200, "after sign-in");
    }

    #[test]
    fn login_ignores_another_next() {
        let (s, p) = new_server();
        let resp = get(&s, "/login?next=https%3A%2F%2Fevil.example%2F", &[]);
        let flow = crate::testing::cookie(&resp, FLOW_COOKIE).unwrap();
        let q = form::parse_query(location(&resp).split_once('?').unwrap().1);
        let code = p.authorize(&q);
        let resp = get(
            &s,
            &format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))),
            &[&flow],
        );
        assert_eq!(location(&resp), "/");
    }

    #[test]
    fn without_flux_status() {
        let (mut s, _p, _f, _k) = new_customer_server();
        if let Some(c) = &mut s.cfg.customer {
            c.kube.url = "https://127.0.0.1:1".into();
        }
        let c = session_for(&s, &["customer-admins"], now());
        let resp = get(&s, "/namespaces", &[&c]);
        let b = body(&resp);
        assert!(
            resp.status == 200 && b.contains("c-shop") && b.contains("Flux's status cannot be read"),
            "{}:\n{b}",
            resp.status
        );
    }

    #[test]
    fn create_while_forgejo_is_down() {
        let (s, _p, f, _k) = new_customer_server();
        f.state().down = true;
        let c = session_for(&s, &["customer-admins"], now());
        let resp = post(&s, "/namespaces", "name=web", UI_ORIGIN, &c);
        let b = body(&resp);
        assert!(resp.status == 502 && b.contains("cannot be reached"), "{}:\n{b}", resp.status);
    }

    /// The attributes of every <a> a page renders, as (href, target, rel).
    fn anchors(page: &str) -> Vec<(String, String, String)> {
        fn attr(tag: &str, name: &str) -> String {
            let key = format!(" {name}=\"");
            tag.split_once(&key).and_then(|(_, r)| r.split_once('"')).map(|(v, _)| v.to_string()).unwrap_or_default()
        }
        page.split("<a ")
            .skip(1)
            .map(|rest| {
                let tag = format!(" {}", rest.split('>').next().unwrap_or(""));
                (attr(&tag, "href"), attr(&tag, "target"), attr(&tag, "rel"))
            })
            .collect()
    }

    fn refreshes(page: &str) -> bool {
        page.contains("http-equiv=\"refresh\"")
    }

    fn has_form_or_input(page: &str) -> bool {
        ["<form", "<input", "<select", "<textarea", "<button"].iter().any(|t| page.contains(t))
    }

    /// The page with the form never reloads itself, in any
    /// state of Flux, so a person typing never loses the text; while Flux
    /// works, it offers a plain "Check again" and the page that follows it.
    #[test]
    fn the_page_with_the_form_never_refreshes() {
        let (s, _p, _f, k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        assert_eq!(post(&s, "/namespaces", "name=web", UI_ORIGIN, &c).status, 303);
        for (state, kustomization) in
            [("refused", None), ("pending", Some(KUSTOMIZATION_PENDING)), ("applied", Some(KUSTOMIZATION_APPLIED))]
        {
            if let Some(json) = kustomization {
                k.set_kustomization(json);
            }
            for target in ["/namespaces", "/namespaces?created=c-web&commit=0123456"] {
                let b = body(&get(&s, target, &[&c]));
                assert!(b.contains(r#"<form method="post" action="/namespaces""#) && b.contains(r#"name="name""#));
                assert!(!refreshes(&b), "{state} {target}: the page with the form carries a refresh:\n{b}");
            }
        }
        // Still pending: the saved notice and the state are shown, with the
        // two ways to follow it, neither of which reloads the form page.
        k.set_kustomization(KUSTOMIZATION_PENDING);
        let b = body(&get(&s, "/namespaces?created=c-web&commit=0123456", &[&c]));
        assert!(b.contains("<strong>c-web</strong> was saved (commit 0123456)"), "{b}");
        assert!(b.contains("Waiting for Flux") && b.contains("Flux has not applied it yet"), "{b}");
        let hrefs: Vec<String> = anchors(&b).into_iter().map(|a| a.0).collect();
        assert!(
            hrefs.contains(&"/namespaces?created=c-web&amp;commit=0123456".to_string()),
            "no Check again: {hrefs:?}"
        );
        assert!(hrefs.contains(&"/namespaces/status?ns=c-web".to_string()), "no link to the status page: {hrefs:?}");
        assert!(b.contains(">Check again</a>"), "{b}");
        // Applied: nothing left to follow.
        k.set_kustomization(KUSTOMIZATION_APPLIED);
        let b = body(&get(&s, "/namespaces?created=c-web&commit=0123456", &[&c]));
        assert!(b.contains("Flux has applied the latest commit") && !b.contains("Check again"), "{b}");
        // The redirect after the POST is the same as before: no resubmission.
        let resp = post(&s, "/namespaces", "name=web2", UI_ORIGIN, &c);
        assert_eq!((resp.status, location(&resp)), (303, "/namespaces?created=c-web2&commit=0123456"));
    }

    /// The status page is the one that reloads, and it has nothing to type
    /// into, nor even a button, until it stops.
    #[test]
    fn the_status_page_refreshes_until_flux_applied_or_refused() {
        let (s, _p, _f, k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        assert_eq!(post(&s, "/namespaces", "name=web", UI_ORIGIN, &c).status, 303);
        let status = "/namespaces/status?ns=c-web";

        k.set_kustomization(KUSTOMIZATION_PENDING);
        let resp = get(&s, status, &[&c]);
        let b = body(&resp);
        assert_eq!(resp.status, 200, "{b}");
        assert!(b.contains(r#"<meta http-equiv="refresh" content="10">"#), "pending: no refresh:\n{b}");
        assert!(!has_form_or_input(&b), "the refreshing page holds a form or an input:\n{b}");
        assert!(b.contains("c-web") && b.contains("Waiting for Flux"), "{b}");
        assert!(b.contains("Flux has not applied it yet"), "{b}");

        k.set_kustomization(KUSTOMIZATION_APPLIED);
        let b = body(&get(&s, status, &[&c]));
        assert!(!refreshes(&b), "applied: still refreshes:\n{b}");
        assert!(b.contains("Applied") && anchors(&b).iter().any(|a| a.0 == "/namespaces"), "{b}");

        // Refused: Ready False (the default fake), the message shown, no reload.
        k.set_kustomization(crate::testing::customer::KUSTOMIZATION);
        let b = body(&get(&s, status, &[&c]));
        assert!(!refreshes(&b), "refused: still refreshes:\n{b}");
        assert!(b.contains("denied request") && b.contains("Not applied"), "{b}");
        assert!(anchors(&b).iter().any(|a| a.0 == "/namespaces"), "{b}");

        // A name that is not in the repository, or not a name at all, never
        // makes the page wait for something that cannot come, nor is echoed.
        k.set_kustomization(KUSTOMIZATION_PENDING);
        let b = body(&get(&s, "/namespaces/status?ns=c-nothere", &[&c]));
        assert!(!refreshes(&b), "waits for a namespace that is not in the repository:\n{b}");
        for ns in ["c-Web", "<script>", ""] {
            let b = body(&get(&s, &format!("/namespaces/status?ns={}", form::query_escape(ns)), &[&c]));
            assert!(!b.contains("<script>") && !b.contains("c-Web"), "{ns:?} echoed:\n{b}");
        }

        // Flux's status unreadable: the page cannot tell, so it stops.
        let (mut s2, _p2, _f2, _k2) = new_customer_server();
        if let Some(cu) = &mut s2.cfg.customer {
            cu.kube.url = "https://127.0.0.1:1".into();
        }
        let c2 = session_for(&s2, &["customer-admins"], now());
        let b = body(&get(&s2, "/namespaces/status?ns=c-shop", &[&c2]));
        assert!(!refreshes(&b) && b.contains("Flux's status cannot be read"), "{b}");
    }

    /// The saved notice reads the state of the namespace it names: one Flux
    /// has applied is not shown as pending because another is.
    #[test]
    fn the_saved_notice_follows_the_state_of_its_own_namespace() {
        let (s, _p, _f, k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        assert_eq!(post(&s, "/namespaces", "name=web", UI_ORIGIN, &c).status, 303);
        k.set_kustomization(KUSTOMIZATION_PENDING);
        // c-shop is applied; c-web (just saved) is not.
        let notice = |created: &str| {
            let b = body(&get(&s, &format!("/namespaces?created={created}&commit=0123456"), &[&c]));
            let from = b.find("<p class=\"notice\"").expect(&b);
            b[from..].split("</p>").next().unwrap_or_default().to_string()
        };
        let n = notice("c-shop");
        assert!(n.contains("Its state is shown below.") && !n.contains("within a minute or two"), "{n}");
        let n = notice("c-web");
        assert!(
            n.contains("Flux applies it within a minute or two") && !n.contains("Its state is shown below."),
            "{n}"
        );
    }

    /// The status page that follows no namespace (the link on the namespaces
    /// page when nothing was just created) speaks of the latest commit: it
    /// never says something was saved, and has no subject missing.
    #[test]
    fn the_status_page_without_a_namespace_speaks_of_the_latest_commit() {
        let (s, _p, _f, k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        // A commit Flux has not applied, made earlier, not by this visitor now.
        assert_eq!(post(&s, "/namespaces", "name=web", UI_ORIGIN, &c).status, 303);
        let status = "/namespaces/status";

        k.set_kustomization(KUSTOMIZATION_PENDING);
        let b = body(&get(&s, status, &[&c]));
        assert!(refreshes(&b), "pending: no refresh:\n{b}");
        assert!(
            b.contains(
                "Flux has not applied the latest commit yet. This page reloads every 10 seconds and stops when \
                 Flux has applied or refused it."
            ),
            "{b}"
        );
        assert!(!b.contains("was saved"), "{b}");

        k.set_kustomization(crate::testing::customer::KUSTOMIZATION);
        let b = body(&get(&s, status, &[&c]));
        assert!(!refreshes(&b), "refused: still refreshes:\n{b}");
        assert!(
            b.contains("Flux has not applied the latest commit and reports a problem; its message is below."),
            "{b}"
        );
        assert!(!b.contains("was saved") && !b.contains("Flux has not applied and"), "{b}");
    }

    /// The status page opens to who may open the namespaces page, and to no
    /// one else; it never acts (a POST is not a route).
    #[test]
    fn the_status_page_has_the_namespaces_authorisation() {
        let (s, _p, f, _k) = new_customer_server();
        let status = "/namespaces/status?ns=c-shop";
        // Signed out, and a sign-in older than FRESH_TTL, go through authentik.
        let resp = get(&s, status, &[]);
        assert_eq!((resp.status, location(&resp)), (303, "/login?next=%2Fnamespaces"), "signed out");
        let old = session_for(&s, &["customer-admins"], now() - FRESH_TTL - 60);
        let resp = get(&s, status, &[&old]);
        assert_eq!((resp.status, location(&resp)), (303, "/login?next=%2Fnamespaces"), "stale");
        // Signed in without the right: not even that the page exists.
        for groups in [&["customer-developers"][..], &["customer-viewers"], &["mainbus-vpn-users"], &[]] {
            let c = session_for(&s, groups, now());
            let resp = get(&s, status, &[&c]);
            assert_eq!(resp.status, 404, "{groups:?}");
            assert!(!body(&resp).contains("c-shop") && !body(&resp).contains("Flux"), "{groups:?}");
        }
        for group in ["customer-admins", "mainbus-admins"] {
            let c = session_for(&s, &[group], now());
            assert_eq!(get(&s, status, &[&c]).status, 200, "{group}");
            assert_eq!(post(&s, "/namespaces/status", "name=web", UI_ORIGIN, &c).status, 404, "{group} POST");
            assert_eq!(get(&s, "/namespaces/status/x", &[&c]).status, 404, "{group} subpath");
        }
        // Without the customer layer there is nothing to show, for anyone.
        let (s0, _p0) = new_server();
        let c = session_for(&s0, &["customer-admins"], now());
        assert_eq!(get(&s0, status, &[&c]).status, 404, "no customer layer");
        assert!(f.state().commits.is_empty());
    }

    /// The header names the user name, never the real name
    /// ("Ada Lovelace"), on every page that shows it; the real name is
    /// the fallback only when the user name is empty.
    #[test]
    fn the_header_shows_the_user_name() {
        let (s, _p, _f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        for target in ["/", "/support", "/namespaces", "/namespaces/status?ns=c-shop", "/nope"] {
            let b = body(&get(&s, target, &[&c]));
            if target != "/nope" {
                assert!(b.contains(r#"Signed in as <strong>ada</strong>"#), "{target}: {b}");
            }
            assert!(!b.contains("Ada Lovelace"), "{target} shows the real name:\n{b}");
        }
        let sess = Session {
            sub: "u1".into(),
            name: "Ada Lovelace".into(),
            username: String::new(),
            groups: Some(vec!["customer-admins".into()]),
            auth_time: now(),
            expiry: now() + 3600,
            ..Default::default()
        };
        let c =
            SetCookie { name: SESSION_COOKIE.into(), value: sign(&s.cfg.session_secret, &sess), ..Default::default() };
        let b = body(&get(&s, "/", &[&c]));
        assert!(b.contains("Signed in as <strong>Ada Lovelace</strong>"), "no fallback to the name:\n{b}");
    }

    /// Every link that leaves the UI for a tool opens a new
    /// tab, without opener or referrer; every link to the UI's own pages
    /// stays in the tab. The mail link is neither: it opens the mail program.
    #[test]
    fn tools_open_in_a_new_tab_and_the_ui_stays_in_its_own() {
        let (s, _p, _f, _k) = new_customer_server();
        let c = session_for(&s, &["customer-admins"], now());
        let mut external = 0;
        let mut internal = 0;
        for (target, signed_in) in [
            ("/", true),
            ("/support", true),
            ("/support", false),
            ("/namespaces", true),
            ("/namespaces?created=c-web&commit=0123456", true),
            ("/namespaces/status?ns=c-shop", true),
            ("/nope", false),
            ("/static/", false),
        ] {
            let cookies: Vec<&SetCookie> = if signed_in { vec![&c] } else { vec![] };
            let b = body(&get(&s, target, &cookies));
            for (href, tgt, rel) in anchors(&b) {
                let at = format!("{target} (signed in {signed_in}): href {href:?}");
                if href.starts_with("https://") || href.starts_with("http://") {
                    external += 1;
                    assert_eq!(tgt, "_blank", "{at}: a tool must open in a new tab");
                    let rels: Vec<&str> = rel.split_whitespace().collect();
                    assert!(rels.contains(&"noopener") && rels.contains(&"noreferrer"), "{at}: rel {rel:?}");
                } else {
                    internal += 1;
                    assert!(tgt.is_empty(), "{at}: the UI's own link has target {tgt:?}");
                    assert!(!rel.contains("noopener"), "{at}: rel {rel:?}");
                    assert!(
                        href.starts_with('/')
                            || href.starts_with('#')
                            || href.starts_with("mailto:")
                            || !href.contains(':'),
                        "{at}"
                    );
                }
            }
        }
        assert!(external > 0 && internal > 0, "no links seen: {external} external, {internal} internal");
        // The home page: the six tool tiles and the support repository.
        let b = body(&get(&s, "/", &[&c]));
        let tabs: Vec<String> = anchors(&b).into_iter().filter(|a| a.1 == "_blank").map(|a| a.0).collect();
        for want in [
            "https://auth.example.test/if/user/",
            "https://git.example.test/",
            "https://console.example.test/",
            "https://grafana.example.test/",
            "https://pass.example.test/",
            "https://vpn.example.test/",
            "https://git.example.test/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport",
        ] {
            assert!(tabs.contains(&want.to_string()), "{want} does not open in a new tab: {tabs:?}");
        }
        assert_eq!(tabs.len(), 7, "{tabs:?}");
        // The sign-out form stays in the tab.
        assert!(b.contains(r#"<form method="post" action="/logout">"#));
    }
}
