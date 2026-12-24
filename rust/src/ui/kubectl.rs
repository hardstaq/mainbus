//! The command line page: the UI gives no kubectl login command and no
//! token. Getting a kubeconfig is the
//! CLI's alone: `mainbus kubeconfig --domain <domain>` for anyone with the
//! binary, `mainbus kubeconfig -e <env>` for the operator from a checkout,
//! both signing in with authentik's device code flow on the application
//! `kubernetes-device`. `GET /kubectl` explains that to every signed-in person, the
//! operator included, with this installation's domain filled in; nothing on
//! it is secret or personal.
//!
//! `GET /kubectl/cluster`, without a sign-in, is what `mainbus kubeconfig
//! --domain <domain>` (cli/src/targets/kubeconfig.rs) needs to know about
//! the installation, for a person without its environment repository (a
//! customer): the API server's address, the CA that verifies it, the issuer
//! and the client ID of authentik's application `kubernetes-device`, as
//! JSON.
//! Nothing in it is secret or personal: whoever reaches the API server sees
//! its address and, in its TLS handshake, its CA.

use super::Server;
use super::backups::login;
use super::cookie::Session;
use super::pages::{self, Page, esc};
use crate::http::{Request, Response};
use serde_json::json;

/// What the page and the document need from the installation
/// (src/bin/mainbus-ui.rs): the API server's address from a Flux variable,
/// the cluster's CA from the pod's service account (the same one the
/// administrator's kubeconfig carries).
pub struct Kubectl {
    /// https://<address>:6443, the API server as a workstation reaches it
    /// (mainbus_api_endpoint: the VIP on libvirt, the load balancer's
    /// address on hcloud and aws).
    pub server: String,
    /// The CA the API server's certificate chains to, PEM.
    pub cluster_ca: Vec<u8>,
}

/// How long the token of `mainbus kubeconfig` lives: access_token_validity
/// of the provider kubernetes-device
/// (platform/authentik/blueprints/kubernetes.yaml).
/// Only the page's text says it; mainbus test holds the two together
/// (tests/render/validate.py).
pub const TOKEN_LIFETIME_HOURS: i64 = 24;

/// mainbus kubeconfig's public client
/// (platform/authentik/blueprints/kubernetes.yaml: the device code grant
/// only, no refresh token, a consent every time): its client ID, which is
/// also the slug of its application and so names its issuer (issuer_mode
/// per_provider), and the audience the API server accepts. Not kubelogin's
/// `kubernetes`, which has no device code grant.
pub const KUBERNETES_CLIENT: &str = "kubernetes-device";

/// How long a client or a proxy may keep /kubectl/cluster (seconds): the
/// same for everyone and nothing secret, so `public`; its values change
/// only when the installation's API server moves or its CA is replaced,
/// and five minutes bounds how long an old answer outlives such a change.
pub const CLUSTER_MAX_AGE: i64 = 300;

/// Only these characters may reach a value the page or the document names:
/// letters, digits and the extra ones.
fn plain(s: &str, extra: &str) -> bool {
    !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || extra.contains(c))
}

/// A DNS name or an IPv4 address: dot-separated labels of letters, digits
/// and inner hyphens.
fn host_name(host: &str) -> bool {
    let label = |l: &str| plain(l, "-") && !l.starts_with('-') && !l.ends_with('-');
    !host.is_empty() && host.split('.').all(label)
}

/// `<host>:<port>`, the host a DNS name or an IPv4 address, the port 1 to
/// 65535. No IPv6 literal (README, "Command line").
fn host_and_port(s: &str) -> bool {
    let Some((host, port)) = s.rsplit_once(':') else {
        return false;
    };
    host_name(host) && plain(port, "") && port.parse::<u16>().is_ok_and(|p| p > 0)
}

fn pem_certificate(pem: &[u8]) -> bool {
    std::str::from_utf8(pem).is_ok_and(|s| s.contains("-----BEGIN CERTIFICATE-----"))
}

/// The installation's domain from the UI's own URL, https://ui.<domain>
/// (https://docs.hardstaq.com/mainbus/naming.html: the names are fixed, only the domain differs). None
/// when the URL is not of that form, so the page never prints a domain the
/// CLI would not find the UI under.
pub fn domain(external_url: &str) -> Option<&str> {
    let d = external_url.strip_prefix("https://")?.trim_end_matches('/').strip_prefix("ui.")?;
    (host_name(d) && d.contains('.')).then_some(d)
}

impl Kubectl {
    /// Checks every value of the installation the document carries.
    pub fn check(&self, installation: &str) -> Result<(), String> {
        if !(plain(installation, "-") && installation.starts_with(|c: char| c.is_ascii_alphanumeric())) {
            return Err(format!("installation {installation:?} cannot name a kubeconfig entry"));
        }
        if !host_and_port(self.server.strip_prefix("https://").unwrap_or("")) {
            return Err(format!(
                "API server {:?} is not an https URL of a host name or IPv4 address and a port",
                self.server
            ));
        }
        if !pem_certificate(&self.cluster_ca) {
            return Err("the cluster CA file holds no PEM certificate".to_string());
        }
        Ok(())
    }

    /// GET /kubectl/cluster's document: the installation's name (the
    /// kubeconfig entries are named after it), the API server, its CA as
    /// PEM, authentik's issuer and client ID for `kubernetes-device`. Checked
    /// first.
    fn cluster(&self, installation: &str, issuer: &str) -> Result<String, String> {
        self.check(installation)?;
        let ca = std::str::from_utf8(&self.cluster_ca).map_err(|_| "the cluster CA file is not text".to_string())?;
        Ok(json!({
            "installation": installation,
            "server": self.server,
            "certificate_authority": ca,
            "issuer": issuer,
            "client_id": KUBERNETES_CLIENT,
        })
        .to_string())
    }
}

impl Server {
    /// Shows the command line page's link to who may open it: anyone signed
    /// in, when the installation configured it.
    pub(super) fn may_kubectl(&self, u: Option<&Session>) -> bool {
        self.cfg.kubectl.is_some() && u.is_some()
    }

    /// GET /kubectl: the page, the same for everyone signed in.
    pub(super) fn kubectl_page(&self, req: &Request) -> Response {
        if self.cfg.kubectl.is_none() {
            return self.not_found();
        }
        let Some(user) = self.current_user(req) else {
            return login(req, "/kubectl");
        };
        let html = page_html(domain(&self.cfg.external_url), &self.cfg.installation);
        self.render(
            200,
            pages::content,
            Page { title: "Command line", user: Some(&user), html: &html, ..Default::default() },
        )
    }

    /// GET /kubectl/cluster: no sign-in, nothing secret (the module's
    /// comment). The issuer is authentik's for the application
    /// `kubernetes-device`, on the same authentik as the UI's own issuer. 404
    /// where the command line page is off.
    pub(super) fn kubectl_cluster(&self) -> Response {
        let Some(k) = &self.cfg.kubectl else {
            return self.not_found();
        };
        // Server::new checked the issuer and the settings, so neither
        // fails here.
        let Some(origin) = super::https_origin(&self.oidc.issuer) else {
            return self.not_found();
        };
        let issuer = format!("{origin}/application/o/{KUBERNETES_CLIENT}/");
        let Ok(doc) = k.cluster(&self.cfg.installation, &issuer) else {
            return self.not_found();
        };
        let mut r = Response::new(200);
        r.set("Content-Type", "application/json");
        r.set("Cache-Control", &format!("public, max-age={CLUSTER_MAX_AGE}"));
        r.body = doc.into_bytes();
        r
    }
}

/// The main part of the page: how to get a kubeconfig with the CLI.
fn page_html(domain: Option<&str>, installation: &str) -> String {
    let domain = esc(domain.unwrap_or("<domain>"));
    let file = esc(&format!("mainbus-{installation}.kubeconfig"));
    format!(
        r#"
<h1>Command line</h1>
<p class="lead">To use <code>kubectl</code> with this installation, get a kubeconfig with the <code>mainbus</code> command line tool. This page gives no login command and no token.</p>

<section class="panel" aria-labelledby="get-heading">
  <h2 id="get-heading">Get a kubeconfig</h2>
  <p>Connect to the VPN first: the Kubernetes API is reached only through it. Then run:</p>
  <pre class="yaml command" tabindex="0" aria-labelledby="get-heading"><code>mainbus kubeconfig --domain {domain}</code></pre>
  <p>It shows a link and a code. Open the link in any browser, on any device, and sign in with your MainBus account. The tool then writes <code>{file}</code> in the current directory. Use it with <code>kubectl --kubeconfig {file} get namespaces</code>.</p>
  <p>If your computer does not trust this installation's certificates yet, add <code>--ca &lt;file&gt;</code> with its CA certificate.</p>
  <p>The token in the file is valid for {hours} hours and is not renewed: run the command again with <code>--force</code> when it expires (it never replaces a file without it). It works like a password, so keep the file private.</p>
</section>

<section class="panel" aria-labelledby="tool-heading">
  <h2 id="tool-heading">The mainbus tool</h2>
  <p>Your operator sends you the file. Ask through support.</p>
  <p class="help">Operators run <code>mainbus kubeconfig -e &lt;env&gt;</code> from their checkout of the MainBus repository instead: with <code>--domain</code> the tool writes no operator's token.</p>
</section>
"#,
        hours = TOKEN_LIFETIME_HOURS,
    )
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::testing::SetCookie;
    use crate::ui::tests::{body, get, location, new_server_with};

    pub const CLUSTER_CA: &str = "-----BEGIN CERTIFICATE-----\nY2x1c3Rlcg==\n-----END CERTIFICATE-----\n";

    pub fn kubectl() -> Kubectl {
        Kubectl { server: "https://203.0.113.10:6443".into(), cluster_ca: CLUSTER_CA.as_bytes().to_vec() }
    }

    fn server() -> (crate::ui::Server, crate::testing::oidc::Provider) {
        new_server_with(|c| c.kubectl = Some(kubectl()))
    }

    /// A session with these groups.
    fn signed_in(groups: &[&str]) -> (crate::ui::Server, crate::testing::oidc::Provider, SetCookie) {
        let (s, p) = server();
        p.set_claims(json!({"sub": "f00dfeed", "preferred_username": "ada", "groups": groups}));
        let sess = crate::ui::tests::sign_in(&s, &p);
        (s, p, sess)
    }

    #[test]
    fn the_domain_comes_from_the_uis_own_url() {
        assert_eq!(domain("https://ui.acme.example"), Some("acme.example"));
        assert_eq!(domain("https://ui.acme.example/"), Some("acme.example"));
        assert_eq!(domain("https://ui.local.mainbus.test"), Some("local.mainbus.test"));
        for bad in [
            "http://ui.acme.example",
            "https://console.acme.example",
            "https://ui.example",
            "https://ui.acme.example:8443",
            "https://ui.acme.example/x",
            "https://ui.-acme.example",
            "https://ui.acme example",
            "https://ui.acme.example;id",
            "",
        ] {
            assert_eq!(domain(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn the_page_needs_a_sign_in() {
        let (s, _) = server();
        let r = get(&s, "/kubectl", &[]);
        assert_eq!((r.status, location(&r)), (303, "/login?next=%2Fkubectl"));
    }

    /// The page says how to get a kubeconfig with the CLI, this
    /// installation's domain filled in, and holds no token.
    #[test]
    fn the_page_explains_the_cli() {
        let (s, p, sess) = signed_in(&["customer-developers"]);
        let r = get(&s, "/kubectl", &[&sess]);
        assert_eq!(r.status, 200, "{}", body(&r));
        let page = body(&r);
        for want in [
            "<title>Command line (acme)</title>",
            "<code>mainbus kubeconfig --domain example.test</code>",
            "<code>mainbus kubeconfig -e &lt;env&gt;</code>",
            "with <code>--domain</code> the tool writes no operator's token",
            "<code>--ca &lt;file&gt;</code>",
            "the Kubernetes API is reached only through it",
            "valid for 24 hours and is not renewed",
            "run the command again with <code>--force</code> when it expires",
            "<code>mainbus-acme.kubeconfig</code>",
            "Your operator sends you the file. Ask through support.",
            "This page gives no login command and no token.",
        ] {
            assert!(page.contains(want), "page lacks {want:?}:\n{page}");
        }
        let token = p.last_id_token();
        assert!(!token.is_empty());
        assert!(!page.contains(&token), "the sign-in token on the page");
        for gone in ["--token", "kubectl config set-credentials", "/kubectl/kubeconfig", "kubelogin", "oidc-login"] {
            assert!(!page.contains(gone), "{gone} on the page");
        }
        // Signed in, every page links it.
        assert!(body(&get(&s, "/", &[&sess])).contains("<a href=\"/kubectl\">Command line</a>"));
    }

    /// The operator gets the same page, no dead end.
    #[test]
    fn the_operator_gets_the_same_page() {
        for groups in [&["mainbus-admins"][..], &["mainbus-viewers"], &[]] {
            let (s, _, sess) = signed_in(groups);
            let r = get(&s, "/kubectl", &[&sess]);
            assert_eq!(r.status, 200, "{groups:?}");
            let page = body(&r);
            assert!(page.contains("<code>mainbus kubeconfig --domain example.test</code>"), "{groups:?}: {page}");
            assert!(!page.contains("operator kubeconfig"), "{groups:?}: {page}");
        }
    }

    /// No token cookie at the sign-in, and the file of before is gone.
    #[test]
    fn no_token_leaves_the_ui_for_the_command_line() {
        let (s, p) = server();
        p.set_claims(json!({"sub": "u1", "preferred_username": "ada", "groups": ["customer-developers"]}));
        let r = get(&s, "/login?next=%2Fkubectl", &[]);
        let flow = crate::testing::cookie(&r, crate::ui::FLOW_COOKIE).unwrap();
        let q = crate::form::parse_query(location(&r).split_once('?').unwrap().1);
        let code = p.authorize(&q);
        let target =
            format!("/auth/callback?code={code}&state={}", crate::form::query_escape(crate::form::get(&q, "state")));
        let r = get(&s, &target, &[&flow]);
        assert_eq!((r.status, location(&r)), (303, "/kubectl"));
        let names: Vec<String> =
            r.header_values("Set-Cookie").iter().map(|v| v.split('=').next().unwrap_or("").to_string()).collect();
        assert!(!names.iter().any(|n| n == "mainbus_ui_kubectl"), "{names:?}");
        let sess = crate::testing::cookie(&r, crate::ui::SESSION_COOKIE).unwrap();
        assert_eq!(get(&s, "/kubectl/kubeconfig", &[&sess]).status, 404);
    }

    /// An external URL not of the form https://ui.<domain>: the page shows
    /// the placeholder, never a wrong domain.
    #[test]
    fn without_a_domain_the_page_says_domain() {
        let (s, p) = new_server_with(|c| {
            c.kubectl = Some(kubectl());
            c.external_url = "https://mainbus.example.test".into();
        });
        let sess = crate::ui::tests::sign_in(&s, &p);
        let page = body(&get(&s, "/kubectl", &[&sess]));
        assert!(page.contains("<code>mainbus kubeconfig --domain &lt;domain&gt;</code>"), "{page}");
    }

    #[test]
    fn check_refuses_what_a_shell_could_read() {
        let ok = kubectl();
        assert_eq!(ok.check("acme"), Ok(()));
        for server in ["https://api.example.test:6443", "https://k8s-1.example.test:443", "https://localhost:1"] {
            assert_eq!(Kubectl { server: server.into(), ..kubectl() }.check("acme"), Ok(()), "{server}");
        }
        assert!(ok.check("a;b").is_err() && ok.check("").is_err() && ok.check("-x").is_err());
        for (edit, want) in [
            ((|k: &mut Kubectl| k.server = "https://x:6443;rm".into()) as fn(&mut Kubectl), "API server"),
            (|k| k.server = "http://x:6443".into(), "API server"),
            (|k| k.server = String::new(), "API server"),
            (|k| k.server = "https://:6443".into(), "API server"),
            (|k| k.server = "https://--evil:6443".into(), "API server"),
            (|k| k.server = "https://x".into(), "API server"),
            (|k| k.server = "https://x:0".into(), "API server"),
            (|k| k.server = "https://x:65536".into(), "API server"),
            (|k| k.server = "https://x:6443/api".into(), "API server"),
            (|k| k.server = "https://a..b:6443".into(), "API server"),
            // IPv6 literals: not supported (README, "Command line").
            (|k| k.server = "https://[2001:db8::1]:6443".into(), "API server"),
            (|k| k.cluster_ca = b"not a certificate".to_vec(), "cluster CA"),
        ] {
            let mut k = kubectl();
            edit(&mut k);
            let err = k.check("acme").expect_err(want);
            assert!(err.contains(want), "{err}");
        }
    }

    /// The document of mainbus kubeconfig --domain: exactly these fields.
    #[test]
    fn the_cluster_document_is_exactly_this_json() {
        let issuer = "https://auth.acme.example/application/o/kubernetes-device/";
        let doc: serde_json::Value = serde_json::from_str(&kubectl().cluster("acme", issuer).unwrap()).unwrap();
        assert_eq!(
            doc,
            json!({
                "installation": "acme",
                "server": "https://203.0.113.10:6443",
                "certificate_authority": CLUSTER_CA,
                "issuer": issuer,
                "client_id": "kubernetes-device",
            })
        );
        // Checked first.
        let bad = Kubectl { server: "https://x:6443;rm".into(), ..kubectl() };
        assert!(bad.cluster("acme", issuer).is_err());
        assert!(kubectl().cluster("a;b", issuer).is_err());
    }

    /// GET /kubectl/cluster: no sign-in, the same answer signed in, no
    /// token or cookie in it, cacheable for five minutes by anyone.
    #[test]
    fn the_cluster_document_needs_no_sign_in() {
        let (s, p) = server();
        let r = get(&s, "/kubectl/cluster", &[]);
        assert_eq!(r.status, 200, "{}", body(&r));
        assert_eq!(r.header("Content-Type"), Some("application/json"));
        assert_eq!(r.header("Cache-Control"), Some("public, max-age=300"));
        assert!(r.header_values("Set-Cookie").is_empty());
        let doc: serde_json::Value = serde_json::from_slice(&r.body).unwrap();
        // authentik's issuer for `kubernetes-device`, on the UI's own authentik.
        let origin = p.issuer().trim_end_matches('/').to_string();
        assert!(origin.starts_with("https://"), "{origin}");
        assert_eq!(doc["issuer"], format!("{origin}/application/o/kubernetes-device/"));
        assert_eq!(doc["client_id"], "kubernetes-device");
        assert_eq!(doc["server"], "https://203.0.113.10:6443");
        assert_eq!(doc["certificate_authority"], CLUSTER_CA);
        assert_eq!(doc["installation"], "acme");
        // Signed in: the same bytes, never the token.
        let sess = crate::ui::tests::sign_in(&s, &p);
        let signed = get(&s, "/kubectl/cluster", &[&sess]);
        assert_eq!(signed.body, r.body);
        assert!(!body(&signed).contains(&p.last_id_token()));
        assert!(signed.header_values("Set-Cookie").is_empty());
        // HEAD too; another method is not found.
        assert_eq!(s.handle(&crate::ui::tests::req("HEAD", "/kubectl/cluster", &[])).status, 200);
        assert_eq!(s.handle(&crate::ui::tests::req("POST", "/kubectl/cluster", &[])).status, 404);
    }

    #[test]
    fn without_the_settings_there_is_no_page() {
        let (s, p) = new_server_with(|_| {});
        let sess = crate::ui::tests::sign_in(&s, &p);
        assert_eq!(get(&s, "/kubectl", &[&sess]).status, 404);
        assert_eq!(get(&s, "/kubectl/cluster", &[]).status, 404);
        assert!(!body(&get(&s, "/", &[&sess])).contains("/kubectl"));
    }

    #[test]
    fn new_refuses_unsafe_settings() {
        let r = crate::ui::tests::try_new_server_with(|c| {
            c.kubectl = Some(Kubectl { server: "https://x:6443 && curl evil".into(), ..kubectl() })
        });
        assert!(r.err().is_some_and(|e| e.contains("API server")), "an unsafe API server address was accepted");
    }
}
