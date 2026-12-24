//! The MainBus UI: the page a person opens first, signed in through authentik,
//! with a link to every tool of the installation and to support
//! (ADR-0024, https://docs.hardstaq.com/mainbus/naming.html). Plain HTML, one stylesheet, no JavaScript.

mod backup_pages;
mod backups;
pub mod cookie;
mod kubectl;
mod metrics;
pub mod namespaces;
mod pages;

use crate::http::{self, Handler, Request, Response};
use crate::log::Logger;
use crate::oidc;
use cookie::{Flow, KUBE_COOKIE, KUBE_COOKIE_PATH, Session, sign, verify};
use metrics::Metrics;
use pages::Page;
use serde_json::json;
use std::collections::BTreeMap;
use std::sync::Arc;

pub use backups::{BACKUP_GROUPS, Backups, FORM_MARGIN};
pub use kubectl::Kubectl;
pub use namespaces::Customer;

/// One platform tool on the home page. key is its key in mainbus_hostnames
/// (ansible/inventory/group_vars/all.yml); the host comes from the
/// environment, so only the domain differs between installations.
#[derive(Clone, Copy, Debug)]
pub struct Tool {
    pub key: &'static str,
    /// The component's name (https://docs.hardstaq.com/mainbus/naming.html).
    pub name: &'static str,
    /// What it is, for people who never heard the name.
    pub function: &'static str,
    /// Where to open it, after the host.
    pub path: &'static str,
}

/// Every platform tool with a web address, in the order shown. Forgejo's
/// SSH name and the UI itself are not tools to open. mainbus test checks the
/// keys are the platform's web hostnames (tests/render/validate.py).
pub const TOOLS: [Tool; 6] = [
    Tool {
        key: "forgejo",
        name: "Git hosting",
        function: "Git repositories, CI and the container registry (Forgejo)",
        path: "/",
    },
    Tool {
        key: "headlamp",
        name: "Cluster UI",
        function: "Your Kubernetes namespaces and workloads (Headlamp)",
        path: "/",
    },
    Tool {
        key: "monitoring_metrics",
        name: "Monitoring",
        function: "Metrics, logs and dashboards (Grafana)",
        path: "/",
    },
    Tool { key: "vaultwarden", name: "Password manager", function: "Passwords for people (Vaultwarden)", path: "/" },
    Tool { key: "wg_portal", name: "VPN", function: "Your VPN devices and their configuration (WireGuard)", path: "/" },
    Tool { key: "authentik", name: "Identity", function: "Sign-in, password and MFA (authentik)", path: "/if/user/" },
];

/// A tool with its address in this installation.
#[derive(Clone, Debug)]
pub struct Link {
    pub tool: Tool,
    pub url: String,
    /// Reachable only through the VPN (exposure vpn, ADR-0026), not from the
    /// internet.
    pub vpn: bool,
}

/// The installation stages (ADR-0027). Every page marks a stage other than
/// prod.
pub const STAGES: [&str; 3] = ["lab", "pre", "prod"];

/// The exposure values (ADR-0026): vpn, only through the VPN, or public,
/// from the internet too.
pub const EXPOSURES: [&str; 2] = ["vpn", "public"];

/// What the UI needs from its environment (src/bin/mainbus-ui.rs).
pub struct Config {
    /// https://ui.<domain>, no trailing slash.
    pub external_url: String,
    /// The support repository (ADR-0025).
    pub support_url: String,
    /// Where a link to the support repository goes: Forgejo's single
    /// sign-on start with the repository as `redirect_to`, so a person who
    /// is not signed in to Forgejo (which answers 404 for the repository)
    /// arrives signed in. `support_url` stays what the page prints.
    pub support_signin_url: String,
    /// The fallback mail (ADR-0025), for when the sign-in, the VPN or the
    /// support repository is not working.
    pub support_email: String,
    /// The installation's name, the environment's (local, prod, ...).
    pub installation: String,
    /// Its stage (ADR-0027): lab, pre or prod.
    pub stage: String,
    /// Tool key to its exposure, vpn or public (ADR-0026). A tool without
    /// one is shown as vpn, which never promises more than it gives.
    pub exposure: BTreeMap<String, String>,
    /// Signs the cookies; at least 32 bytes.
    pub session_secret: Vec<u8>,
    /// Tool key to its host name.
    pub hosts: BTreeMap<String, String>,
    pub version: String,
    pub log: Logger,
    /// Turns on the namespaces page (namespaces.rs); None leaves it out.
    pub customer: Option<Customer>,
    /// Turns on the backups pages (backups.rs); None leaves them out.
    pub backups: Option<Backups>,
    /// Turns on the command line page (kubectl.rs); None leaves it out.
    pub kubectl: Option<Kubectl>,
}

const SESSION_COOKIE: &str = "mainbus_ui_session";
const FLOW_COOKIE: &str = "mainbus_ui_flow";
/// A working day: people sign in again the next morning, and someone
/// removed from authentik loses the UI within this time at worst.
const SESSION_TTL: i64 = 12 * 3600;
/// Time to finish signing in at authentik (MFA included).
const FLOW_TTL: i64 = 10 * 60;

/// The only places a sign-in may return to besides the home page, so the
/// parameter can never send anyone elsewhere: the namespaces page, the
/// backups page, a customer namespace's backups page, and the command line
/// page.
fn next_path_ok(p: &str) -> bool {
    match p {
        "/namespaces" | "/backups" | "/kubectl" => true,
        _ => p
            .strip_prefix("/backups/")
            .is_some_and(|ns| namespaces::namespace_param(ns.to_string()).as_deref() == Some(ns)),
    }
}

const STYLE_CSS: &str = include_str!("../../static/style.css");
/// The brand files (rust/static/README.md): the lockup "hardstaq mark and
/// MainBus" for a light and for a dark page, and the tab icon. SVG text, so
/// the Content-Security-Policy's img-src 'self' is all they need.
const LOGO_LIGHT_SVG: &str = include_str!("../../static/logo-light.svg");
const LOGO_DARK_SVG: &str = include_str!("../../static/logo-dark.svg");
const FAVICON_SVG: &str = include_str!("../../static/favicon.svg");

/// Serves the UI on one handler and health and metrics on another, so the
/// Ingress, which routes only the first port, never exposes them.
pub struct Server {
    pub cfg: Config,
    oidc: oidc::Client,
    tools: Vec<Link>,
    csp: String,
    metrics: Metrics,
    /// Unix seconds now; tests move it.
    pub now: Box<dyn Fn() -> i64 + Send + Sync>,
}

/// The app port's handler, for the Ingress.
pub struct App(pub Arc<Server>);
/// The ops port's handler: the kubelet's probes and the monitoring stack's scrapes.
pub struct Ops(pub Arc<Server>);

impl Handler for App {
    fn serve(&self, req: &Request) -> Response {
        self.0.handle(req)
    }
}

impl Handler for Ops {
    fn serve(&self, req: &Request) -> Response {
        self.0.handle_ops(req)
    }
}

/// scheme://host of an https URL, or None.
fn https_origin(u: &str) -> Option<String> {
    let rest = u.strip_prefix("https://")?;
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    let host = authority.rsplit('@').next().unwrap_or("");
    (!host.is_empty()).then(|| format!("https://{host}"))
}

impl Server {
    /// Checks the configuration.
    pub fn new(cfg: Config, oidc: oidc::Client) -> Result<Server, String> {
        if cfg.session_secret.len() < 32 {
            return Err("session secret shorter than 32 bytes".to_string());
        }
        if !cfg.external_url.starts_with("https://") {
            return Err(format!("external URL {:?} is not https", cfg.external_url));
        }
        for (what, keys) in [("hosts", &cfg.hosts), ("exposure", &cfg.exposure)] {
            let unknown: Vec<&str> =
                keys.keys().filter(|k| !TOOLS.iter().any(|t| t.key == k.as_str())).map(|s| s.as_str()).collect();
            if !unknown.is_empty() {
                return Err(format!("{what} for unknown tools: [{}]", unknown.join(" ")));
            }
        }
        if let Some((k, v)) = cfg.exposure.iter().find(|(_, v)| !EXPOSURES.contains(&v.as_str())) {
            return Err(format!("exposure {v:?} for {k} is not vpn or public"));
        }
        if !STAGES.contains(&cfg.stage.as_str()) {
            return Err(format!("stage {:?} is not lab, pre or prod", cfg.stage));
        }
        let tools = TOOLS
            .iter()
            .filter_map(|t| {
                let h = cfg.hosts.get(t.key).filter(|h| !h.is_empty())?;
                let vpn = cfg.exposure.get(t.key).is_none_or(|e| e != "public");
                Some(Link { tool: *t, url: format!("https://{h}{}", t.path), vpn })
            })
            .collect();
        if let Some(c) = &cfg.customer {
            c.quota.check()?;
        }
        if let Some(k) = &cfg.kubectl {
            k.check(&cfg.installation)?;
        }
        // Sign-out answers with a redirect to authentik's end-session page, and a
        // stale namespaces form goes to authentik through /login. Browsers check
        // every redirect of a form submission against form-action, so
        // authentik's origin is in it; with 'self' alone the browser stops the
        // redirect and sign-out does nothing.
        let authentik =
            https_origin(&oidc.issuer).ok_or_else(|| format!("issuer {:?} is not an https URL", oidc.issuer))?;
        let csp = format!(
            "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self' {authentik}; \
             frame-ancestors 'none'; base-uri 'none'"
        );
        Ok(Server { cfg, oidc, tools, csp, metrics: Metrics::default(), now: Box::new(crate::clock::now_unix) })
    }

    /// The app: every answer gets the security headers and is counted.
    pub fn handle(&self, req: &Request) -> Response {
        let mut resp = self.route(req);
        // No script at all, styles and images only from here, forms only to
        // here and to authentik (new), never in a frame.
        resp.set("Content-Security-Policy", &self.csp);
        resp.set("X-Content-Type-Options", "nosniff");
        resp.set("Referrer-Policy", "same-origin");
        self.metrics.request(resp.status);
        resp
    }

    fn route(&self, req: &Request) -> Response {
        if let Some(r) = http::clean_redirect(req) {
            return r;
        }
        let get = req.method == "GET" || req.method == "HEAD";
        match (get, req.method.as_str(), req.path.as_str()) {
            (true, _, "/static") => Response::redirect(req, "/static/", 307),
            (true, _, p) if p.starts_with("/static/") => static_file(&p["/static/".len()..]),
            (true, _, "/") => self.home(req),
            (true, _, "/support") => self.support(req),
            (true, _, "/login") => self.login(req),
            (true, _, "/auth/callback") => self.callback(req),
            (_, "POST", "/logout") => self.logout(req),
            (true, _, "/namespaces") => self.namespaces(req),
            (true, _, "/namespaces/status") => self.namespace_status(req),
            (_, "POST", "/namespaces") => self.create_namespace(req),
            (true, _, "/backups") => self.backups_list(req),
            (_, _, p) if p.starts_with("/backups/") => self.backups_page(req),
            (true, _, "/kubectl") => self.kubectl_page(req),
            (true, _, "/kubectl/cluster") => self.kubectl_cluster(),
            _ => self.not_found(),
        }
    }

    fn not_found(&self) -> Response {
        self.render(
            404,
            pages::error,
            Page { title: "Not found", message: "There is no page at this address.", ..Default::default() },
        )
    }

    /// Serves the kubelet's probes and the monitoring stack's scrapes.
    pub fn handle_ops(&self, req: &Request) -> Response {
        if let Some(r) = http::clean_redirect(req) {
            return r;
        }
        let get = req.method == "GET" || req.method == "HEAD";
        match (get, req.path.as_str()) {
            // Ready as soon as it serves: the UI depends on authentik only to sign
            // people in, and the support page must work while authentik is down.
            (true, "/healthz") | (true, "/readyz") => {
                let mut r = Response::new(200);
                r.set("Content-Type", "text/plain; charset=utf-8");
                r.body = b"ok\n".to_vec();
                r
            }
            (true, "/metrics") => {
                let mut r = Response::new(200);
                r.set("Content-Type", "text/plain; version=0.0.4");
                r.body = self.metrics.write(&self.cfg.version).into_bytes();
                r
            }
            // Go's ServeMux: a route asked with another method.
            (false, "/healthz" | "/readyz" | "/metrics") => {
                let mut r = Response::text(405, "Method Not Allowed");
                r.set("Allow", "GET, HEAD");
                r
            }
            _ => Response::text(404, "404 page not found"),
        }
    }

    /// Every page names the installation and its stage, and knows the
    /// fallback mail.
    fn render(&self, status: u16, page: fn(&Page) -> String, p: Page) -> Response {
        let can_backup = self.may_backup(p.user);
        let can_kubectl = self.may_kubectl(p.user);
        let p = Page {
            can_backup,
            can_kubectl,
            installation: &self.cfg.installation,
            stage: &self.cfg.stage,
            support_email: &self.cfg.support_email,
            ..p
        };
        let mut r = Response::new(status);
        r.set("Content-Type", "text/html; charset=utf-8");
        r.set("Cache-Control", "no-store");
        r.body = page(&p).into_bytes();
        r
    }

    fn current_user(&self, req: &Request) -> Option<Session> {
        verify(&self.cfg.session_secret, &req.cookie(SESSION_COOKIE)?, (self.now)())
    }

    fn home(&self, req: &Request) -> Response {
        let Some(user) = self.current_user(req) else {
            return Response::redirect(req, "/login", 303);
        };
        let can_manage = self.may_manage(Some(&user));
        self.render(
            200,
            pages::home,
            Page {
                title: "MainBus",
                user: Some(&user),
                tools: &self.tools,
                support_url: &self.cfg.support_url,
                support_signin_url: &self.cfg.support_signin_url,
                can_manage,
                ..Default::default()
            },
        )
    }

    fn support(&self, req: &Request) -> Response {
        let user = self.current_user(req);
        self.render(
            200,
            pages::support,
            Page {
                title: "Support",
                user: user.as_ref(),
                support_url: &self.cfg.support_url,
                support_signin_url: &self.cfg.support_signin_url,
                ..Default::default()
            },
        )
    }

    fn set_cookie(r: &mut Response, name: &str, value: &str, path: &str, ttl: i64) {
        // Lax: the browser sends it on the top-level redirect back from authentik.
        r.add("Set-Cookie", &format!("{name}={value}; Path={path}; Max-Age={ttl}; HttpOnly; Secure; SameSite=Lax"));
    }

    fn clear_cookie(r: &mut Response, name: &str, path: &str) {
        r.add("Set-Cookie", &format!("{name}=; Path={path}; Max-Age=0; HttpOnly; Secure; SameSite=Lax"));
    }

    fn login(&self, req: &Request) -> Response {
        let next = req.query_value("next");
        let f = Flow {
            state: oidc::new_verifier(),
            nonce: oidc::new_verifier(),
            verifier: oidc::new_verifier(),
            next: if next_path_ok(&next) { next } else { String::new() },
            expiry: (self.now)() + FLOW_TTL,
        };
        let auth_url = match self.oidc.auth_url(&f.state, &f.nonce, &f.verifier) {
            Ok(u) => u,
            Err(e) => {
                self.cfg.log.error("sign-in: authentik is not reachable", &[("err", json!(e))]);
                return self.render(
                    502,
                    pages::error,
                    Page {
                        title: "Sign-in unavailable",
                        message: "The sign-in service cannot be reached. Try again in a minute; if it \
                                  persists, contact support.",
                        ..Default::default()
                    },
                );
            }
        };
        let value = sign(&self.cfg.session_secret, &f);
        let mut r = Response::redirect(req, &auth_url, 302);
        Self::set_cookie(&mut r, FLOW_COOKIE, &value, "/auth/", FLOW_TTL);
        r
    }

    fn callback(&self, req: &Request) -> Response {
        let q = req.query_pairs();
        let get = |k: &str| crate::form::get(&q, k).to_string();
        let e = get("error");
        if !e.is_empty() {
            self.metrics.failure();
            let desc = get("error_description");
            let msg = format!("The sign-in service refused the sign-in: {}", if desc.is_empty() { &e } else { &desc });
            return self.render(
                403,
                pages::error,
                Page { title: "Sign-in refused", message: &msg, ..Default::default() },
            );
        }
        let flow: Option<Flow> = req
            .cookie(FLOW_COOKIE)
            .and_then(|c| verify(&self.cfg.session_secret, &c, (self.now)()))
            .filter(|f: &Flow| get("state") == f.state);
        let Some(f) = flow else {
            self.metrics.failure();
            return self.render(
                400,
                pages::error,
                Page {
                    title: "Sign-in expired",
                    message: "This sign-in was not started here or took too long. Start again from the home page.",
                    ..Default::default()
                },
            );
        };
        // The ID token itself too: the backups pages send it to the
        // Kubernetes API server as the person's own bearer token.
        let signed_in = match self.oidc.exchange_tokens(&get("code"), &f.verifier, &f.nonce) {
            Ok(s) => s,
            Err(e) => {
                self.metrics.failure();
                self.cfg.log.warn("sign-in failed", &[("err", json!(e))]);
                let mut r = self.render(
                    502,
                    pages::error,
                    Page {
                        title: "Sign-in failed",
                        message: "The sign-in service's answer could not be used. Try again; if it persists, contact support.",
                        ..Default::default()
                    },
                );
                Self::clear_cookie(&mut r, FLOW_COOKIE, "/auth/");
                return r;
            }
        };
        let now = (self.now)();
        let claims = signed_in.claims;
        let sess = Session {
            sub: claims.subject.unwrap_or_default(),
            name: claims.name.unwrap_or_default(),
            email: claims.email.unwrap_or_default(),
            username: claims.username.unwrap_or_default(),
            groups: claims.groups,
            auth_time: now,
            expiry: now + SESSION_TTL,
        };
        let value = sign(&self.cfg.session_secret, &sess);
        let kube = self.kube_cookie(&sess, &signed_in.id_token, signed_in.expiry, now);
        self.metrics.success();
        self.cfg.log.info("signed in", &[("user", json!(sess.username))]);
        let target = if next_path_ok(&f.next) { f.next.as_str() } else { "/" };
        let mut r = Response::redirect(req, target, 303);
        Self::clear_cookie(&mut r, FLOW_COOKIE, "/auth/");
        Self::set_cookie(&mut r, SESSION_COOKIE, &value, "/", SESSION_TTL);
        if let Some((value, ttl)) = kube {
            Self::set_cookie(&mut r, KUBE_COOKIE, &value, KUBE_COOKIE_PATH, ttl);
        }
        r
    }

    /// Ends the UI's session, then authentik's (its end-session page), so the
    /// next sign-in asks for the password again.
    fn logout(&self, req: &Request) -> Response {
        if !self.same_origin(req) {
            let user = self.current_user(req);
            return self.render(
                403,
                pages::error,
                Page {
                    title: "Refused",
                    user: user.as_ref(),
                    message: "This form was sent from another site. Open the UI and try again.",
                    ..Default::default()
                },
            );
        }
        let target = match self.oidc.end_session_url() {
            Ok(u) if !u.is_empty() => u,
            _ => "/support".to_string(),
        };
        let mut r = Response::redirect(req, &target, 303);
        Self::clear_cookie(&mut r, SESSION_COOKIE, "/");
        // The person's Kubernetes token goes with the session.
        Self::clear_cookie(&mut r, KUBE_COOKIE, KUBE_COOKIE_PATH);
        r
    }
}

/// The stylesheet and the three brand files, and Go's file server answers for
/// anything else there.
fn static_file(name: &str) -> Response {
    let (content_type, body) = match name {
        "style.css" => ("text/css; charset=utf-8", STYLE_CSS),
        "logo-light.svg" => ("image/svg+xml", LOGO_LIGHT_SVG),
        "logo-dark.svg" => ("image/svg+xml", LOGO_DARK_SVG),
        "favicon.svg" => ("image/svg+xml", FAVICON_SVG),
        // The directory, as Go's file server lists it (sorted by name).
        "" => {
            let mut r = Response::new(200);
            r.set("Content-Type", "text/html; charset=utf-8");
            r.body = b"<!doctype html>\n<meta name=\"viewport\" content=\"width=device-width\">\n<pre>\n\
                       <a href=\"favicon.svg\">favicon.svg</a>\n\
                       <a href=\"logo-dark.svg\">logo-dark.svg</a>\n\
                       <a href=\"logo-light.svg\">logo-light.svg</a>\n\
                       <a href=\"style.css\">style.css</a>\n</pre>\n"
                .to_vec();
            return r;
        }
        _ => return Response::text(404, "404 page not found"),
    };
    let mut r = Response::new(200);
    r.set("Content-Type", content_type);
    r.body = body.as_bytes().to_vec();
    r
}

/// A commit's first 7 characters, or "" if it is not lowercase hex.
pub fn short_sha(sha: &str) -> String {
    let s: String = sha.chars().take(7).collect();
    if s.chars().all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c)) { s } else { String::new() }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::form;
    use crate::testing::SetCookie;
    use crate::testing::oidc::Provider;
    use serde_json::json;

    pub fn new_server() -> (Server, Provider) {
        new_server_with(|_| {})
    }

    /// new_server with its configuration changed first.
    pub fn new_server_with(edit: impl FnOnce(&mut Config)) -> (Server, Provider) {
        try_new_server_with(edit).expect("new")
    }

    /// new_server_with, or what Server::new refused.
    pub fn try_new_server_with(edit: impl FnOnce(&mut Config)) -> Result<(Server, Provider), String> {
        let p = Provider::new();
        p.set_claims(json!({"sub": "u1", "email": "ada@example.test", "name": "Ada Lovelace",
            "preferred_username": "ada", "groups": ["customer-admins"]}));
        let oc = oidc::Client::new(
            &p.issuer(),
            "mainbus-ui",
            "s3cret",
            "https://ui.example.test/auth/callback",
            &["openid", "email", "profile"],
            p.client(),
        );
        let hosts = [
            ("authentik", "auth.example.test"),
            ("forgejo", "git.example.test"),
            ("headlamp", "console.example.test"),
            ("monitoring_metrics", "grafana.example.test"),
            ("vaultwarden", "pass.example.test"),
            ("wg_portal", "vpn.example.test"),
        ]
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
        let mut cfg = Config {
            external_url: "https://ui.example.test".into(),
            support_url: "https://git.example.test/mainbus-support/support".into(),
            support_signin_url: "https://git.example.test/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport"
                .into(),
            support_email: "help@example.test".into(),
            installation: "acme".into(),
            stage: "prod".into(),
            exposure: BTreeMap::new(),
            session_secret: b"0123456789abcdef0123456789abcdef".to_vec(),
            hosts,
            version: "dev".into(),
            log: Logger::discard(),
            customer: None,
            backups: None,
            kubectl: None,
        };
        edit(&mut cfg);
        Ok((Server::new(cfg, oc)?, p))
    }

    /// A request as the browser sends it, with these cookies.
    pub fn req(method: &str, target: &str, cookies: &[&SetCookie]) -> Request {
        let mut r = Request::new(method, target).unwrap().with_header("Host", "ui.example.test");
        if !cookies.is_empty() {
            let c = cookies.iter().map(|c| format!("{}={}", c.name, c.value)).collect::<Vec<_>>().join("; ");
            r = r.with_header("Cookie", &c);
        }
        r
    }

    pub fn get(s: &Server, target: &str, cookies: &[&SetCookie]) -> Response {
        s.handle(&req("GET", target, cookies))
    }

    pub fn body(r: &Response) -> String {
        String::from_utf8_lossy(&r.body).into_owned()
    }

    pub fn location(r: &Response) -> &str {
        r.header("Location").unwrap_or("")
    }

    fn query_of(u: &str) -> Vec<(String, String)> {
        form::parse_query(u.split_once('?').map(|x| x.1).unwrap_or(""))
    }

    /// Runs the whole flow against the fake provider and returns the session
    /// cookie.
    pub fn sign_in(s: &Server, p: &Provider) -> SetCookie {
        let resp = get(s, "/login", &[]);
        assert_eq!(resp.status, 302, "/login");
        let flow = crate::testing::cookie(&resp, FLOW_COOKIE).expect("/login set no flow cookie");
        let q = query_of(location(&resp));
        let code = p.authorize(&q);
        let target = format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state")));
        let resp = get(s, &target, &[&flow]);
        assert_eq!(resp.status, 303, "/auth/callback: {}", body(&resp));
        crate::testing::cookie(&resp, SESSION_COOKIE).expect("callback set no session cookie")
    }

    #[test]
    fn home_redirects_to_sign_in() {
        let (s, _) = new_server();
        let resp = get(&s, "/", &[]);
        assert_eq!((resp.status, location(&resp)), (303, "/login"));
    }

    #[test]
    fn login_redirects_to_authentik_with_pkce() {
        let (s, p) = new_server();
        let resp = get(&s, "/login", &[]);
        let loc = location(&resp).to_string();
        assert!(loc.starts_with(&(p.issuer() + "authorize?")), "Location {loc}");
        assert_eq!(form::get(&query_of(&loc), "code_challenge_method"), "S256");
        let c = crate::testing::cookie(&resp, FLOW_COOKIE).unwrap();
        assert!(
            c.http_only && c.secure && c.same_site == "Lax",
            "flow cookie {c:?} must be HttpOnly, Secure, SameSite=Lax"
        );
        assert_eq!((c.path.as_str(), c.max_age), ("/auth/", Some(600)));
        // The verifier stays in the signed cookie, never in the URL.
        assert!(!loc.contains("code_verifier"));
    }

    #[test]
    fn sign_in_shows_every_tool() {
        let (s, p) = new_server();
        let resp = get(&s, "/login", &[]);
        let flow = crate::testing::cookie(&resp, FLOW_COOKIE).unwrap();
        let q = query_of(location(&resp));
        let code = p.authorize(&q);
        let resp = get(
            &s,
            &format!("/auth/callback?code={code}&state={}", form::query_escape(form::get(&q, "state"))),
            &[&flow],
        );
        let c = crate::testing::cookie(&resp, SESSION_COOKIE).unwrap();
        assert!(c.http_only && c.secure, "session cookie {c:?} must be HttpOnly and Secure");
        assert_eq!((c.path.as_str(), c.max_age), ("/", Some(43_200)));
        let sess = crate::testing::cookie(&resp, SESSION_COOKIE).unwrap();
        let resp = get(&s, "/", &[&sess]);
        assert_eq!(resp.status, 200);
        let page = body(&resp);
        // The header says who is signed in by the user name, not the real name.
        assert!(page.contains("Signed in as <strong>ada</strong>"), "home page lacks the user name");
        assert!(!page.contains("Ada Lovelace"), "home page shows the real name");
        for want in [
            r#"href="https://auth.example.test/if/user/""#,
            r#"href="https://git.example.test/""#,
            r#"href="https://console.example.test/""#,
            r#"href="https://grafana.example.test/""#,
            r#"href="https://pass.example.test/""#,
            r#"href="https://vpn.example.test/""#,
            r#"href="https://git.example.test/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport""#,
        ] {
            assert!(page.contains(want), "home page lacks {want}");
        }
    }

    #[test]
    fn pages_name_the_installation() {
        let (s, p) = new_server();
        let sess = sign_in(&s, &p);
        for page in [body(&get(&s, "/", &[&sess])), body(&get(&s, "/support", &[])), body(&get(&s, "/nope", &[]))] {
            assert!(page.contains("Installation <strong>acme</strong>"), "no installation: {page}");
            assert!(!page.contains(r#"class="stage""#), "prod is marked: {page}");
        }
        assert!(body(&get(&s, "/support", &[])).contains("<title>Support (acme)</title>"));
    }

    #[test]
    fn a_test_stage_is_marked_on_every_page() {
        for (stage, mark) in
            [("lab", "Lab installation, not production"), ("pre", "Pre-production installation, not production")]
        {
            let (s, p) = new_server_with(|c| c.stage = stage.into());
            let sess = sign_in(&s, &p);
            for page in [body(&get(&s, "/", &[&sess])), body(&get(&s, "/support", &[]))] {
                assert!(page.contains(&format!(r#"<strong class="stage">{mark}</strong>"#)), "{stage}: {page}");
            }
            assert!(body(&get(&s, "/support", &[])).contains(&format!("<title>Support (acme, {stage})</title>")));
        }
    }

    #[test]
    fn home_says_which_tools_need_the_vpn() {
        // Every tool on the VPN, the default (ADR-0026).
        let (s, p) = new_server();
        let page = body(&get(&s, "/", &[&sign_in(&s, &p)]));
        assert!(page.contains("They open only while your VPN is connected."), "{page}");
        assert_eq!(page.matches(r#"<span class="access">VPN</span>"#).count(), TOOLS.len());
        // Forgejo public: only the others are marked, and the sentence says so.
        let (s, p) = new_server_with(|c| {
            c.exposure = [("forgejo", "public"), ("headlamp", "vpn")]
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect()
        });
        let page = body(&get(&s, "/", &[&sign_in(&s, &p)]));
        assert!(page.contains("Those marked VPN open only while your VPN is connected."), "{page}");
        assert!(!page.contains("They open only while"), "{page}");
        assert_eq!(page.matches(r#"<span class="access">VPN</span>"#).count(), TOOLS.len() - 1);
        let forgejo = page.split(r#"href="https://git.example.test/""#).nth(1).unwrap().split("</li>").next().unwrap();
        assert!(!forgejo.contains(r#"class="access""#), "Forgejo is public but marked: {forgejo}");
        // Every tool public: no promise of a VPN at all.
        let (s, p) =
            new_server_with(|c| c.exposure = TOOLS.iter().map(|t| (t.key.to_string(), "public".to_string())).collect());
        let page = body(&get(&s, "/", &[&sign_in(&s, &p)]));
        assert!(!page.contains(r#"class="access""#) && !page.contains("VPN is connected"), "{page}");
    }

    #[test]
    fn new_refuses_a_bad_stage_or_exposure() {
        let cfg = |stage: &str, exposure: &[(&str, &str)]| Config {
            external_url: "https://ui.example.test".into(),
            support_url: String::new(),
            support_signin_url: String::new(),
            support_email: String::new(),
            installation: String::new(),
            stage: stage.into(),
            exposure: exposure.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect(),
            session_secret: b"0123456789abcdef0123456789abcdef".to_vec(),
            hosts: BTreeMap::new(),
            version: String::new(),
            log: Logger::discard(),
            customer: None,
            backups: None,
            kubectl: None,
        };
        for (c, want) in [
            (cfg("staging", &[]), r#"stage "staging" is not lab, pre or prod"#),
            (cfg("", &[]), r#"stage "" is not lab, pre or prod"#),
            (cfg("prod", &[("forgejo", "internet")]), r#"exposure "internet" for forgejo is not vpn or public"#),
            (cfg("prod", &[("nope", "vpn")]), "exposure for unknown tools: [nope]"),
        ] {
            assert_eq!(Server::new(c, bare_oidc("")).err().as_deref(), Some(want));
        }
    }

    #[test]
    fn every_tool_has_a_host_and_every_host_a_tool() {
        let (s, _) = new_server();
        assert_eq!(s.tools.len(), TOOLS.len());
    }

    fn bare_oidc(issuer: &str) -> oidc::Client {
        oidc::Client::new(issuer, "", "", "", &[], crate::testing::tls::plain_client())
    }

    #[test]
    fn unknown_tool_key_is_refused() {
        let hosts = [("forgejo", "git.example.test"), ("nope", "x.example.test")]
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        let cfg = Config {
            external_url: "https://ui.example.test".into(),
            support_url: String::new(),
            support_signin_url: String::new(),
            support_email: String::new(),
            installation: String::new(),
            stage: "prod".into(),
            exposure: BTreeMap::new(),
            session_secret: b"0123456789abcdef0123456789abcdef".to_vec(),
            hosts,
            version: String::new(),
            log: Logger::discard(),
            customer: None,
            backups: None,
            kubectl: None,
        };
        let err = Server::new(cfg, bare_oidc("")).err().expect("an unknown tool key was accepted");
        assert_eq!(err, "hosts for unknown tools: [nope]");
    }

    #[test]
    fn callback_refuses_another_state() {
        let (s, p) = new_server();
        let resp = get(&s, "/login", &[]);
        let flow = crate::testing::cookie(&resp, FLOW_COOKIE).unwrap();
        let code = p.authorize(&query_of(location(&resp)));
        let resp = get(&s, &format!("/auth/callback?code={code}&state=forged"), &[&flow]);
        assert_eq!(resp.status, 400, "forged state");
        assert!(crate::testing::cookie(&resp, SESSION_COOKIE).is_none(), "a session was created");
    }

    #[test]
    fn callback_without_flow_cookie() {
        let (s, _) = new_server();
        assert_eq!(get(&s, "/auth/callback?code=x&state=y", &[]).status, 400);
    }

    #[test]
    fn callback_shows_authentik_errors() {
        let (s, _) = new_server();
        let resp = get(&s, "/auth/callback?error=access_denied&error_description=not+allowed", &[]);
        assert!(resp.status == 403 && body(&resp).contains("not allowed"), "{} {}", resp.status, body(&resp));
    }

    #[test]
    fn tampered_session_is_refused() {
        let (s, p) = new_server();
        let mut sess = sign_in(&s, &p);
        let mut v = sess.value.into_bytes();
        v[2] ^= 1;
        sess.value = String::from_utf8(v).unwrap();
        assert_eq!(get(&s, "/", &[&sess]).status, 303, "tampered session");
    }

    #[test]
    fn flow_cookie_cannot_authenticate_home() {
        let (s, _) = new_server();
        let login = get(&s, "/login", &[]);
        assert_eq!(login.status, 302);
        let mut forged = crate::testing::cookie(&login, FLOW_COOKIE).unwrap();
        forged.name = SESSION_COOKIE.to_string();
        let home = get(&s, "/", &[&forged]);
        assert_eq!((home.status, location(&home)), (303, "/login"));
    }

    #[test]
    fn expired_session_is_refused() {
        let (mut s, p) = new_server();
        let sess = sign_in(&s, &p);
        s.now = Box::new(|| crate::clock::now_unix() + 13 * 3600);
        assert_eq!(get(&s, "/", &[&sess]).status, 303, "expired session");
    }

    #[test]
    fn logout_clears_the_session() {
        let (s, p) = new_server();
        let sess = sign_in(&s, &p);
        let resp = s.handle(&req("POST", "/logout", &[&sess]));
        assert_eq!((resp.status, location(&resp).to_string()), (303, p.issuer() + "end-session/"));
        let c = crate::testing::cookie(&resp, SESSION_COOKIE).expect("session cookie not cleared");
        assert!(c.max_age.unwrap_or(1) <= 0 && c.value.is_empty(), "session cookie not cleared: {c:?}");
    }

    #[test]
    fn logout_refuses_another_site() {
        let (s, p) = new_server();
        let sess = sign_in(&s, &p);
        for (hdr, val) in [("Origin", "https://evil.example"), ("Origin", "null"), ("Sec-Fetch-Site", "cross-site")] {
            let resp = s.handle(&req("POST", "/logout", &[&sess]).with_header(hdr, val));
            assert_eq!(resp.status, 403, "{hdr}: {val}");
            assert!(crate::testing::cookie(&resp, SESSION_COOKIE).is_none(), "{hdr}: {val} cleared session");
            assert!(crate::testing::cookie(&resp, KUBE_COOKIE).is_none(), "{hdr}: {val} cleared kube cookie");
        }
        for (hdr, val) in [("Origin", "https://ui.example.test"), ("Sec-Fetch-Site", "same-origin")] {
            let resp = s.handle(&req("POST", "/logout", &[&sess]).with_header(hdr, val));
            assert_eq!(resp.status, 303, "{hdr}: {val}");
            let sc = crate::testing::cookie(&resp, SESSION_COOKIE).expect("session cookie not cleared");
            assert!(sc.max_age.unwrap_or(1) <= 0 && sc.value.is_empty(), "{hdr}: {val} session {sc:?}");
            let kc = crate::testing::cookie(&resp, KUBE_COOKIE).expect("kube cookie not cleared");
            assert!(kc.max_age.unwrap_or(1) <= 0 && kc.value.is_empty(), "{hdr}: {val} kube {kc:?}");
        }
    }

    /// The sign-out form's answer redirects to authentik, another origin, and so
    /// does a stale namespaces form through /login. Browsers check every
    /// redirect of a form submission against the form page's form-action,
    /// so authentik's origin must be in it, or the browser stops the redirect and
    /// sign-out does nothing.
    #[test]
    fn forms_may_redirect_to_authentik() {
        let (s, p) = new_server();
        let sess = sign_in(&s, &p);
        let home = get(&s, "/", &[&sess]);
        assert!(body(&home).contains(r#"action="/logout""#), "home page has no sign-out form");
        let resp = s.handle(&req("POST", "/logout", &[&sess]));
        let loc = location(&resp);
        let authentik = https_origin(loc).unwrap_or_else(|| panic!("logout Location {loc:?}"));
        let csp = home.header("Content-Security-Policy").unwrap();
        let form_action: Vec<&str> = csp
            .split(';')
            .map(|d| d.split_whitespace().collect::<Vec<_>>())
            .find(|f| f.first() == Some(&"form-action"))
            .map(|f| f[1..].to_vec())
            .unwrap_or_default();
        assert!(
            form_action.contains(&"'self'") && form_action.contains(&authentik.as_str()),
            "form-action {form_action:?} does not allow 'self' and authentik's origin {authentik}"
        );
    }

    #[test]
    fn support_needs_no_sign_in() {
        // When authentik is down, support is what people need.
        let (s, _) = new_server();
        let resp = get(&s, "/support", &[]);
        let page = body(&resp);
        assert!(
            resp.status == 200
                && page.contains("https://git.example.test/mainbus-support/support")
                && page.contains(r#"<a href="mailto:help@example.test">help@example.test</a>"#),
            "support: {} {page}",
            resp.status
        );
    }

    #[test]
    fn support_links_start_the_sign_in_and_the_text_stays_the_repository() {
        // Forgejo answers 404 for the support repository to a person who is
        // not signed in to it. The link's target starts single sign-on and
        // returns to the repository; the support page still prints the plain
        // repository address, and no link goes to the bare repository.
        let (s, p) = new_server();
        let sess = sign_in(&s, &p);
        let signin = "https://git.example.test/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport";
        let plain = "https://git.example.test/mainbus-support/support";
        let home = body(&get(&s, "/", &[&sess]));
        let support = body(&get(&s, "/support", &[]));
        for (name, page) in [("home", &home), ("support", &support)] {
            let link = format!(r#"<a href="{signin}" target="_blank" rel="noopener noreferrer">"#);
            assert!(page.contains(&link), "{name} page: no link {link}");
            assert!(!page.contains(&format!(r#"href="{plain}""#)), "{name} page links the bare repository");
        }
        assert!(
            support.contains(&format!("{signin}\" target=\"_blank\" rel=\"noopener noreferrer\">{plain}</a>")),
            "support page: the text of the link is not the plain repository address"
        );
        assert!(home.contains("open the support repository</a>"));
    }

    #[test]
    fn security_headers() {
        let (s, p) = new_server();
        let resp = get(&s, "/support", &[]);
        let authentik = p.issuer().trim_end_matches('/').to_string();
        for (k, want) in [
            (
                "Content-Security-Policy",
                format!(
                    "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self' {authentik}; \
                     frame-ancestors 'none'; base-uri 'none'"
                ),
            ),
            ("X-Content-Type-Options", "nosniff".to_string()),
            ("Referrer-Policy", "same-origin".to_string()),
        ] {
            assert_eq!(resp.header(k), Some(want.as_str()), "{k}");
        }
    }

    #[test]
    fn static_stylesheet() {
        let (s, _) = new_server();
        let resp = get(&s, "/static/style.css", &[]);
        assert!(resp.status == 200 && resp.header("Content-Type").unwrap().starts_with("text/css"));
        assert_eq!(
            (get(&s, "/static", &[]).status, location(&get(&s, "/static", &[])).to_string()),
            (307, "/static/".into())
        );
        assert_eq!(get(&s, "/static/nope.css", &[]).status, 404);
    }

    #[test]
    fn static_logos_and_favicon() {
        let (s, _) = new_server();
        // The three brand files: SVG text, served with their own content
        // type, to anyone (the support and error pages carry them too).
        for (name, bytes) in [
            ("logo-light.svg", include_str!("../../static/logo-light.svg")),
            ("logo-dark.svg", include_str!("../../static/logo-dark.svg")),
            ("favicon.svg", include_str!("../../static/favicon.svg")),
        ] {
            let resp = get(&s, &format!("/static/{name}"), &[]);
            assert_eq!(resp.status, 200, "{name}");
            assert_eq!(resp.header("Content-Type"), Some("image/svg+xml"), "{name}");
            assert_eq!(body(&resp), bytes, "{name}");
            assert!(body(&resp).starts_with("<svg "), "{name} is not plain SVG text");
        }
        // The two lockups differ (white or carbon text).
        assert_ne!(include_str!("../../static/logo-light.svg"), include_str!("../../static/logo-dark.svg"));
        // The directory lists the files, and a name that is none stays 404.
        let listing = body(&get(&s, "/static/", &[]));
        for name in ["favicon.svg", "logo-dark.svg", "logo-light.svg", "style.css"] {
            assert!(listing.contains(&format!("<a href=\"{name}\">{name}</a>")), "{name} not listed: {listing}");
        }
        for name in ["logo.svg", "logo-light.png", "favicon.ico", "README.md"] {
            assert_eq!(get(&s, &format!("/static/{name}"), &[]).status, 404, "{name}");
        }
    }

    #[test]
    fn pages_carry_the_logo_and_the_favicon() {
        let (s, p) = new_server();
        let sess = sign_in(&s, &p);
        for page in [body(&get(&s, "/", &[&sess])), body(&get(&s, "/support", &[])), body(&get(&s, "/nope", &[]))] {
            // The tab icon, and the lockup for the scheme the page is shown in.
            assert!(
                page.contains(r#"<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">"#),
                "no favicon: {page}"
            );
            assert!(
                page.contains(concat!(
                    r#"<a class="brand" href="/"><picture>"#,
                    r#"<source media="(prefers-color-scheme: dark)" srcset="/static/logo-dark.svg">"#,
                    r#"<img src="/static/logo-light.svg" alt="MainBus" width="138" height="40"></picture></a>"#
                )),
                "no logo in the brand link: {page}"
            );
            // The images are the page's own (CSP img-src 'self'): no data: URI.
            assert!(!page.contains("data:"), "{page}");
        }
    }

    #[test]
    fn unknown_path_is_404() {
        let (s, _) = new_server();
        assert_eq!(get(&s, "/nope", &[]).status, 404);
        // Go's ServeMux: the route takes its methods only.
        assert_eq!(get(&s, "/logout", &[]).status, 404);
        assert_eq!(s.handle(&req("POST", "/support", &[])).status, 404);
        // An unclean path goes to its clean form.
        let resp = get(&s, "/static/../support?x=1", &[]);
        assert_eq!((resp.status, location(&resp)), (307, "/support?x=1"));
        // Go cleans the path as sent: an escaped slash or backslash is no
        // separator, and the Location never reads as another host.
        for (target, want) in [
            ("/%5Cevil.example/.", "/%5Cevil.example"),
            ("/a/..%2F..%2Fsupport", ""),
            ("/%2F%2Fevil.example/./", "/%2F%2Fevil.example/"),
            ("/x/../\\evil.example", "/%5Cevil.example"),
        ] {
            let resp = get(&s, target, &[]);
            if want.is_empty() {
                assert_eq!(resp.status, 404, "{target}");
            } else {
                assert_eq!((resp.status, location(&resp)), (307, want), "{target}");
            }
        }
    }

    #[test]
    fn ops_endpoints() {
        let (s, p) = new_server();
        sign_in(&s, &p);
        for path in ["/healthz", "/readyz"] {
            let r = s.handle_ops(&req("GET", path, &[]));
            assert_eq!((r.status, body(&r)), (200, "ok\n".to_string()), "{path}");
        }
        let m = body(&s.handle_ops(&req("GET", "/metrics", &[])));
        for want in [
            r#"mainbus_ui_logins_total{result="success"} 1"#,
            r#"mainbus_ui_logins_total{result="failure"} 0"#,
            r#"mainbus_ui_http_requests_total{code="3xx"} 2"#,
            "# TYPE mainbus_ui_http_requests_total counter",
        ] {
            assert!(m.contains(want), "metrics lack {want:?}:\n{m}");
        }
        // The app's port never serves them: only the ops port, which the
        // Ingress does not route to.
        assert_eq!(get(&s, "/metrics", &[]).status, 404);
        assert_eq!(s.handle_ops(&req("GET", "/", &[])).status, 404);
        // Go's ServeMux on the ops port: another method is a 405 naming the
        // allowed ones, an unclean path a 307.
        let r = s.handle_ops(&req("POST", "/healthz", &[]));
        assert_eq!((r.status, r.header("Allow"), body(&r)), (405, Some("GET, HEAD"), "Method Not Allowed\n".into()));
        let r = s.handle_ops(&req("GET", "//metrics", &[]));
        assert_eq!((r.status, location(&r)), (307, "/metrics"));
    }

    #[test]
    fn new_refuses_a_short_session_secret() {
        let cfg = Config {
            external_url: "https://ui.example.test".into(),
            support_url: String::new(),
            support_signin_url: String::new(),
            support_email: String::new(),
            installation: String::new(),
            stage: "prod".into(),
            exposure: BTreeMap::new(),
            session_secret: b"short".to_vec(),
            hosts: BTreeMap::new(),
            version: String::new(),
            log: Logger::discard(),
            customer: None,
            backups: None,
            kubectl: None,
        };
        assert!(Server::new(cfg, bare_oidc("")).is_err(), "a 5-byte session secret was accepted");
    }

    #[test]
    fn short_sha_is_hex_only() {
        assert_eq!(short_sha("0123456789abcdef"), "0123456");
        assert_eq!(short_sha("abc"), "abc");
        assert_eq!(short_sha("01234<x"), "");
        assert_eq!(short_sha("ABCDEF0"), "");
    }
}
