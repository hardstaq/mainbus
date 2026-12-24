//! mainbus-ui serves the MainBus UI (src/ui): the app on one port for the
//! Ingress, health and metrics on another for the kubelet and monitoring.
//! Everything comes from environment variables, set by
//! platform/mainbus-ui/deployment.yaml:
//!
//! - MAINBUS_UI_ISSUER: authentik's issuer for the client, with its trailing slash
//! - MAINBUS_UI_CLIENT_ID: the OIDC client ID (default mainbus-ui)
//! - MAINBUS_UI_CLIENT_SECRET: the OIDC client secret (from a Secret, never logged)
//! - MAINBUS_UI_SESSION_SECRET: signs the cookies, at least 32 bytes (from a Secret)
//! - MAINBUS_UI_EXTERNAL_URL: https://ui.<domain>
//! - MAINBUS_UI_SUPPORT_URL: the support repository (ADR-0025), as the support page prints it
//! - MAINBUS_UI_SUPPORT_SIGNIN_URL: where the links to it go, Forgejo's single
//!   sign-on start with the repository as redirect_to (Forgejo answers 404 to
//!   a person who is not signed in)
//! - MAINBUS_UI_SUPPORT_EMAIL: the fallback mail (ADR-0025)
//! - MAINBUS_UI_INSTALLATION: the installation's name, the environment's
//! - MAINBUS_UI_STAGE: its stage, lab, pre or prod (ADR-0027; default prod)
//! - MAINBUS_UI_LISTEN: the app's address (default :8080)
//! - MAINBUS_UI_OPS_LISTEN: health and metrics (default :9090)
//! - MAINBUS_HOST_<KEY>: a tool's host, KEY its mainbus_hostnames key in capitals
//! - MAINBUS_EXPOSURE_<KEY>: a tool's exposure, vpn or public (ADR-0026);
//!   a tool without one is shown as reachable through the VPN only
//!
//! The namespaces page (src/ui/namespaces.rs) is on when
//! MAINBUS_UI_FORGEJO_URL is set; then all of these are needed:
//!
//! - MAINBUS_UI_FORGEJO_URL: Forgejo's in-cluster Service, http://forgejo-http.mainbus-forgejo.svc:3000
//! - MAINBUS_UI_FORGEJO_USERNAME: the UI's machine account (from a Secret)
//! - MAINBUS_UI_FORGEJO_PASSWORD: its password (from a Secret, never logged)
//! - MAINBUS_UI_CUSTOMER_REPO: <owner>/<name>, mainbus-operator/customer-objects
//! - MAINBUS_UI_QUOTA: a new namespace's quota and container defaults, "cpu=2
//!   memory=8Gi storage=50Gi container-cpu=500m container-memory=512Mi"
//!   (customer::parse_quota)
//! - KUBERNETES_SERVICE_HOST, KUBERNETES_SERVICE_PORT: the API server (set
//!   by the kubelet), read with the pod's service account token
//!
//! The backups pages (src/ui/backups.rs) are on
//! whenever the namespaces page is, and need no variable of their own: they
//! call the same API server, trusting the same service account's ca.crt,
//! with the signed-in person's own token for everything in a customer
//! namespace and at the cluster scope, and with the service account's token
//! file only to read Longhorn's objects in longhorn-system. Their link to
//! the Customer backups dashboard takes Grafana's host from
//! MAINBUS_HOST_MONITORING_METRICS (none: no link).
//!
//! The command line page (src/ui/kubectl.rs), and
//! /kubectl/cluster for mainbus kubeconfig --domain (its issuer the
//! application `kubernetes-device` on MAINBUS_UI_ISSUER's authentik), are on when
//! MAINBUS_UI_KUBECTL_SERVER is set; then:
//!
//! - MAINBUS_UI_KUBECTL_SERVER: the API server as a workstation reaches it,
//!   https://<address>:6443 (the Flux variable api_server_url)
//!
//! and one file: the service account's ca.crt (the cluster's CA, which the
//! API server's certificate chains to).
//!
//! It takes no arguments. Exit status 1 if it cannot start or a server
//! fails, or if requests are still in flight 10 seconds after SIGTERM or
//! SIGINT; 0 once they are answered.
#![forbid(unsafe_code)]

use mainbus::backups::Api;
use mainbus::client::{Client, Roots};
use mainbus::customer::{BRANCH, Kube, Repo, parse_quota};
use mainbus::http::{self, Limits, Stopper};
use mainbus::log::{Logger, os_error};
use mainbus::oidc;
use mainbus::ui::{App, Backups, Config, Customer, Kubectl, Ops, Server};
use serde_json::json;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, mpsc};
use std::time::Duration;

/// Set at build time (Dockerfile, MAINBUS_VERSION).
const VERSION: &str = match option_env!("MAINBUS_VERSION") {
    Some(v) => v,
    None => "dev",
};

/// The pod's service account, as the kubelet projects it.
const SERVICE_ACCOUNT_DIR: &str = "/var/run/secrets/kubernetes.io/serviceaccount";

fn main() {
    let log = Logger::stderr();
    if let Err(e) = run(&log) {
        log.error("mainbus-ui stopped", &[("err", json!(e))]);
        std::process::exit(1);
    }
}

fn env(k: &str) -> String {
    std::env::var(k).unwrap_or_default()
}

fn run(log: &Logger) -> Result<(), String> {
    let or = |k: &str, def: &str| {
        let v = env(k);
        if v.is_empty() { def.to_string() } else { v }
    };
    let mut missing: Vec<&str> = Vec::new();
    let mut need = |k: &'static str| {
        let v = env(k);
        if v.is_empty() {
            missing.push(k);
        }
        v
    };
    let issuer = need("MAINBUS_UI_ISSUER");
    let secret = need("MAINBUS_UI_CLIENT_SECRET");
    let session_secret = need("MAINBUS_UI_SESSION_SECRET");
    let external = need("MAINBUS_UI_EXTERNAL_URL").trim_end_matches('/').to_string();
    let support = need("MAINBUS_UI_SUPPORT_URL");
    let support_signin = need("MAINBUS_UI_SUPPORT_SIGNIN_URL");
    let support_email = need("MAINBUS_UI_SUPPORT_EMAIL");
    let installation = need("MAINBUS_UI_INSTALLATION");
    // A missing stage is prod (ADR-0027), so a forgotten one fails safe.
    let stage = or("MAINBUS_UI_STAGE", "prod");
    let mut customer = None;
    let mut backups = None;
    let forgejo = env("MAINBUS_UI_FORGEJO_URL");
    if !forgejo.is_empty() {
        let repo = need("MAINBUS_UI_CUSTOMER_REPO");
        let (repo_owner, name) = repo.split_once('/').unwrap_or((&repo, ""));
        let user = need("MAINBUS_UI_FORGEJO_USERNAME");
        let password = need("MAINBUS_UI_FORGEJO_PASSWORD");
        let quota = need("MAINBUS_UI_QUOTA");
        let quota = if quota.is_empty() { Default::default() } else { parse_quota(&quota)? };
        let (host, port) = (need("KUBERNETES_SERVICE_HOST"), need("KUBERNETES_SERVICE_PORT"));
        let ok = missing.is_empty();
        if ok {
            let (url, ca) = api_server(&host, &port)?;
            backups = Some(Backups {
                api: Api { url: url.clone(), http: cluster_client(ca.clone())? },
                sa_token_file: format!("{SERVICE_ACCOUNT_DIR}/token"),
                grafana_host: env("MAINBUS_HOST_MONITORING_METRICS"),
            });
            customer = Some(Customer {
                repo: Repo {
                    url: forgejo,
                    owner: repo_owner.to_string(),
                    name: name.to_string(),
                    branch: BRANCH.to_string(),
                    user,
                    password,
                    http: Client::new(Roots::System, Duration::from_secs(15), true)?,
                },
                kube: Kube::new(&url, &format!("{SERVICE_ACCOUNT_DIR}/token"), cluster_client(ca)?),
                quota,
            });
        }
    }
    if !missing.is_empty() {
        return Err(format!("missing environment variables [{}]", missing.join(" ")));
    }

    let mut hosts = BTreeMap::new();
    let mut exposure = BTreeMap::new();
    for (k, v) in std::env::vars() {
        if v.is_empty() {
            continue;
        }
        if let Some(key) = k.strip_prefix("MAINBUS_HOST_") {
            hosts.insert(key.to_lowercase(), v);
        } else if let Some(key) = k.strip_prefix("MAINBUS_EXPOSURE_") {
            exposure.insert(key.to_lowercase(), v);
        }
    }
    let kubectl = kubectl_settings()?;
    let tools = hosts.len();
    let namespaces = customer.is_some();
    let backups_on = backups.is_some();
    let kubectl_on = kubectl.is_some();

    let oc = oidc::Client::new(
        &issuer,
        &or("MAINBUS_UI_CLIENT_ID", "mainbus-ui"),
        &secret,
        &format!("{external}/auth/callback"),
        // profile carries the groups claim, which the namespaces page
        // authorizes with.
        &["openid", "email", "profile"],
        // authentik is reached through traefik-vpn; SSL_CERT_DIR adds mainbus-ca
        // to the system roots (deployment.yaml).
        Client::new(Roots::System, Duration::from_secs(15), true)?,
    );
    let srv = Arc::new(Server::new(
        Config {
            external_url: external,
            support_url: support,
            support_signin_url: support_signin,
            support_email,
            installation,
            stage,
            exposure,
            session_secret: session_secret.into_bytes(),
            hosts,
            version: VERSION.to_string(),
            log: log.clone(),
            customer,
            backups,
            kubectl,
        },
        oc,
    )?);

    let app_addr = or("MAINBUS_UI_LISTEN", ":8080");
    let ops_addr = or("MAINBUS_UI_OPS_LISTEN", ":9090");
    // Listen first, so a port in use fails the start instead of logging
    // "started".
    let app = http::listen(&app_addr).map_err(|e| format!("listen tcp {app_addr}: bind: {}", os_error(&e)))?;
    let ops = http::listen(&ops_addr).map_err(|e| format!("listen tcp {ops_addr}: bind: {}", os_error(&e)))?;
    let addrs = [app.local_addr().map_err(|e| e.to_string())?, ops.local_addr().map_err(|e| e.to_string())?];

    let term = Arc::new(AtomicBool::new(false));
    for sig in [signal_hook::consts::SIGTERM, signal_hook::consts::SIGINT] {
        signal_hook::flag::register(sig, term.clone()).map_err(|e| e.to_string())?;
    }
    let stop = Arc::new(Stopper::new());
    let (done_tx, done_rx) = mpsc::channel::<&'static str>();
    let limits = Limits::default();
    for (name, listener, handler) in [
        ("app", app, Arc::new(App(srv.clone())) as Arc<dyn http::Handler>),
        ("ops", ops, Arc::new(Ops(srv.clone())) as Arc<dyn http::Handler>),
    ] {
        let (stop, done) = (stop.clone(), done_tx.clone());
        std::thread::spawn(move || {
            http::serve(listener, handler, limits, stop);
            let _ = done.send(name);
        });
    }
    log.info(
        "mainbus-ui started",
        &[
            ("version", json!(VERSION)),
            ("app", json!(app_addr)),
            ("ops", json!(ops_addr)),
            ("tools", json!(tools)),
            ("namespaces", json!(namespaces)),
            ("backups", json!(backups_on)),
            ("kubectl", json!(kubectl_on)),
        ],
    );

    // The kubelet sends SIGTERM when it removes the pod: finish what is in
    // flight, then stop.
    while !term.load(Ordering::SeqCst) {
        if let Ok(name) = done_rx.recv_timeout(Duration::from_millis(200)) {
            return Err(format!("the {name} server stopped"));
        }
    }
    stop.stop(&addrs);
    // As Go's Shutdown: requests still running after 10 seconds fail the
    // stop (exit status 1).
    if !stop.wait_idle(Duration::from_secs(10)) {
        return Err("context deadline exceeded".to_string());
    }
    Ok(())
}

/// The API server's URL and the cluster's CA, from the pod's service
/// account.
fn api_server(host: &str, port: &str) -> Result<(String, Vec<u8>), String> {
    let ca_file = format!("{SERVICE_ACCOUNT_DIR}/ca.crt");
    let ca = std::fs::read(&ca_file).map_err(|e| format!("open {ca_file}: {}", os_error(&e)))?;
    // An IPv6 address goes in brackets (Go's net.JoinHostPort).
    let hostport = if host.contains(':') { format!("[{host}]:{port}") } else { format!("{host}:{port}") };
    Ok((format!("https://{hostport}"), ca))
}

/// The command line page's settings, or None while MAINBUS_UI_KUBECTL_SERVER
/// is empty (an installation whose Flux variables do not carry the API
/// server's address yet). With it set, a file that cannot be read stops the
/// start, as every other missing setting does.
fn kubectl_settings() -> Result<Option<Kubectl>, String> {
    let server = env("MAINBUS_UI_KUBECTL_SERVER");
    if server.is_empty() {
        return Ok(None);
    }
    let file = format!("{SERVICE_ACCOUNT_DIR}/ca.crt");
    let cluster_ca = std::fs::read(&file).map_err(|e| format!("open {file}: {}", os_error(&e)))?;
    Ok(Some(Kubectl { server: server.trim_end_matches('/').to_string(), cluster_ca }))
}

/// A client of the API server, trusting only the cluster's CA.
fn cluster_client(ca: Vec<u8>) -> Result<Client, String> {
    Client::new(Roots::Pem(ca), Duration::from_secs(15), false)
        .map_err(|_| "no certificate in the service account's ca.crt".to_string())
}
