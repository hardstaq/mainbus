//! The backups pages (on ADR-0045): a customer
//! namespace's claims, volume snapshots, databases and archives, and four
//! forms that create something new: a snapshot, a claim restored from one, a
//! database, a database restored to a point in time.
//!
//! The UI adds no power. Every call about a customer namespace and at the
//! cluster scope carries the signed-in person's own token, their authentik ID
//! token kept from the sign-in in the sealed cookie KUBE_COOKIE (cookie.rs):
//! RBAC, ADR-0045's admission policies, CloudNativePG's webhook and the quota
//! judge the person. The UI's ServiceAccount token reads Longhorn's objects
//! in longhorn-system only (crate::backups::model). The token is never
//! logged, never in a URL, never in a page.
//!
//! Who: members of BACKUP_GROUPS see the link and the pages (404 for anyone
//! else, as the namespaces page); namespace by namespace the API server
//! decides (crate::backups::permissions). A write is shown first as YAML
//! with the cluster's own dry-run verdict, then applied as create-only POSTs;
//! a refusal is shown verbatim.

use super::backup_pages as bp;
use super::cookie::{self, KUBE_COOKIE, KubeToken, Session};
use super::namespaces::namespace_param;
use super::pages::{self, Page};
use super::{SESSION_TTL, Server};
use crate::backups::api::dns_label;
use crate::backups::rules::FORM;
use crate::backups::{
    self as lib, Api, ApiError, Cred, DatabaseForm, FieldError, Outcome, Overview, Permissions, PitrForm,
    RestoreClaimForm, SnapshotForm,
};
use crate::http::{Request, Response};
use serde_json::{Value, json};
use std::time::{Duration, Instant};

/// What the backups pages need (Config.backups): the API server with the
/// cluster's CA, the UI's ServiceAccount token file (Longhorn only), and
/// Grafana's host for the Customer backups dashboard ("" for no link).
pub struct Backups {
    pub api: Api,
    pub sa_token_file: String,
    pub grafana_host: String,
}

/// The authentik groups that see the backups pages: the customer's
/// admins and developers.
/// Namespace by namespace the API server decides the rest.
pub const BACKUP_GROUPS: [&str; 2] = ["customer-admins", "customer-developers"];

/// The operator's groups, bound cluster-wide (platform/cluster-access): the
/// API server refuses a mainbus-ui token that carries one (refused_groups of
/// the client's line in ansible/roles/cluster_access/defaults/main.yml), so
/// no token the UI holds is ever worth more than a customer's. Their
/// members never get the pages or the token cookie, even with a backups
/// group too; they use kubectl and Headlamp.
pub const REFUSED_GROUPS: [&str; 2] = ["mainbus-admins", "mainbus-viewers"];

/// A page with a form opens only with at least this much of the token left
/// (seconds), so a form is never filled in for a token about to expire.
pub const FORM_MARGIN: i64 = 600;

/// A sign-in younger than this (seconds) is not sent through authentik again
/// for want of a token: another sign-in would bring the same, so the page
/// says why instead of looping.
pub const FRESH_SIGN_IN: i64 = 60;

/// How often the overview reloads itself while something is pending.
pub const REFRESH: u32 = 15;

/// How long the calls to the API server may take for one page.
const BACKEND_TIMEOUT: Duration = Duration::from_secs(20);

/// The kinds an applied notice may name: what the forms create.
const APPLIED_KINDS: [&str; 5] =
    ["VolumeSnapshot", "PersistentVolumeClaim", "ObjectStore", "Cluster", "ScheduledBackup"];

/// The four forms.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Action {
    Snapshot,
    RestoreClaim,
    Database,
    RestoreDatabase,
}

impl Action {
    /// Its path segment under /backups/<ns>/.
    pub fn segment(self) -> &'static str {
        match self {
            Action::Snapshot => "snapshot",
            Action::RestoreClaim => "restore-claim",
            Action::Database => "database",
            Action::RestoreDatabase => "restore-database",
        }
    }

    fn from_segment(s: &str) -> Option<Action> {
        [Action::Snapshot, Action::RestoreClaim, Action::Database, Action::RestoreDatabase]
            .into_iter()
            .find(|a| a.segment() == s)
    }

    /// The query parameter a link to the form names its subject with.
    pub fn hint_key(self) -> &'static str {
        match self {
            Action::Snapshot => "claim",
            Action::RestoreClaim => "snapshot",
            Action::Database => "",
            Action::RestoreDatabase => "source",
        }
    }

    /// Each form shows only if the API server allows its own creations.
    pub fn allowed(self, may: &Permissions) -> bool {
        match self {
            Action::Snapshot => may.snapshot,
            Action::RestoreClaim => may.restore_claim,
            Action::Database => may.create_database,
            Action::RestoreDatabase => may.restore_database,
        }
    }

    pub fn title(self) -> &'static str {
        match self {
            Action::Snapshot => "Snapshot a volume",
            Action::RestoreClaim => "Restore a snapshot into a new claim",
            Action::Database => "Create a database",
            Action::RestoreDatabase => "Restore a database to a point in time",
        }
    }
}

/// A form's values, as typed.
#[derive(Clone, Debug, PartialEq)]
pub enum Form {
    Snapshot(SnapshotForm),
    RestoreClaim(RestoreClaimForm),
    Database(DatabaseForm),
    Pitr(PitrForm),
}

impl Form {
    fn defaults(a: Action, ov: &Overview, now: i64, hint: &str) -> Form {
        match a {
            Action::Snapshot => Form::Snapshot(SnapshotForm::defaults(ov, now, hint)),
            Action::RestoreClaim => Form::RestoreClaim(RestoreClaimForm::defaults(ov, now, hint)),
            Action::Database => Form::Database(DatabaseForm::defaults(ov, now, hint)),
            Action::RestoreDatabase => Form::Pitr(PitrForm::defaults(ov, now, hint)),
        }
    }

    fn from_pairs(a: Action, p: &[(String, String)]) -> Form {
        match a {
            Action::Snapshot => Form::Snapshot(SnapshotForm::from_pairs(p)),
            Action::RestoreClaim => Form::RestoreClaim(RestoreClaimForm::from_pairs(p)),
            Action::Database => Form::Database(DatabaseForm::from_pairs(p)),
            Action::RestoreDatabase => Form::Pitr(PitrForm::from_pairs(p)),
        }
    }

    pub fn action(&self) -> Action {
        match self {
            Form::Snapshot(_) => Action::Snapshot,
            Form::RestoreClaim(_) => Action::RestoreClaim,
            Form::Database(_) => Action::Database,
            Form::Pitr(_) => Action::RestoreDatabase,
        }
    }

    /// The objects in apply order, or what the cluster would refuse.
    pub fn check(&self, ov: &Overview, now: i64) -> Result<Vec<Value>, Vec<FieldError>> {
        match self {
            Form::Snapshot(f) => f.check(ov, now),
            Form::RestoreClaim(f) => f.check(ov, now),
            Form::Database(f) => f.check(ov, now),
            Form::Pitr(f) => f.check(ov, now),
        }
    }

    /// The values as the form sends them (its HTML names), for the hidden
    /// fields of a preview.
    pub fn pairs(&self) -> Vec<(&'static str, String)> {
        match self {
            Form::Snapshot(f) => vec![("claim", f.claim.clone()), ("name", f.name.clone())],
            Form::RestoreClaim(f) => vec![
                ("snapshot", f.snapshot.clone()),
                ("name", f.name.clone()),
                ("storage_class", f.storage_class.clone()),
                ("size", f.size_gi.clone()),
            ],
            Form::Database(f) => vec![
                ("name", f.name.clone()),
                ("instances", f.instances.clone()),
                ("size", f.size_gi.clone()),
                ("retention", f.retention_days.clone()),
            ],
            Form::Pitr(f) => vec![
                ("source", f.source.clone()),
                ("name", f.name.clone()),
                ("target_time", f.target_time.clone()),
                ("instances", f.instances.clone()),
                ("size", f.size_gi.clone()),
                ("daily_backup", if f.daily_backup { "on".to_string() } else { String::new() }),
            ],
        }
    }

    /// Whether the objects may be sent: a database needs the Secret
    /// db-backup, the operator's key, which the UI never makes.
    pub fn apply_allowed(&self, ov: &Overview) -> bool {
        match self {
            Form::Database(_) => DatabaseForm::apply_allowed(ov),
            _ => true,
        }
    }
}

/// The additional data of the token cookie: one session of one person.
fn bind(u: &Session) -> String {
    format!("{}:{}", u.sub, u.auth_time)
}

pub(super) fn login(req: &Request, next: &str) -> Response {
    Response::redirect(req, &format!("/login?next={}", crate::form::query_escape(next)), 303)
}

/// The pairs of a form body, none for another content type.
fn post_pairs(req: &Request) -> Vec<(String, String)> {
    let media = req.header("Content-Type").split(';').next().unwrap_or("").trim().to_ascii_lowercase();
    if media != "application/x-www-form-urlencoded" {
        return Vec::new();
    }
    crate::form::parse_query(&String::from_utf8_lossy(&req.body))
}

/// The objects an applied notice names, "<Kind>/<name>" separated by
/// commas; nothing at all if any part is not a kind the forms create and a
/// name, so a crafted link puts nothing in the page.
pub(super) fn applied_param(s: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    if s.is_empty() {
        return out;
    }
    for item in s.split(',') {
        match item.split_once('/') {
            Some((k, n)) if APPLIED_KINDS.contains(&k) && dns_label(n) => out.push((k.to_string(), n.to_string())),
            _ => return Vec::new(),
        }
    }
    if out.len() > APPLIED_KINDS.len() { Vec::new() } else { out }
}

/// What passed the guard: the configuration, the session and the token.
struct Signed<'a> {
    b: &'a Backups,
    user: Session,
    token: KubeToken,
}

impl Server {
    pub(super) fn may_backup(&self, u: Option<&Session>) -> bool {
        let (Some(_), Some(u)) = (&self.cfg.backups, u) else {
            return false;
        };
        let groups = u.groups.as_deref().unwrap_or_default();
        let has = |set: &[&str]| set.iter().any(|g| groups.iter().any(|x| x == g));
        has(&BACKUP_GROUPS) && !has(&REFUSED_GROUPS)
    }

    /// The token cookie for a new session, as (value, Max-Age): only for the
    /// backups groups, while the token is valid, bound to the session.
    /// None when it would not fit in a cookie (the pages then say so).
    pub(super) fn kube_cookie(&self, sess: &Session, id_token: &str, exp: i64, now: i64) -> Option<(String, i64)> {
        if !self.may_backup(Some(sess)) || id_token.is_empty() {
            return None;
        }
        let ttl = (exp - now).min(SESSION_TTL);
        if ttl <= 0 {
            return None;
        }
        let t = KubeToken { token: id_token.to_string(), exp };
        match cookie::seal(&self.cfg.session_secret, &t, &bind(sess)) {
            Some(v) => Some((v, ttl)),
            None => {
                self.cfg.log.warn(
                    "backups: the sign-in token is too large for a cookie",
                    &[("user", json!(sess.username)), ("bytes", json!(id_token.len()))],
                );
                None
            }
        }
    }

    /// Who may see the page, with a token valid for at least margin
    /// seconds more. Signed out, or without such a token: through authentik
    /// to next, unless the sign-in has only just happened (no loop).
    fn backups_guard(&self, req: &Request, next: &str, margin: i64) -> Result<Signed<'_>, Response> {
        let Some(b) = &self.cfg.backups else {
            return Err(self.not_found());
        };
        let Some(user) = self.current_user(req) else {
            return Err(login(req, next));
        };
        // Nothing to see for everyone else, not even that the page exists.
        if !self.may_backup(Some(&user)) {
            return Err(self.not_found());
        }
        if req.method == "POST" && !self.same_origin(req) {
            return Err(self.render(
                403,
                pages::error,
                Page {
                    title: "Refused",
                    user: Some(&user),
                    message: "This form was sent from another site. Open the backups page and try again.",
                    ..Default::default()
                },
            ));
        }
        let now = (self.now)();
        let token = req.cookie(KUBE_COOKIE).and_then(|v| cookie::open(&self.cfg.session_secret, &v, &bind(&user), now));
        match token {
            Some(t) if t.exp - now >= margin => Ok(Signed { b, user, token: t }),
            t if now - user.auth_time < FRESH_SIGN_IN => Err(self.no_token(&user, t.is_some())),
            _ => Err(login(req, next)),
        }
    }

    /// Right after a sign-in that left no usable token.
    fn no_token(&self, user: &Session, short: bool) -> Response {
        let message = if short {
            "Your sign-in's Kubernetes token is valid for less than 10 more minutes, too little to fill in a form. \
             Use Headlamp or kubectl for this; if it persists, contact support."
        } else {
            "Your sign-in gave the MainBus UI no Kubernetes token it can keep: it is too large for a cookie. Use \
             Headlamp or kubectl for backups; if it persists, contact support."
        };
        self.render(
            503,
            pages::error,
            Page { title: "Backups unavailable", user: Some(user), message, ..Default::default() },
        )
    }

    /// The API server did not accept the person's token (401).
    fn unauthorized(&self, user: &Session, ns: &str) -> Response {
        self.cfg.log.warn(
            "backups: the Kubernetes API did not accept the sign-in",
            &[("user", json!(user.username)), ("namespace", json!(ns))],
        );
        self.render_backups(401, user, "Not accepted by Kubernetes", &bp::unauthorized(ns), 0)
    }

    /// No answer, or an error that is not about the person (5xx, a timeout).
    fn unreachable(&self, user: &Session, ns: &str, e: &ApiError) -> Response {
        self.cfg.log.warn(
            "backups: the Kubernetes API failed",
            &[("user", json!(user.username)), ("namespace", json!(ns)), ("err", json!(e.to_string()))],
        );
        let message = format!(
            "The Kubernetes API cannot be read right now, so nothing was changed ({e}). Try again in a minute; if \
             it persists, contact support."
        );
        self.render(
            502,
            pages::error,
            Page { title: "Kubernetes unavailable", user: Some(user), message: &message, ..Default::default() },
        )
    }

    fn render_backups(&self, status: u16, user: &Session, title: &str, html: &str, refresh: u32) -> Response {
        self.render(status, pages::content, Page { title, user: Some(user), html, refresh, ..Default::default() })
    }

    /// GET /backups: the person's customer namespaces that pass the gate,
    /// and who the API server takes them for.
    pub(super) fn backups_list(&self, req: &Request) -> Response {
        let s = match self.backups_guard(req, "/backups", 0) {
            Ok(s) => s,
            Err(r) => return r,
        };
        let person = Cred::Person(&s.token.token);
        let deadline = Instant::now() + BACKEND_TIMEOUT;
        let mut errors = Vec::new();
        let me = match s.b.api.who_am_i(&person, deadline) {
            Ok(u) => Some(u),
            Err(e) if e.status == 401 => return self.unauthorized(&s.user, ""),
            Err(e) => {
                errors.push(format!("Kubernetes could not say who you are: {e}"));
                None
            }
        };
        let mut names = Vec::new();
        match lib::customer_namespaces(&s.b.api, &person, deadline) {
            Ok(all) => {
                for ns in all {
                    match lib::permissions(&s.b.api, &person, &ns, deadline) {
                        Ok(p) if p.any() => names.push(ns),
                        Ok(_) => {}
                        Err(e) if e.status == 401 => return self.unauthorized(&s.user, &ns),
                        Err(e) => errors.push(format!("Could not read your permissions in {ns}: {e}")),
                    }
                }
            }
            Err(e) if e.status == 401 => return self.unauthorized(&s.user, ""),
            Err(e) if e.status == 403 => errors.push("Your account may not list the customer namespaces.".to_string()),
            Err(e) => errors.push(format!("Could not list the customer namespaces: {e}")),
        }
        self.render_backups(200, &s.user, "Backups", &bp::list(me.as_ref(), &names, &errors), 0)
    }

    /// Everything under /backups/: a namespace's overview and its four
    /// forms. Any other path, method or namespace name: 404.
    pub(super) fn backups_page(&self, req: &Request) -> Response {
        let rest = req.path.strip_prefix("/backups/").unwrap_or("");
        let mut segs = rest.split('/');
        let ns = segs.next().unwrap_or("");
        let action = segs.next();
        if segs.next().is_some() {
            return self.not_found();
        }
        let Some(ns) = namespace_param(ns.to_string()) else {
            return self.not_found();
        };
        let get = req.method == "GET" || req.method == "HEAD";
        match (get, req.method.as_str(), action.map(Action::from_segment)) {
            (true, _, None) => self.overview_page(req, &ns),
            (true, _, Some(Some(a))) => self.form_get(req, &ns, a),
            (_, "POST", Some(Some(a))) => self.form_post(req, &ns, a),
            _ => self.not_found(),
        }
    }

    /// The per-namespace gate (the API server's answer to the person's
    /// reviews), then the overview.
    fn namespace_overview(&self, s: &Signed, ns: &str, now: i64) -> Result<Overview, Response> {
        let person = Cred::Person(&s.token.token);
        let deadline = Instant::now() + BACKEND_TIMEOUT;
        match lib::permissions(&s.b.api, &person, ns, deadline) {
            Ok(p) if p.any() => {}
            Ok(_) => return Err(self.not_found()),
            Err(e) if e.status == 401 => return Err(self.unauthorized(&s.user, ns)),
            Err(e) => return Err(self.unreachable(&s.user, ns, &e)),
        }
        let sa = (!s.b.sa_token_file.is_empty()).then(|| Cred::ServiceAccount(&s.b.sa_token_file));
        let ov = lib::overview(&s.b.api, &person, sa.as_ref(), ns, now, deadline);
        if ov.unauthorized {
            return Err(self.unauthorized(&s.user, ns));
        }
        Ok(ov)
    }

    /// GET /backups/<ns>: no form on it, so it may reload itself while
    /// something is pending.
    fn overview_page(&self, req: &Request, ns: &str) -> Response {
        let s = match self.backups_guard(req, &format!("/backups/{ns}"), 0) {
            Ok(s) => s,
            Err(r) => return r,
        };
        let now = (self.now)();
        let ov = match self.namespace_overview(&s, ns, now) {
            Ok(ov) => ov,
            Err(r) => return r,
        };
        let applied = applied_param(&req.query_value("applied"));
        let refresh = if ov.pending() { REFRESH } else { 0 };
        let dashboard = lib::dashboard_url(&s.b.grafana_host, ns);
        let html = bp::overview(&ov, now, dashboard.as_deref(), &applied, refresh);
        self.render_backups(200, &s.user, &format!("Backups of {ns}"), &html, refresh)
    }

    fn render_form(
        &self,
        status: u16,
        user: &Session,
        ov: &Overview,
        f: &Form,
        errors: &[FieldError],
        now: i64,
    ) -> Response {
        self.render_backups(status, user, f.action().title(), &bp::form(f, errors, ov, now), 0)
    }

    /// GET of a form: its defaults, from the link's subject.
    fn form_get(&self, req: &Request, ns: &str, a: Action) -> Response {
        let s = match self.backups_guard(req, &format!("/backups/{ns}"), FORM_MARGIN) {
            Ok(s) => s,
            Err(r) => return r,
        };
        let now = (self.now)();
        let ov = match self.namespace_overview(&s, ns, now) {
            Ok(ov) => ov,
            Err(r) => return r,
        };
        if !a.allowed(&ov.may) {
            return self.not_found();
        }
        let key = a.hint_key();
        let hint = if key.is_empty() { String::new() } else { req.query_value(key) };
        self.render_form(200, &s.user, &ov, &Form::defaults(a, &ov, now, &hint), &[], now)
    }

    /// POST of a form: step preview (checks and the dry run), apply (the
    /// creates), anything else the form again with its values.
    fn form_post(&self, req: &Request, ns: &str, a: Action) -> Response {
        let s = match self.backups_guard(req, &format!("/backups/{ns}"), 0) {
            Ok(s) => s,
            Err(r) => return r,
        };
        let now = (self.now)();
        let ov = match self.namespace_overview(&s, ns, now) {
            Ok(ov) => ov,
            Err(r) => return r,
        };
        if !a.allowed(&ov.may) {
            return self.not_found();
        }
        let pairs = post_pairs(req);
        let f = Form::from_pairs(a, &pairs);
        match crate::form::get(&pairs, "step") {
            "preview" => self.preview(&s, &ov, &f, now),
            "apply" => self.apply_form(req, &s, &ov, &f, now),
            _ => self.render_form(200, &s.user, &ov, &f, &[], now),
        }
    }

    fn preview(&self, s: &Signed, ov: &Overview, f: &Form, now: i64) -> Response {
        let objects = match f.check(ov, now) {
            Ok(o) => o,
            Err(errors) => return self.render_form(422, &s.user, ov, f, &errors, now),
        };
        let deadline = Instant::now() + BACKEND_TIMEOUT;
        let verdicts = lib::apply(&s.b.api, &Cred::Person(&s.token.token), &objects, true, deadline);
        if verdicts.iter().any(|o| matches!(&o.result, Some(Err(e)) if e.status == 401)) {
            return self.unauthorized(&s.user, &ov.namespace);
        }
        let html = bp::preview(f, &objects, &verdicts, f.apply_allowed(ov));
        self.render_backups(200, &s.user, &format!("Preview: {}", f.action().title()), &html, 0)
    }

    fn apply_form(&self, req: &Request, s: &Signed, ov: &Overview, f: &Form, now: i64) -> Response {
        // Checked again against the namespace as it is now: a name taken
        // since the preview is refused here, before anything is sent.
        let objects = match f.check(ov, now) {
            Ok(o) => o,
            Err(errors) => return self.render_form(422, &s.user, ov, f, &errors, now),
        };
        if !f.apply_allowed(ov) {
            let e = FieldError { field: FORM, message: bp::NO_KEY.to_string() + " Nothing was sent." };
            return self.render_form(422, &s.user, ov, f, &[e], now);
        }
        let ns = &ov.namespace;
        let deadline = Instant::now() + BACKEND_TIMEOUT;
        let outcomes = lib::apply(&s.b.api, &Cred::Person(&s.token.token), &objects, false, deadline);
        let names = |pick: &dyn Fn(&Outcome) -> bool| -> Vec<String> {
            outcomes.iter().filter(|o| pick(o)).map(|o| format!("{}/{}", o.kind, o.name)).collect()
        };
        let created = names(&|o| matches!(o.result, Some(Ok(()))));
        let refusal = outcomes.iter().find_map(|o| match &o.result {
            Some(Err(e)) => Some(e),
            _ => None,
        });
        let Some(e) = refusal else {
            self.cfg.log.info(
                "backups: applied",
                &[("user", json!(s.user.username)), ("namespace", json!(ns)), ("objects", json!(created))],
            );
            return Response::redirect(req, &format!("/backups/{ns}?applied={}", created.join(",")), 303);
        };
        self.cfg.log.warn(
            "backups: refused",
            &[
                ("user", json!(s.user.username)),
                ("namespace", json!(ns)),
                ("status", json!(e.status)),
                ("message", json!(e.message)),
                ("created", json!(created)),
            ],
        );
        if e.status == 401 && created.is_empty() {
            return self.unauthorized(&s.user, ns);
        }
        let title = if created.is_empty() { "Not applied" } else { "Partly applied" };
        self.render_backups(422, &s.user, title, &bp::refused(f, &objects, &outcomes), 0)
    }
}

#[cfg(test)]
mod tests {
    use super::super::tests::{self as ui, body, location, new_server, new_server_with};
    use super::super::{FLOW_COOKIE, SESSION_COOKIE};
    use super::*;
    use crate::backups::model::Image;
    use crate::backups::objects;
    use crate::backups::yaml::to_yaml;
    use crate::form;
    use crate::log::Logger;
    use crate::testing::SetCookie;
    use crate::testing::kube_api::{FakeApi, NOW, PERSON, SA_TOKEN, SHOP_DB_IMAGE, Seen};
    use crate::testing::oidc::Provider;
    use cookie::{seal, sign};
    use std::sync::{Arc, Mutex};

    const UI_ORIGIN: &str = "https://ui.example.test";
    /// The sign-in of most tests: half an hour before the fixtures' now.
    const AUTH: i64 = NOW - 1800;
    const VAP: &str = "A VolumeSnapshot names the class longhorn-offsite & a claim of its own namespace <ADR-0045>.";

    /// A server with the backups pages on, against the fake Kubernetes API
    /// seeded with c-shop and the fake authentik; its log in a buffer.
    struct T {
        s: Server,
        p: Provider,
        fake: FakeApi,
        log: Arc<Mutex<Vec<u8>>>,
    }

    fn server(fixed_clock: bool) -> T {
        let fake = FakeApi::new();
        fake.seed_shop();
        let (log, buf) = Logger::buffer();
        let (mut s, p) = new_server_with(|c| {
            c.log = log;
            c.backups = Some(Backups {
                api: fake.api(),
                sa_token_file: fake.sa_token_file(),
                grafana_host: "grafana.example.test".into(),
            });
        });
        if fixed_clock {
            s.now = Box::new(|| NOW);
        }
        T { s, p, fake, log: buf }
    }

    /// Nothing secret in a page, a Location or a cookie set.
    fn no_secrets(r: &Response, more: &[String]) {
        let b = body(r);
        let mut secrets = vec![PERSON.to_string(), SA_TOKEN.to_string()];
        secrets.extend(more.iter().filter(|s| !s.is_empty()).cloned());
        for t in &secrets {
            assert!(!b.contains(t.as_str()), "a token in the page:\n{b}");
            assert!(!location(r).contains(t.as_str()), "a token in the Location {}", location(r));
            for c in r.header_values("Set-Cookie") {
                assert!(!c.contains(t.as_str()), "a token in a cookie in clear: {c}");
            }
        }
    }

    impl T {
        fn session(&self, groups: &[&str], auth: i64) -> SetCookie {
            let sess = Session {
                sub: "u1".into(),
                name: "Ada Lovelace".into(),
                email: "ada@example.test".into(),
                username: "ada".into(),
                groups: Some(groups.iter().map(|g| g.to_string()).collect()),
                auth_time: auth,
                expiry: auth + SESSION_TTL,
            };
            SetCookie {
                name: SESSION_COOKIE.into(),
                value: sign(&self.s.cfg.session_secret, &sess),
                ..Default::default()
            }
        }

        fn kube(&self, token: &str, auth: i64, exp: i64) -> SetCookie {
            let t = KubeToken { token: token.into(), exp };
            let value = seal(&self.s.cfg.session_secret, &t, &format!("u1:{auth}")).unwrap();
            SetCookie { name: KUBE_COOKIE.into(), value, ..Default::default() }
        }

        /// A customer admin signed in half an hour ago, the token valid
        /// for half an hour more.
        fn admin(&self) -> Vec<SetCookie> {
            vec![self.session(&["customer-admins"], AUTH), self.kube(PERSON, AUTH, NOW + 1800)]
        }

        fn get(&self, target: &str, c: &[SetCookie]) -> Response {
            let refs: Vec<&SetCookie> = c.iter().collect();
            let r = ui::get(&self.s, target, &refs);
            no_secrets(&r, &[self.p.last_id_token()]);
            r
        }

        fn post_from(&self, target: &str, pairs: &[(&str, &str)], c: &[SetCookie], origin: &str) -> Response {
            let refs: Vec<&SetCookie> = c.iter().collect();
            let mut r = ui::req("POST", target, &refs)
                .with_header("Content-Type", "application/x-www-form-urlencoded")
                .with_body(form::encode(pairs).as_bytes());
            if !origin.is_empty() {
                r = r.with_header("Origin", origin);
            }
            let r = self.s.handle(&r);
            no_secrets(&r, &[self.p.last_id_token()]);
            r
        }

        fn post(&self, target: &str, pairs: &[(&str, &str)], c: &[SetCookie]) -> Response {
            self.post_from(target, pairs, c, UI_ORIGIN)
        }

        /// The creates the fake saw (reviews left out), dry runs included.
        fn creates(&self) -> Vec<Seen> {
            self.fake.requests().into_iter().filter(|s| s.method == "POST" && !s.path.contains("selfsubject")).collect()
        }

        fn logs(&self) -> String {
            String::from_utf8_lossy(&self.log.lock().unwrap()).into_owned()
        }

        /// c-other as a second namespace PERSON edits, without an
        /// ObjectStore, with or without the Secret db-backup.
        fn other_editor(&self, with_key: bool) {
            self.fake.allow_editor(PERSON, "c-other");
            if with_key {
                self.fake.put(
                    "/api/v1/namespaces/c-other/secrets",
                    json!({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "db-backup", "namespace": "c-other"},
                           "data": {"ACCESS_KEY_ID": "ZmFrZQ==", "ACCESS_SECRET_KEY": "ZmFrZQ=="}}),
                );
            }
        }
    }

    /// Every test, at its end: no token in a log line; the person's token on
    /// every call about a customer namespace or the cluster, the
    /// ServiceAccount's only on longhorn-system; the Secret's data never sent;
    /// GET and POST only.
    impl Drop for T {
        fn drop(&mut self) {
            if std::thread::panicking() {
                return;
            }
            let logs = self.logs();
            for t in [PERSON.to_string(), SA_TOKEN.to_string(), self.p.last_id_token()] {
                assert!(t.is_empty() || !logs.contains(&t), "a token in the log:\n{logs}");
            }
            for s in self.fake.requests() {
                let longhorn = s.path.contains("/namespaces/longhorn-system/");
                assert_eq!(longhorn, s.token == SA_TOKEN, "{} {} with the wrong token", s.method, s.path);
                assert!(s.method == "GET" || s.method == "POST", "{} {}", s.method, s.path);
            }
            assert!(!self.fake.secret_data_sent(), "the Secret's data reached the UI");
        }
    }

    fn refreshes(page: &str) -> bool {
        page.contains("http-equiv=\"refresh\"")
    }

    fn has_form_or_input(page: &str) -> bool {
        ["<form", "<input", "<select", "<textarea", "<button"].iter().any(|t| page.contains(t))
    }

    /// The text of the YAML block a page shows for these objects.
    fn shown_yaml(objs: &[Value]) -> String {
        format!(
            "<pre class=\"yaml\" tabindex=\"0\" aria-labelledby=\"yaml-heading\"><code>{}</code></pre>",
            pages::esc(&to_yaml(objs))
        )
    }

    #[test]
    fn hidden_without_a_backups_group() {
        let t = server(true);
        // The operator's groups too, even beside a backups group: the API
        // server refuses a UI token that carries one.
        for groups in [
            &["customer-viewers"][..],
            &["mainbus-viewers"],
            &["mainbus-vpn-users"],
            &[],
            &["mainbus-admins"],
            &["customer-admins", "mainbus-admins"],
            &["customer-developers", "mainbus-viewers"],
        ] {
            let c = vec![t.session(groups, AUTH), t.kube(PERSON, AUTH, NOW + 1800)];
            for target in ["/backups", "/backups/c-shop", "/backups/c-shop/snapshot", "/backups/c-shop/database"] {
                let r = t.get(target, &c);
                assert_eq!(r.status, 404, "{groups:?} {target}");
                assert!(!body(&r).contains("c-shop"), "{groups:?} {target}");
            }
            let r = t.post("/backups/c-shop/snapshot", &[("step", "apply"), ("claim", "data"), ("name", "x")], &c);
            assert_eq!(r.status, 404, "{groups:?} POST");
            let home = body(&t.get("/", &c[..1]));
            assert!(!home.contains("href=\"/backups\""), "{groups:?}: the home page links the backups page");
        }
        assert!(t.fake.requests().is_empty(), "the API server was asked for someone without the group");
        for group in BACKUP_GROUPS {
            let c = vec![t.session(&[group], AUTH), t.kube(PERSON, AUTH, NOW + 1800)];
            let home = body(&t.get("/", &c[..1]));
            assert!(home.contains("<a href=\"/backups\">Backups</a>"), "{group}: no nav link:\n{home}");
            assert!(home.contains("<a href=\"/backups\">manage backups</a>"), "{group}: no panel:\n{home}");
            assert_eq!(t.get("/backups", &c).status, 200, "{group}");
            assert_eq!(t.get("/backups/c-shop", &c).status, 200, "{group}");
        }
        // Without the backups pages there is nothing, for anyone.
        let (s0, _p0) = new_server();
        let c = t.session(&["customer-admins"], crate::clock::now_unix());
        assert!(!body(&ui::get(&s0, "/", &[&c])).contains("/backups"));
        assert_eq!(ui::get(&s0, "/backups", &[&c]).status, 404);
    }

    /// The groups the pages turn away are those the API server refuses a
    /// mainbus-ui token for (cluster_access's line, rendered and checked by
    /// tests/render/validate.py), and no backups group is among them.
    #[test]
    fn refused_groups_are_the_api_servers() {
        let path =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../ansible/roles/cluster_access/defaults/main.yml");
        let text = std::fs::read_to_string(path).unwrap();
        let line = format!(
            "  - {{application: mainbus-ui, client_id: mainbus-ui, refused_groups: [{}]}}",
            REFUSED_GROUPS.join(", ")
        );
        assert!(text.lines().any(|l| l == line), "no line {line:?}");
        assert!(!BACKUP_GROUPS.iter().any(|g| REFUSED_GROUPS.contains(g)));
    }

    #[test]
    fn the_list_shows_the_gated_namespaces_and_who_kubernetes_says() {
        let t = server(true);
        let r = t.get("/backups", &t.admin());
        let b = body(&r);
        assert_eq!(r.status, 200, "{b}");
        assert!(
            b.contains(
                "Kubernetes knows you as <strong>oidc:3c1e6a0f</strong> (ada), in <code>oidc:customer-admins</code>."
            ),
            "{b}"
        );
        assert!(b.contains("<a href=\"/backups/c-shop\">c-shop</a>"), "{b}");
        assert!(!b.contains("c-other"), "a namespace the person may not manage:\n{b}");
        assert!(!refreshes(&b));
        // Someone the API server gives no right: the sentence, nothing else.
        t.fake.user("dev-token", "oidc:dev", &["oidc:customer-developers"]);
        t.fake.allow("dev-token", "", "list", "", "namespaces");
        let c = vec![t.session(&["customer-developers"], AUTH), t.kube("dev-token", AUTH, NOW + 1800)];
        let b = body(&t.get("/backups", &c));
        assert!(
            b.contains("Kubernetes knows you as <strong>oidc:dev</strong>, in <code>oidc:customer-developers</code>."),
            "{b}"
        );
        assert!(b.contains("You may not manage backups in any namespace.") && !b.contains("href=\"/backups/c-"), "{b}");
        assert_eq!(t.get("/backups/c-shop", &c).status, 404, "the namespace gate");
    }

    #[test]
    fn guards_send_through_authentik_and_back() {
        let t = server(true);
        let to_shop = "/login?next=%2Fbackups%2Fc-shop";
        // Signed out.
        for (target, want) in [
            ("/backups", "/login?next=%2Fbackups"),
            ("/backups/c-shop", to_shop),
            ("/backups/c-shop/snapshot?claim=data", to_shop),
        ] {
            let r = t.get(target, &[]);
            assert_eq!((r.status, location(&r)), (303, want), "{target}");
        }
        let sess = t.session(&["customer-admins"], AUTH);
        // No token, an expired one, one of another sign-in, a tampered one.
        let mut tampered = t.kube(PERSON, AUTH, NOW + 1800);
        tampered.value.replace_range(0..1, if tampered.value.starts_with('A') { "B" } else { "A" });
        for (what, k) in [
            ("none", None),
            ("expired", Some(t.kube(PERSON, AUTH, NOW - 1))),
            ("another sign-in", Some(t.kube(PERSON, AUTH - 1, NOW + 1800))),
            ("tampered", Some(tampered)),
        ] {
            let mut c = vec![sess.clone()];
            c.extend(k);
            for target in ["/backups/c-shop", "/backups/c-shop/database"] {
                let r = t.get(target, &c);
                assert_eq!((r.status, location(&r)), (303, to_shop), "{what} {target}");
            }
            let r = t.post("/backups/c-shop/snapshot", &[("step", "apply"), ("claim", "data"), ("name", "x")], &c);
            assert_eq!((r.status, location(&r)), (303, to_shop), "{what} POST");
        }
        // Under 10 minutes left: the overview opens, a form does not.
        let short = vec![sess.clone(), t.kube(PERSON, AUTH, NOW + FORM_MARGIN - 1)];
        assert_eq!(t.get("/backups/c-shop", &short).status, 200);
        let r = t.get("/backups/c-shop/snapshot", &short);
        assert_eq!((r.status, location(&r)), (303, to_shop));
        let enough = vec![sess.clone(), t.kube(PERSON, AUTH, NOW + FORM_MARGIN)];
        assert_eq!(t.get("/backups/c-shop/snapshot", &enough).status, 200);
        // A write accepts the token for its whole life.
        let r = t.post(
            "/backups/c-shop/snapshot",
            &[("step", "apply"), ("claim", "data"), ("name", "last-minute")],
            &short,
        );
        assert_eq!(r.status, 303, "{}", body(&r));
        assert!(t.creates().iter().all(|s| s.body.contains("last-minute")), "something else was created");
    }

    /// The whole sign-in: from the page through authentik, back to the page,
    /// the token cookie set; the API server then accepts the token.
    #[test]
    fn the_sign_in_comes_back_to_the_namespace_with_the_token() {
        let t = server(false);
        let now = crate::clock::now_unix();
        t.p.set_id_token_exp(now + 3600);
        let r = t.get("/backups/c-shop", &[]);
        assert_eq!(location(&r), "/login?next=%2Fbackups%2Fc-shop");
        let r = t.get(location(&r), &[]);
        let flow = crate::testing::cookie(&r, FLOW_COOKIE).unwrap();
        let q = form::parse_query(location(&r).split_once('?').unwrap().1);
        let code = t.p.authorize(&q);
        let target = format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state")));
        let r = t.get(&target, &[flow]);
        assert_eq!((r.status, location(&r)), (303, "/backups/c-shop"));
        let sess = crate::testing::cookie(&r, SESSION_COOKIE).unwrap();
        let kube = crate::testing::cookie(&r, KUBE_COOKIE).expect("no token cookie");
        let id_token = t.p.last_id_token();
        t.fake.user(&id_token, "oidc:u1", &["oidc:customer-admins"]);
        t.fake.allow_editor(&id_token, "c-shop");
        let r = t.get("/backups/c-shop", &[sess.clone(), kube.clone()]);
        assert_eq!(r.status, 200, "{}", body(&r));
        assert_eq!(t.get("/backups/c-shop/snapshot", &[sess, kube]).status, 200);
        let calls: Vec<Seen> = t.fake.requests().into_iter().filter(|s| s.token != SA_TOKEN).collect();
        assert!(!calls.is_empty() && calls.iter().all(|s| s.token == id_token), "not the issued token");
    }

    #[test]
    fn the_callback_sets_the_token_cookie_for_the_backups_groups_only() {
        let sign_in = |t: &T, groups: &[&str]| -> Response {
            t.p.set_claims(json!({"sub": "u1", "preferred_username": "ada", "groups": groups}));
            let r = t.get("/login?next=%2Fbackups", &[]);
            let flow = crate::testing::cookie(&r, FLOW_COOKIE).unwrap();
            let q = form::parse_query(location(&r).split_once('?').unwrap().1);
            let code = t.p.authorize(&q);
            t.get(&format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))), &[flow])
        };
        let t = server(false);
        let now = crate::clock::now_unix();
        t.p.set_id_token_exp(now + 3600);
        for group in BACKUP_GROUPS {
            let r = sign_in(&t, &[group]);
            assert_eq!((r.status, location(&r)), (303, "/backups"), "{group}");
            let c = crate::testing::cookie(&r, KUBE_COOKIE).unwrap_or_else(|| panic!("{group}: no token cookie"));
            assert!(c.http_only && c.secure && c.same_site == "Lax", "{group}: {c:?}");
            assert_eq!(c.path, "/backups", "{group}");
            assert!(c.max_age.is_some_and(|a| (3590..=3600).contains(&a)), "{group}: Max-Age {:?}", c.max_age);
            let sess: Session = cookie::verify(
                &t.s.cfg.session_secret,
                &crate::testing::cookie(&r, SESSION_COOKIE).unwrap().value,
                crate::clock::now_unix(),
            )
            .unwrap();
            let k = cookie::open(&t.s.cfg.session_secret, &c.value, &format!("u1:{}", sess.auth_time), now).unwrap();
            assert_eq!((k.token, k.exp), (t.p.last_id_token(), now + 3600), "{group}");
        }
        // Never an operator's token, which the UI process would otherwise
        // keep (the API server refuses it anyway).
        for groups in [
            &["customer-viewers"][..],
            &["mainbus-viewers"],
            &[],
            &["mainbus-admins"],
            &["customer-admins", "mainbus-admins"],
        ] {
            let r = sign_in(&t, groups);
            assert_eq!(r.status, 303, "{groups:?}");
            assert!(crate::testing::cookie(&r, KUBE_COOKIE).is_none(), "{groups:?}: a token cookie");
        }
        // A token valid longer than a session: the cookie lives as the session.
        t.p.set_id_token_exp(now + 2 * SESSION_TTL);
        let c = crate::testing::cookie(&sign_in(&t, &["customer-admins"]), KUBE_COOKIE).unwrap();
        assert_eq!(c.max_age, Some(SESSION_TTL));
        // Sign-out clears it on its own path, with the session.
        let sess = crate::testing::cookie(&sign_in(&t, &["customer-admins"]), SESSION_COOKIE).unwrap();
        let r = t.s.handle(&ui::req("POST", "/logout", &[&sess]));
        let k = crate::testing::cookie(&r, KUBE_COOKIE).expect("token cookie not cleared");
        assert!(k.value.is_empty() && k.max_age == Some(0) && k.path == "/backups", "{k:?}");
        assert!(crate::testing::cookie(&r, SESSION_COOKIE).is_some_and(|c| c.max_age == Some(0)));
        // Without the backups pages no token cookie at all.
        let (s0, p0) = new_server();
        p0.set_id_token_exp(now + 3600);
        let r = ui::get(&s0, "/login", &[]);
        let flow = crate::testing::cookie(&r, FLOW_COOKIE).unwrap();
        let q = form::parse_query(location(&r).split_once('?').unwrap().1);
        let code = p0.authorize(&q);
        let r = ui::get(
            &s0,
            &format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))),
            &[&flow],
        );
        assert_eq!(r.status, 303);
        assert!(crate::testing::cookie(&r, KUBE_COOKIE).is_none());
    }

    #[test]
    fn a_sign_in_returns_only_to_known_pages() {
        let t = server(false);
        for (next, want) in [
            ("/namespaces", "/namespaces"),
            ("/backups", "/backups"),
            ("/backups/c-shop", "/backups/c-shop"),
            ("/backups/c-Shop", "/"),
            ("/backups/kube-system", "/"),
            ("/backups/c-shop/snapshot", "/"),
            ("/backups/c-shop?x=1", "/"),
            ("/backups/", "/"),
            ("//evil.example/backups", "/"),
            ("https://evil.example/backups/c-shop", "/"),
        ] {
            let r = t.get(&format!("/login?next={}", form::query_escape(next)), &[]);
            let flow = crate::testing::cookie(&r, FLOW_COOKIE).unwrap();
            let q = form::parse_query(location(&r).split_once('?').unwrap().1);
            let code = t.p.authorize(&q);
            let r = t.get(
                &format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))),
                &[flow],
            );
            assert_eq!(location(&r), want, "next {next:?}");
        }
    }

    /// Right after a sign-in a missing or short token is said, never sent
    /// through authentik again (it would bring the same token: a loop).
    #[test]
    fn no_redirect_loop_right_after_a_sign_in() {
        let t = server(true);
        let fresh = NOW - 30;
        let sess = t.session(&["customer-admins"], fresh);
        let r = t.get("/backups/c-shop", std::slice::from_ref(&sess));
        assert_eq!(r.status, 503, "no token: {}", location(&r));
        assert!(body(&r).contains("too large for a cookie"), "{}", body(&r));
        let short = vec![sess.clone(), t.kube(PERSON, fresh, NOW + 300)];
        let r = t.get("/backups/c-shop/snapshot", &short);
        assert_eq!(r.status, 503, "short token on a form: {}", location(&r));
        assert!(body(&r).contains("less than 10 more minutes"), "{}", body(&r));
        // The overview needs no margin.
        assert_eq!(t.get("/backups/c-shop", &short).status, 200);
        // A minute later the usual way through authentik again.
        let old = t.session(&["customer-admins"], NOW - FRESH_SIGN_IN);
        assert_eq!(t.get("/backups/c-shop", &[old]).status, 303);
        // The real thing: the fake authentik's token lives five minutes.
        let t = server(false);
        let r = t.get("/login?next=%2Fbackups%2Fc-shop", &[]);
        let flow = crate::testing::cookie(&r, FLOW_COOKIE).unwrap();
        let q = form::parse_query(location(&r).split_once('?').unwrap().1);
        let code = t.p.authorize(&q);
        let r =
            t.get(&format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))), &[flow]);
        let c =
            vec![crate::testing::cookie(&r, SESSION_COOKIE).unwrap(), crate::testing::cookie(&r, KUBE_COOKIE).unwrap()];
        assert_eq!(t.get("/backups/c-shop/database", &c).status, 503);
    }

    #[test]
    fn the_overview_shows_the_namespace() {
        let t = server(true);
        let r = t.get("/backups/c-shop", &t.admin());
        let b = body(&r);
        assert_eq!(r.status, 200, "{b}");
        assert!(b.contains("<title>Backups of c-shop (acme)</title>"), "{b}");
        // Claims: Longhorn not readable yet, the class tells the group.
        for want in [
            "<td><code>data</code></td><td>10Gi</td><td>longhorn</td><td>Bound</td><td>In the nightly group, by its class</td><td>Not shown here</td>",
            "<td><code>db</code></td><td>4Gi</td><td>longhorn-nobackup</td><td>Bound</td><td>Not in the nightly group, by its class</td>",
            "The MainBus UI may not read Longhorn's backups yet",
            "<a href=\"/backups/c-shop/snapshot?claim=data\">Snapshot now</a>",
            // Snapshots.
            "<td><code>data-before-upgrade</code></td><td><code>data</code></td><td>Ready</td><td>10Gi</td><td>2026-12-08T18:00:00Z (16 h ago)</td>",
            "<a href=\"/backups/c-shop/restore-claim?snapshot=data-before-upgrade\">Restore into a new claim</a>",
            "This namespace may keep 10 of them; it has 1.",
            // Databases.
            "<dt>Instances</dt><dd>2 of 2 ready</dd>",
            "<dt>WAL archiving</dt><dd>Working (ContinuousArchivingSuccess), since 2026-12-01T12:05:00Z (7 d ago)</dd>",
            "<dt>Last base backup</dt><dd><code>shop-db-daily-20261209003000</code>: completed, 2026-12-09T00:31:00Z (9 h ago)</dd>",
            "<dt>Daily base backup</dt><dd><code>shop-db-daily</code></dd>",
            "<dt>Recovery window</dt><dd>From 2026-12-02T00:31:00Z to about 2026-12-09T10:13:00Z, moving on while \
             archiving works</dd>",
            "<a href=\"/backups/c-shop/restore-database?source=db-backup%2Fshop-db\">Restore to a point in time</a>",
            "Archive <code>db-backup</code>: retention 7d, at <code>s3://c-shop/</code>.",
            "<a href=\"/backups/c-shop/database\">Create a database</a>",
            // The archive of a deleted database.
            "<td><code>db-backup</code></td><td><code>old-db</code></td><td>From 2026-11-25T00:30:00Z to about 2026-12-01T00:30:00Z</td>",
            "<a href=\"/backups/c-shop/restore-database?source=db-backup%2Fold-db\">",
            // Quota.
            "<td><code>requests.storage</code></td><td>14Gi</td><td>50Gi</td>",
            "<td><code>count/volumesnapshots.snapshot.storage.k8s.io</code></td><td>1</td><td>10</td>",
            // The dashboard, in a new tab.
            "<a href=\"https://grafana.example.test/d/mainbus-customer-backups?var-namespace=c-shop\" target=\"_blank\" rel=\"noopener noreferrer\">Customer backups dashboard</a>",
        ] {
            assert!(b.contains(want), "the overview lacks {want:?}:\n{b}");
        }
        assert!(!refreshes(&b) && !b.contains("Applied:"), "{b}");
        // With the Role of platform/mainbus-ui/rbac.yaml: the last nightly backup, its age and size.
        t.fake.allow_longhorn_reader();
        let b = body(&t.get("/backups/c-shop", &t.admin()));
        assert!(
            b.contains("<td>In the nightly group</td><td>2026-12-09T02:03:00Z (8 h ago), 1.2 GiB<br><span class=\"help\">Latest backup of any kind: 2026-12-09T09:00:00Z (1 h ago)</span></td>"),
            "{b}"
        );
        assert!(b.contains("<td>Not in the nightly group</td><td>None: not in the group</td>"), "{b}");
        assert!(!b.contains("may not read Longhorn") && !b.contains("999 B"), "c-other's backup shown:\n{b}");
        // A failed snapshot: the error verbatim, escaped.
        let error = "Failed to check and update snapshot content: <backup target> \"default\" unavailable & retrying";
        t.fake.put(
            "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots",
            json!({"metadata": {"name": "data-broken", "namespace": "c-shop"},
                   "spec": {"volumeSnapshotClassName": "longhorn-offsite", "source": {"persistentVolumeClaimName": "data"}},
                   "status": {"readyToUse": false, "error": {"message": error}}}),
        );
        let b = body(&t.get("/backups/c-shop", &t.admin()));
        assert!(b.contains(&format!("<td>Failed<p class=\"message\">{}</p></td>", pages::esc(error))), "{b}");
        assert!(!b.contains("<backup target>"), "not escaped");
        assert!(!refreshes(&b), "a failed snapshot moves no more");
    }

    #[test]
    fn the_overview_reloads_only_while_pending_and_then_has_no_form() {
        let t = server(true);
        let b = body(&t.get("/backups/c-shop", &t.admin()));
        assert!(!refreshes(&b), "nothing pending: {b}");
        assert!(b.contains("<form method=\"post\" action=\"/logout\">"), "the sign-out button when still");
        t.fake.put(
            "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots",
            json!({"metadata": {"name": "data-now", "namespace": "c-shop"},
                   "spec": {"volumeSnapshotClassName": "longhorn-offsite", "source": {"persistentVolumeClaimName": "data"}}}),
        );
        let b = body(&t.get("/backups/c-shop?applied=VolumeSnapshot/data-now", &t.admin()));
        assert!(b.contains("<meta http-equiv=\"refresh\" content=\"15\">"), "pending: no refresh:\n{b}");
        assert!(!has_form_or_input(&b), "the reloading page holds a form or an input:\n{b}");
        assert!(b.contains("This page reloads every 15 seconds"), "{b}");
        assert!(b.contains("<td><code>data-now</code></td><td><code>data</code></td><td>In progress</td>"), "{b}");
        assert!(b.contains("Applied: VolumeSnapshot <code>data-now</code>. Its state is shown below."), "{b}");
        // The form pages never reload.
        for target in [
            "/backups/c-shop/snapshot",
            "/backups/c-shop/restore-claim",
            "/backups/c-shop/database",
            "/backups/c-shop/restore-database",
        ] {
            assert!(!refreshes(&body(&t.get(target, &t.admin()))), "{target}");
        }
    }

    #[test]
    fn the_applied_notice_names_only_what_the_forms_create() {
        let t = server(true);
        let b = body(&t.get("/backups/c-shop?applied=Cluster/web-db,ScheduledBackup/web-db-daily", &t.admin()));
        assert!(
            b.contains("Applied: Cluster <code>web-db</code>, ScheduledBackup <code>web-db-daily</code>. Its state is shown below."),
            "{b}"
        );
        for bad in [
            "Pod/x",
            "VolumeSnapshot/<script>",
            "VolumeSnapshot",
            "Cluster/web-db,Pod/x",
            "Cluster/Web",
            ",",
            "Cluster/",
        ] {
            let b = body(&t.get(&format!("/backups/c-shop?applied={}", form::query_escape(bad)), &t.admin()));
            assert!(!b.contains("Applied:") && !b.contains("<script>"), "{bad:?}:\n{b}");
        }
    }

    #[test]
    fn the_snapshot_form() {
        let t = server(true);
        let a = t.admin();
        let b = body(&t.get("/backups/c-shop/snapshot?claim=db", &a));
        for want in [
            "<form method=\"post\" action=\"/backups/c-shop/snapshot\" class=\"create\">",
            "<label for=\"claim\">Claim</label>",
            "<select id=\"claim\" name=\"claim\" aria-describedby=\"claim-help\">",
            "<option value=\"db\" selected>db (4Gi, longhorn-nobackup)</option>",
            "<label for=\"name\">Name</label>",
            "<input id=\"name\" name=\"name\" type=\"text\" value=\"db-20261209-1020\" required autocomplete=\"off\" spellcheck=\"false\" maxlength=\"63\" aria-describedby=\"name-help\">",
            "<p id=\"name-help\" class=\"help\">",
            "<button type=\"submit\" name=\"step\" value=\"preview\">Preview</button>",
            "off-site Longhorn backup",
        ] {
            assert!(b.contains(want), "the form lacks {want:?}:\n{b}");
        }
        // Local refusals: 422, the values kept, the errors tied to their fields.
        let r = t.post("/backups/c-shop/snapshot", &[("step", "preview"), ("claim", "data"), ("name", "Data<x>")], &a);
        let b = body(&r);
        assert_eq!(r.status, 422, "{b}");
        assert!(b.contains("value=\"Data&lt;x&gt;\""), "the value is not kept:\n{b}");
        assert!(b.contains("aria-describedby=\"name-help name-error\" aria-invalid=\"true\""), "{b}");
        assert!(b.contains("<p id=\"name-error\" class=\"error\" role=\"alert\">Use lowercase letters"), "{b}");
        let r = t.post(
            "/backups/c-shop/snapshot",
            &[("step", "preview"), ("claim", "data"), ("name", "data-before-upgrade")],
            &a,
        );
        assert!(r.status == 422 && body(&r).contains("A volume snapshot named data-before-upgrade exists already"));
        assert!(t.creates().is_empty(), "a refused form was sent");
        // The preview: the exact YAML, the dry run's verdict, nothing stored.
        let r = t.post("/backups/c-shop/snapshot", &[("step", "preview"), ("claim", "data"), ("name", "data-now")], &a);
        let b = body(&r);
        assert_eq!(r.status, 200, "{b}");
        let want = objects::volume_snapshot("c-shop", "data-now", "data");
        assert!(b.contains(&shown_yaml(std::slice::from_ref(&want))), "{b}");
        assert!(b.contains("VolumeSnapshot <code>data-now</code>: accepted by the dry run."), "{b}");
        for want in [
            "<input type=\"hidden\" name=\"claim\" value=\"data\">",
            "<input type=\"hidden\" name=\"name\" value=\"data-now\">",
            "<button type=\"submit\" name=\"step\" value=\"apply\">Apply</button>",
            "<button type=\"submit\" name=\"step\" value=\"edit\">Change</button>",
        ] {
            assert!(b.contains(want), "the preview lacks {want:?}:\n{b}");
        }
        let dry = t.creates();
        assert_eq!(dry.len(), 1);
        assert_eq!(dry[0].path, "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots");
        assert!(dry[0].query.contains("dryRun=All") && dry[0].token == PERSON, "{:?}", dry[0].query);
        let snaps = "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots";
        assert_eq!(t.fake.list_names(snaps), vec!["data-before-upgrade"]);
        // Change: the form again with the values.
        let b =
            body(&t.post("/backups/c-shop/snapshot", &[("step", "edit"), ("claim", "data"), ("name", "data-now")], &a));
        assert!(b.contains("value=\"data-now\"") && b.contains("value=\"preview\""), "{b}");
        // Apply: created with the person's token, 303 to the notice.
        let r = t.post("/backups/c-shop/snapshot", &[("step", "apply"), ("claim", "data"), ("name", "data-now")], &a);
        assert_eq!((r.status, location(&r)), (303, "/backups/c-shop?applied=VolumeSnapshot/data-now"), "{}", body(&r));
        let real = t.creates().pop().unwrap();
        assert!(!real.query.contains("dryRun") && real.token == PERSON);
        assert_eq!(serde_json::from_str::<Value>(&real.body).unwrap(), want);
        assert_eq!(t.fake.list_names(snaps), vec!["data-before-upgrade", "data-now"]);
        assert!(t.logs().contains("\"msg\":\"backups: applied\",\"user\":\"ada\",\"namespace\":\"c-shop\",\"objects\":[\"VolumeSnapshot/data-now\"]"), "{}", t.logs());
    }

    #[test]
    fn a_refusal_is_shown_verbatim_and_creates_nothing() {
        let t = server(true);
        let a = t.admin();
        t.fake.refuse("VolumeSnapshot", VAP);
        let full = format!(
            "volumesnapshots.snapshot.storage.k8s.io \"data-now\" is forbidden: ValidatingAdmissionPolicy \
             'mainbus-customer-volume-snapshots' with binding 'mainbus-customer-volume-snapshots' denied request: {VAP}"
        );
        let shown = format!("<p class=\"message\" role=\"alert\">422 Unprocessable Entity: {}</p>", pages::esc(&full));
        let pairs = [("claim", "data"), ("name", "data-now")];
        let b = body(&t.post("/backups/c-shop/snapshot", &[&[("step", "preview")], &pairs[..]].concat(), &a));
        assert!(b.contains(&shown), "the dry run's refusal is not verbatim:\n{b}");
        assert!(!b.contains("value=\"apply\""), "Apply offered after a refusal:\n{b}");
        let r = t.post("/backups/c-shop/snapshot", &[&[("step", "apply")], &pairs[..]].concat(), &a);
        let b = body(&r);
        assert_eq!(r.status, 422, "{b}");
        assert!(b.contains(&shown) && b.contains("<h1>Not applied</h1>"), "{b}");
        assert!(b.contains("VolumeSnapshot <code>data-now</code>: refused."), "{b}");
        assert!(b.contains(&shown_yaml(&[objects::volume_snapshot("c-shop", "data-now", "data")])), "{b}");
        assert_eq!(
            t.fake.list_names("/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots"),
            vec!["data-before-upgrade"]
        );
        let logs = t.logs();
        assert!(
            logs.contains("\"msg\":\"backups: refused\",\"user\":\"ada\",\"namespace\":\"c-shop\",\"status\":422"),
            "{logs}"
        );
    }

    /// A snapshot of a virtual machine's disk (a Block claim) is never
    /// restored into a new claim here: the overview says KubeVirt, the form
    /// does not offer it and refuses it if sent, and nothing is created.
    #[test]
    fn a_vm_disk_snapshot_is_left_to_kubevirt() {
        let t = server(true);
        let a = t.admin();
        t.fake.put(
            "/api/v1/namespaces/c-shop/persistentvolumeclaims",
            json!({"metadata": {"name": "vm-disk", "namespace": "c-shop"},
                   "spec": {"storageClassName": "longhorn-migratable", "volumeMode": "Block",
                            "accessModes": ["ReadWriteMany"], "resources": {"requests": {"storage": "20Gi"}}},
                   "status": {"phase": "Bound", "capacity": {"storage": "20Gi"}}}),
        );
        t.fake.put(
            "/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots",
            json!({"apiVersion": "snapshot.storage.k8s.io/v1", "kind": "VolumeSnapshot",
                   "metadata": {"name": "vm-disk-1", "namespace": "c-shop"},
                   "spec": {"volumeSnapshotClassName": "longhorn-offsite",
                            "source": {"persistentVolumeClaimName": "vm-disk"}},
                   "status": {"readyToUse": true, "restoreSize": "20Gi", "creationTime": "2026-12-09T09:00:00Z"}}),
        );
        let b = body(&t.get("/backups/c-shop", &a));
        assert!(b.contains("A virtual machine's disk: restore it with KubeVirt"), "{b}");
        assert!(!b.contains("restore-claim?snapshot=vm-disk-1"), "{b}");
        let b = body(&t.get("/backups/c-shop/restore-claim?snapshot=vm-disk-1", &a));
        assert!(!b.contains("<option value=\"vm-disk-1\""), "{b}");
        assert!(b.contains("<option value=\"data-before-upgrade\" selected>"), "{b}");
        let form = [
            ("step", "apply"),
            ("snapshot", "vm-disk-1"),
            ("name", "vm-disk-restored"),
            ("storage_class", "longhorn"),
            ("size", "20"),
        ];
        let r = t.post("/backups/c-shop/restore-claim", &form, &a);
        assert!(r.status == 422 && body(&r).contains("a virtual machine&#39;s disk"), "{}", body(&r));
        assert!(t.creates().is_empty());
    }

    /// The applied notice names exactly the kinds the library creates.
    #[test]
    fn applied_kinds_are_the_created_kinds() {
        let mut created: Vec<&str> = crate::backups::api::CREATED_KINDS.iter().map(|(_, k)| *k).collect();
        let mut applied = APPLIED_KINDS.to_vec();
        created.sort_unstable();
        applied.sort_unstable();
        assert_eq!(created, applied);
    }

    #[test]
    fn the_restore_claim_form() {
        let t = server(true);
        let a = t.admin();
        let b = body(&t.get("/backups/c-shop/restore-claim?snapshot=data-before-upgrade", &a));
        for want in [
            "<option value=\"data-before-upgrade\" selected>data-before-upgrade (of data, 10Gi)</option>",
            "value=\"data-restored\"",
            "<option value=\"longhorn\" selected>longhorn: backed up off-site every night</option>",
            "<option value=\"longhorn-nobackup\">longhorn-nobackup: no nightly backups</option>",
            "<input id=\"size\" name=\"size\" type=\"number\" value=\"10\" required min=\"1\" max=\"16384\" step=\"1\" aria-describedby=\"size-help\">",
            "The namespace uses 14Gi of its 50Gi (requests.storage).",
        ] {
            assert!(b.contains(want), "the form lacks {want:?}:\n{b}");
        }
        let pairs = |name: &'static str, size: &'static str, step: &'static str| {
            vec![
                ("step", step),
                ("snapshot", "data-before-upgrade"),
                ("name", name),
                ("storage_class", "longhorn-nobackup"),
                ("size", size),
            ]
        };
        // A name that exists is refused before anything is sent.
        let r = t.post("/backups/c-shop/restore-claim", &pairs("data", "10", "apply"), &a);
        assert_eq!(r.status, 422);
        assert!(body(&r).contains("A claim named data exists already; choose another name."), "{}", body(&r));
        let r = t.post("/backups/c-shop/restore-claim", &pairs("copy", "9", "preview"), &a);
        assert!(r.status == 422 && body(&r).contains("value=\"9\""), "{}", body(&r));
        assert!(t.creates().is_empty());
        let want = objects::restored_claim(
            "c-shop",
            "copy",
            "data-before-upgrade",
            "longhorn-nobackup",
            &["ReadWriteOnce".to_string()],
            12,
        );
        let b = body(&t.post("/backups/c-shop/restore-claim", &pairs("copy", "12", "preview"), &a));
        assert!(b.contains(&shown_yaml(std::slice::from_ref(&want))), "{b}");
        assert!(b.contains("PersistentVolumeClaim <code>copy</code>: accepted by the dry run."), "{b}");
        assert!(t.creates().iter().all(|s| s.query.contains("dryRun=All")));
        let r = t.post("/backups/c-shop/restore-claim", &pairs("copy", "12", "apply"), &a);
        assert_eq!((r.status, location(&r)), (303, "/backups/c-shop?applied=PersistentVolumeClaim/copy"));
        assert_eq!(t.fake.list_names("/api/v1/namespaces/c-shop/persistentvolumeclaims"), vec!["copy", "data", "db"]);
        assert_eq!(serde_json::from_str::<Value>(&t.creates().pop().unwrap().body).unwrap(), want);
    }

    #[test]
    fn the_database_form() {
        let t = server(true);
        let a = t.admin();
        let b = body(&t.get("/backups/c-shop/database", &a));
        for want in [
            "<input id=\"name\" name=\"name\" type=\"text\" value=\"\" required autocomplete=\"off\" spellcheck=\"false\" maxlength=\"40\" aria-describedby=\"name-help\">",
            "<option value=\"2\" selected>2: stays up during maintenance</option>",
            "value=\"4\"",
            "Archive retention: 7d (the ObjectStore db-backup's; it applies to every database of this namespace).",
            "Each instance requests 100m CPU and 512Mi memory",
        ] {
            assert!(b.contains(want), "the form lacks {want:?}:\n{b}");
        }
        assert!(!b.contains("id=\"retention\"") && !b.contains("no Secret db-backup"), "{b}");
        let pairs = |name: &'static str, step: &'static str| {
            vec![("step", step), ("name", name), ("instances", "1"), ("size", "4"), ("retention", "7")]
        };
        let r = t.post("/backups/c-shop/database", &pairs("shop-db", "apply"), &a);
        assert!(r.status == 422 && body(&r).contains("A database named shop-db exists already"), "{}", body(&r));
        let r = t.post("/backups/c-shop/database", &pairs("old-db", "preview"), &a);
        assert!(r.status == 422 && body(&r).contains("a deleted one&#39;s"), "{}", body(&r));
        assert!(t.creates().is_empty());
        let want = vec![objects::database("c-shop", "web-db", 1, 4), objects::daily_backup("c-shop", "web-db")];
        let b = body(&t.post("/backups/c-shop/database", &pairs("web-db", "preview"), &a));
        assert!(b.contains(&shown_yaml(&want)), "{b}");
        assert!(b.contains("Cluster <code>web-db</code>: accepted by the dry run."), "{b}");
        assert!(b.contains("ScheduledBackup <code>web-db-daily</code>: accepted by the dry run."), "{b}");
        let r = t.post("/backups/c-shop/database", &pairs("web-db", "apply"), &a);
        assert_eq!(
            (r.status, location(&r)),
            (303, "/backups/c-shop?applied=Cluster/web-db,ScheduledBackup/web-db-daily")
        );
        assert_eq!(
            t.fake.list_names("/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters"),
            vec!["shop-db", "web-db"]
        );
    }

    /// Without the operator's key the database form shows the YAML and the
    /// verdict, never sends it; the Secret is only ever asked for metadata.
    #[test]
    fn the_database_form_is_preview_only_without_the_key() {
        let t = server(true);
        t.other_editor(false);
        let a = t.admin();
        let b = body(&t.get("/backups/c-other/database", &a));
        assert!(b.contains(bp::NO_KEY) && b.contains("id=\"retention\""), "{b}");
        let pairs = |step: &'static str| {
            vec![("step", step), ("name", "web-db"), ("instances", "1"), ("size", "4"), ("retention", "7")]
        };
        let b = body(&t.post("/backups/c-other/database", &pairs("preview"), &a));
        let want = vec![
            objects::object_store("c-other", 7),
            objects::database("c-other", "web-db", 1, 4),
            objects::daily_backup("c-other", "web-db"),
        ];
        assert!(b.contains(&shown_yaml(&want)) && b.contains(bp::NO_KEY), "{b}");
        assert!(!b.contains("value=\"apply\""), "Apply offered without the key:\n{b}");
        let before = t.creates().len();
        let r = t.post("/backups/c-other/database", &pairs("apply"), &a);
        assert_eq!(r.status, 422, "{}", body(&r));
        assert!(body(&r).contains("Nothing was sent."), "{}", body(&r));
        assert_eq!(t.creates().len(), before, "sent without the key");
        assert!(t.fake.list_names("/apis/barmancloud.cnpg.io/v1/namespaces/c-other/objectstores").is_empty());
        let key: Vec<Seen> = t
            .fake
            .requests()
            .into_iter()
            .filter(|s| s.path.starts_with("/api/v1/namespaces/c-other/secrets"))
            .collect();
        assert!(!key.is_empty());
        for s in key {
            assert_eq!(s.path, "/api/v1/namespaces/c-other/secrets/db-backup");
            assert_eq!(
                (s.method.as_str(), s.accept.as_str()),
                ("GET", "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1")
            );
        }
    }

    #[test]
    fn a_partial_database_create_says_what_was_created() {
        let t = server(true);
        t.other_editor(true);
        let a = t.admin();
        let pairs = |step: &'static str| {
            vec![("step", step), ("name", "web-db"), ("instances", "1"), ("size", "4"), ("retention", "9")]
        };
        // Without a refusal: the store, the Cluster and its daily backup.
        let r = t.post("/backups/c-other/database", &pairs("apply"), &a);
        assert_eq!(
            (r.status, location(&r)),
            (303, "/backups/c-other?applied=ObjectStore/db-backup,Cluster/web-db,ScheduledBackup/web-db-daily"),
            "{}",
            body(&r)
        );
        let t = server(true);
        t.other_editor(true);
        t.fake.refuse("Cluster", "A customer database archives its WAL into db-backup (ADR-0045).");
        let r = t.post("/backups/c-other/database", &pairs("apply"), &a);
        let b = body(&r);
        assert_eq!(r.status, 422, "{b}");
        for want in [
            "<h1>Partly applied</h1>",
            "ObjectStore <code>db-backup</code>: created.",
            "Cluster <code>web-db</code>: refused.",
            "A customer database archives its WAL into db-backup (ADR-0045).</p>",
            "ScheduledBackup <code>web-db-daily</code>: not sent",
        ] {
            assert!(b.contains(want), "{want:?}:\n{b}");
        }
        assert_eq!(
            t.fake.list_names("/apis/barmancloud.cnpg.io/v1/namespaces/c-other/objectstores"),
            vec!["db-backup"]
        );
        assert!(t.fake.list_names("/apis/postgresql.cnpg.io/v1/namespaces/c-other/clusters").is_empty());
        assert!(t.logs().contains("\"created\":[\"ObjectStore/db-backup\"]"), "{}", t.logs());
    }

    #[test]
    fn the_restore_database_form() {
        let t = server(true);
        let a = t.admin();
        let b = body(&t.get("/backups/c-shop/restore-database?source=db-backup%2Fshop-db", &a));
        for want in [
            "<option value=\"db-backup/shop-db\" selected>shop-db (archive db-backup)</option>",
            "<option value=\"db-backup/old-db\">old-db (archive db-backup, deleted)</option>",
            "value=\"shop-db-pitr\"",
            "<input id=\"target_time\" name=\"target_time\" type=\"datetime-local\" value=\"2026-12-09T10:13:00\" required step=\"1\" aria-describedby=\"target_time-help\">",
            "The new database runs the same PostgreSQL as <code>shop-db</code>: the image \
             ghcr.io/cloudnative-pg/postgresql:18.7-standard-trixie.",
            "<label for=\"target_time\">Point in time (UTC)</label>",
            "<option value=\"1\" selected>",
            "<input id=\"daily_backup\" name=\"daily_backup\" type=\"checkbox\" value=\"on\" aria-describedby=\"daily_backup-help\">",
            "MainBusCustomerDatabaseBackupTooOld fires after 26 hours",
            "The archives hold: <code>old-db</code>: from 2026-11-25T00:30:00Z to about 2026-12-01T00:30:00Z; \
             <code>shop-db</code>: from 2026-12-02T00:31:00Z to about 2026-12-09T10:13:00Z, moving on while \
             archiving works. While archiving works the window ends about 7 minutes ago: PostgreSQL archives its \
             WAL at the latest every 5 minutes, then uploads it.",
        ] {
            assert!(b.contains(want), "the form lacks {want:?}:\n{b}");
        }
        // A deleted database's archive: CloudNativePG's default, said so.
        let b = body(&t.get("/backups/c-shop/restore-database?source=db-backup%2Fold-db", &a));
        for want in [
            "A deleted database's archive is restored with CloudNativePG's default PostgreSQL major version",
            "add that version's imageName, and apply it with kubectl.",
        ] {
            assert!(b.contains(want), "the form lacks {want:?}:\n{b}");
        }
        let pairs = |name: &'static str, time: &'static str, step: &'static str| {
            vec![
                ("step", step),
                ("source", "db-backup/shop-db"),
                ("name", name),
                ("target_time", time),
                ("instances", "1"),
                ("size", "4"),
                ("daily_backup", "on"),
            ]
        };
        let r = t.post("/backups/c-shop/restore-database", &pairs("copy-db", "2026-12-09T10:25:00", "preview"), &a);
        let b = body(&r);
        assert!(
            r.status == 422 && b.contains("The time is in the future.") && b.contains("value=\"2026-12-09T10:25:00\""),
            "{b}"
        );
        assert!(b.contains(" checked"), "the checkbox is not kept:\n{b}");
        // Never over the running database: its name is refused first.
        let r = t.post("/backups/c-shop/restore-database", &pairs("shop-db", "2026-12-09T10:13:00", "apply"), &a);
        assert!(r.status == 422 && body(&r).contains("A database named shop-db exists already"), "{}", body(&r));
        assert!(t.creates().is_empty());
        let want = vec![
            objects::pitr_database(
                "c-shop",
                "copy-db",
                "db-backup",
                "shop-db",
                "2026-12-09T10:13:00Z",
                1,
                4,
                &Image::Name(SHOP_DB_IMAGE.into()),
            ),
            objects::daily_backup("c-shop", "copy-db"),
        ];
        let b = body(&t.post("/backups/c-shop/restore-database", &pairs("copy-db", "2026-12-09T10:13", "preview"), &a));
        assert!(b.contains(&shown_yaml(&want)), "{b}");
        assert!(b.contains("<input type=\"hidden\" name=\"daily_backup\" value=\"on\">"), "{b}");
        let r = t.post("/backups/c-shop/restore-database", &pairs("copy-db", "2026-12-09T10:13", "apply"), &a);
        assert_eq!(
            (r.status, location(&r)),
            (303, "/backups/c-shop?applied=Cluster/copy-db,ScheduledBackup/copy-db-daily")
        );
        let clusters = "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters";
        assert_eq!(t.fake.list_names(clusters), vec!["copy-db", "shop-db"]);
        assert_eq!(
            t.fake.get(clusters, "shop-db").unwrap()["spec"],
            objects::database("c-shop", "shop-db", 2, 4)["spec"]
        );
    }

    #[test]
    fn a_form_from_another_site_is_refused() {
        let t = server(true);
        let a = t.admin();
        let pairs = [("step", "apply"), ("claim", "data"), ("name", "data-now")];
        for origin in ["https://evil.example", "null"] {
            let r = t.post_from("/backups/c-shop/snapshot", &pairs, &a, origin);
            assert_eq!(r.status, 403, "{origin}");
        }
        let refs: Vec<&SetCookie> = a.iter().collect();
        let r = ui::req("POST", "/backups/c-shop/snapshot", &refs)
            .with_header("Content-Type", "application/x-www-form-urlencoded")
            .with_header("Sec-Fetch-Site", "cross-site")
            .with_body(form::encode(&pairs).as_bytes());
        assert_eq!(t.s.handle(&r).status, 403);
        assert!(t.creates().is_empty());
    }

    /// Each form shows by its own right; the namespace by any of the two.
    #[test]
    fn each_form_needs_its_own_right() {
        let t = server(true);
        t.fake.user("dev-token", "oidc:dev", &["oidc:customer-developers"]);
        t.fake.allow("dev-token", "c-shop", "create", "postgresql.cnpg.io", "clusters");
        let c = vec![t.session(&["customer-developers"], AUTH), t.kube("dev-token", AUTH, NOW + 1800)];
        let r = t.get("/backups/c-shop", &c);
        let b = body(&r);
        assert_eq!(r.status, 200, "{b}");
        assert!(b.contains("Your account may not read claims in c-shop."), "{b}");
        assert!(!b.contains("Snapshot now") && !b.contains("Create a database"), "{b}");
        for (target, want) in [
            ("/backups/c-shop/snapshot", 404),
            ("/backups/c-shop/restore-claim", 404),
            ("/backups/c-shop/database", 404),
            ("/backups/c-shop/restore-database", 200),
        ] {
            assert_eq!(t.get(target, &c).status, want, "{target}");
        }
        let r = t.post("/backups/c-shop/snapshot", &[("step", "apply"), ("claim", "data"), ("name", "x")], &c);
        assert_eq!(r.status, 404);
        assert!(t.creates().is_empty());
    }

    #[test]
    fn a_token_the_api_server_refuses() {
        let t = server(true);
        let c = vec![t.session(&["customer-admins"], AUTH), t.kube("stranger-token", AUTH, NOW + 1800)];
        for target in ["/backups", "/backups/c-shop", "/backups/c-shop/snapshot"] {
            let r = t.get(target, &c);
            let b = body(&r);
            assert_eq!(r.status, 401, "{target}");
            assert!(b.contains(bp::NOT_ACCEPTED), "{target}: {b}");
            assert!(!b.contains("stranger-token"), "{b}");
        }
        assert!(
            body(&t.get("/backups/c-shop", &c))
                .contains("<a href=\"/login?next=%2Fbackups%2Fc-shop\">Sign in again</a>")
        );
        let logs = t.logs();
        assert!(
            logs.contains("backups: the Kubernetes API did not accept the sign-in") && !logs.contains("stranger-token")
        );
    }

    #[test]
    fn other_paths_and_methods_are_404() {
        let t = server(true);
        let a = t.admin();
        for target in [
            "/backups/c-shop/nope",
            "/backups/c-shop/snapshot/x",
            "/backups/C-shop",
            "/backups/kube-system",
            "/backups/longhorn-system",
            "/backups/c-other",
            "/backups/c-mainbus-x",
            "/backups/",
        ] {
            assert_eq!(t.get(target, &a).status, 404, "{target}");
        }
        assert_eq!(t.post("/backups", &[("step", "preview")], &a).status, 404);
        assert_eq!(t.post("/backups/c-shop", &[("step", "preview")], &a).status, 404);
        let refs: Vec<&SetCookie> = a.iter().collect();
        for m in ["PUT", "PATCH", "DELETE"] {
            let r = t.s.handle(&ui::req(m, "/backups/c-shop/snapshot", &refs).with_header("Origin", UI_ORIGIN));
            assert_eq!(r.status, 404, "{m}");
        }
        assert!(t.creates().is_empty());
    }

    /// The identity split over every page and form: the Drop of T checks
    /// each call; here Longhorn is readable so the ServiceAccount is used.
    #[test]
    fn identity_split_over_every_page() {
        let t = server(true);
        t.fake.allow_longhorn_reader();
        let a = t.admin();
        for target in [
            "/backups",
            "/backups/c-shop",
            "/backups/c-shop/snapshot",
            "/backups/c-shop/restore-claim",
            "/backups/c-shop/database",
            "/backups/c-shop/restore-database",
        ] {
            assert_eq!(t.get(target, &a).status, 200, "{target}");
        }
        let r = t.post("/backups/c-shop/snapshot", &[("step", "apply"), ("claim", "data"), ("name", "data-now")], &a);
        assert_eq!(r.status, 303);
        let seen = t.fake.requests();
        assert!(seen.iter().any(|s| s.token == SA_TOKEN), "Longhorn was not read");
        assert!(
            seen.iter().any(|s| s.path == "/apis/authentication.k8s.io/v1/selfsubjectreviews" && s.token == PERSON)
        );
        assert!(seen.iter().any(|s| s.path == "/api/v1/namespaces" && s.token == PERSON));
    }

    /// The UI's conventions on the backups pages: links that leave the UI
    /// open a new tab without opener or referrer, the UI's own stay in the
    /// tab; the header names the user name, the installation and a stage
    /// other than prod.
    #[test]
    fn the_pages_keep_the_ui_conventions() {
        let t = server(true);
        let a = t.admin();
        let mut external = 0;
        let mut pages = Vec::new();
        for target in [
            "/backups",
            "/backups/c-shop",
            "/backups/c-shop/snapshot",
            "/backups/c-shop/restore-claim",
            "/backups/c-shop/database",
            "/backups/c-shop/restore-database",
        ] {
            pages.push((target.to_string(), body(&t.get(target, &a))));
        }
        let pairs = [("step", "preview"), ("claim", "data"), ("name", "data-now")];
        pages.push(("preview".to_string(), body(&t.post("/backups/c-shop/snapshot", &pairs, &a))));
        for (target, b) in &pages {
            assert!(b.contains("Signed in as <strong>ada</strong>") && !b.contains("Ada Lovelace"), "{target}");
            assert!(b.contains("Installation <strong>acme</strong>"), "{target}");
            assert!(b.contains("<a href=\"/backups\">Backups</a>"), "{target}: no nav link");
            for tag in b.split("<a ").skip(1).map(|r| r.split('>').next().unwrap_or("")) {
                if tag.contains("href=\"https://") || tag.contains("href=\"http://") {
                    external += 1;
                    assert!(tag.contains("target=\"_blank\" rel=\"noopener noreferrer\""), "{target}: {tag}");
                } else {
                    assert!(!tag.contains("target="), "{target}: {tag}");
                }
            }
        }
        assert!(external > 0, "no external link seen");
        let (mut s, _p) = new_server_with(|c| {
            c.stage = "lab".into();
            c.backups =
                Some(Backups { api: t.fake.api(), sa_token_file: t.fake.sa_token_file(), grafana_host: String::new() });
        });
        s.now = Box::new(|| NOW);
        let refs: Vec<&SetCookie> = a.iter().collect();
        let b = body(&ui::get(&s, "/backups/c-shop", &refs));
        assert!(b.contains("<strong class=\"stage\">Lab installation, not production</strong>"), "{b}");
        assert!(!b.contains("mainbus-customer-backups"), "a dashboard link without Grafana's host:\n{b}");
    }

    /// Create-only: the pages' source names no other method, as the
    /// library's (crate::backups) test checks its own.
    #[test]
    fn no_write_but_create() {
        for (name, text) in
            [("backups.rs", include_str!("backups.rs")), ("backup_pages.rs", include_str!("backup_pages.rs"))]
        {
            let code = text.split("\n#[cfg(test)]\n").next().unwrap_or(text);
            for word in ["PUT", "PATCH", "DELETE"] {
                assert!(!code.contains(word), "{name} names {word}");
            }
        }
    }

    #[test]
    fn applied_param_parses_only_known_kinds() {
        assert_eq!(
            applied_param("VolumeSnapshot/a,PersistentVolumeClaim/b"),
            vec![("VolumeSnapshot".into(), "a".into()), ("PersistentVolumeClaim".into(), "b".into())]
        );
        for bad in ["", "Secret/db-backup", "a/b/c", "Cluster/a,Cluster/b,Cluster/c,Cluster/d,Cluster/e,Cluster/f"] {
            assert!(applied_param(bad).is_empty(), "{bad:?}");
        }
    }
}
