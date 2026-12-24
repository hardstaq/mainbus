//! runner-spawner runs the Forgejo Actions jobs of the label `mainbus`, one
//! pod per job in mainbus-ci (platform/ci-runners, src/ci).
//!
//!   runner-spawner token [flags]   the init container: trades the account
//!                                  mainbus-ci's password for a token with
//!                                  the organization and user scopes, and
//!                                  writes it to a file; exits
//!   runner-spawner [flags]         the spawner: a tick every -interval
//!                                  seconds until SIGTERM; /healthz and
//!                                  /metrics on -ops-addr
//!
//! Secrets are read from files, never from flags or the environment, so
//! they appear in no process listing and no log. Exit status 1 if it cannot
//! start (or token fails), 2 for a bad flag, 0 for -h or after SIGTERM.
#![forbid(unsafe_code)]

use mainbus::ci::forgejo::{Forgejo, make_token};
use mainbus::ci::kube::Kube;
use mainbus::ci::pod::{Settings, Sizes};
use mainbus::ci::{Spawner, Tick};
use mainbus::client::{Client, Roots};
use mainbus::flags::{FlagSet, Stop, Value};
use mainbus::http::{self, Handler, Limits, Request, Response, Stopper};
use mainbus::log::{Logger, os_error};
use serde_json::json;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Set at build time (Dockerfile, MAINBUS_VERSION).
const VERSION: &str = match option_env!("MAINBUS_VERSION") {
    Some(v) => v,
    None => "dev",
};
const SERVICE_ACCOUNT_DIR: &str = "/var/run/secrets/kubernetes.io/serviceaccount";

fn parse(f: &FlagSet, args: &[String]) -> BTreeMap<&'static str, Value> {
    match f.parse(args) {
        Ok(v) => v,
        Err(Stop::Help(usage)) => {
            eprint!("{usage}");
            std::process::exit(0);
        }
        Err(Stop::Error(msg)) => {
            eprint!("{msg}");
            std::process::exit(2);
        }
    }
}

fn s(values: &BTreeMap<&'static str, Value>, k: &str) -> String {
    match &values[k] {
        Value::Str(s) => s.clone(),
        _ => String::new(),
    }
}

fn int(values: &BTreeMap<&'static str, Value>, k: &str) -> i64 {
    match values[k] {
        Value::Int(n) => n,
        _ => 0,
    }
}

fn read(path: &str) -> Result<String, String> {
    std::fs::read_to_string(path).map(|s| s.trim().to_string()).map_err(|e| format!("open {path}: {}", os_error(&e)))
}

fn main() {
    let mut args: Vec<String> = std::env::args().collect();
    let program = if args.is_empty() { "runner-spawner".to_string() } else { args.remove(0) };
    let log = Logger::stderr();
    let r = if args.first().map(String::as_str) == Some("token") {
        token(&log, &program, &args[1..])
    } else {
        serve(&log, &program, &args)
    };
    if let Err(e) = r {
        log.error("runner-spawner failed", &[("err", json!(e))]);
        std::process::exit(1);
    }
}

fn token(log: &Logger, program: &str, args: &[String]) -> Result<(), String> {
    let mut f = FlagSet::new(&format!("{program} token"));
    f.string("forgejo-url", "", "Forgejo's address, https://git.<domain>");
    f.string("user-file", "/run/secrets/forgejo/username", "file with the account's name (mainbus-ci)");
    f.string("password-file", "/run/secrets/forgejo/password", "file with the account's password");
    f.string("name", "runner-spawner", "the token's name in Forgejo; a previous one of that name is deleted");
    f.string("out", "/run/forgejo-token/token", "where the token is written (an emptyDir in memory)");
    let v = parse(&f, args);
    let url = s(&v, "forgejo-url");
    if url.is_empty() {
        return Err("-forgejo-url is required".to_string());
    }
    let user = read(&s(&v, "user-file"))?;
    let password = read(&s(&v, "password-file"))?;
    // git.<domain> through traefik-vpn: SSL_CERT_DIR adds mainbus-ca.
    let http = Client::new(Roots::System, Duration::from_secs(30), false)?;
    let deadline = Instant::now() + Duration::from_secs(120);
    let t = make_token(&url, &user, &password, &s(&v, "name"), &http, deadline)?;
    let out = s(&v, "out");
    std::fs::write(&out, format!("{t}\n")).map_err(|e| format!("write {out}: {}", os_error(&e)))?;
    log.info("token made", &[("user", json!(user)), ("name", json!(s(&v, "name"))), ("version", json!(VERSION))]);
    Ok(())
}

/// The last tick's outcome, for /healthz and /metrics.
#[derive(Default)]
struct Health {
    last_ok: Option<Instant>,
    ticks: u64,
    failed_ticks: u64,
    started: u64,
    reaped: u64,
    errors: u64,
    capped: usize,
    active: usize,
    orgs: usize,
    not_owner: usize,
    shared_cache: bool,
}

struct Ops {
    health: Arc<Mutex<Health>>,
    /// /healthz fails when no tick passed for this long.
    stale: Duration,
}

impl Handler for Ops {
    fn serve(&self, req: &Request) -> Response {
        let h = self.health.lock().unwrap_or_else(|e| e.into_inner());
        match req.path.as_str() {
            "/healthz" => match h.last_ok {
                Some(t) if t.elapsed() < self.stale => Response::text(200, "ok"),
                None if h.ticks == 0 => Response::text(200, "starting"),
                _ => Response::text(503, "no tick passed recently"),
            },
            "/metrics" => {
                let mut r = Response::new(200);
                r.set("Content-Type", "text/plain; version=0.0.4");
                r.body = format!(
                    "# HELP mainbus_ci_ticks_total Spawner passes, and those that could do nothing.\n\
                     # TYPE mainbus_ci_ticks_total counter\n\
                     mainbus_ci_ticks_total {}\n\
                     mainbus_ci_ticks_failed_total {}\n\
                     # HELP mainbus_ci_jobs_started_total Job pods created.\n\
                     # TYPE mainbus_ci_jobs_started_total counter\n\
                     mainbus_ci_jobs_started_total {}\n\
                     # HELP mainbus_ci_jobs_reaped_total Job pods deleted because they never took their job.\n\
                     # TYPE mainbus_ci_jobs_reaped_total counter\n\
                     mainbus_ci_jobs_reaped_total {}\n\
                     # HELP mainbus_ci_errors_total Calls that failed inside a pass.\n\
                     # TYPE mainbus_ci_errors_total counter\n\
                     mainbus_ci_errors_total {}\n\
                     # HELP mainbus_ci_jobs_active Job pods not finished.\n\
                     # TYPE mainbus_ci_jobs_active gauge\n\
                     mainbus_ci_jobs_active {}\n\
                     # HELP mainbus_ci_jobs_capped Waiting jobs left for the cap at the last pass.\n\
                     # TYPE mainbus_ci_jobs_capped gauge\n\
                     mainbus_ci_jobs_capped {}\n\
                     # HELP mainbus_ci_organisations Organisations that opted in.\n\
                     # TYPE mainbus_ci_organisations gauge\n\
                     mainbus_ci_organisations {}\n\
                     # HELP mainbus_ci_organisations_not_owner Organisations with mainbus-ci outside their Owners team (skipped).\n\
                     # TYPE mainbus_ci_organisations_not_owner gauge\n\
                     mainbus_ci_organisations_not_owner {}\n\
                     # HELP mainbus_ci_shared_cache 1 while the jobs get the shared cache server (one organisation served).\n\
                     # TYPE mainbus_ci_shared_cache gauge\n\
                     mainbus_ci_shared_cache {}\n",
                    h.ticks,
                    h.failed_ticks,
                    h.started,
                    h.reaped,
                    h.errors,
                    h.active,
                    h.capped,
                    h.orgs,
                    h.not_owner,
                    u8::from(h.shared_cache)
                )
                .into_bytes();
                r
            }
            _ => Response::text(404, "404 page not found"),
        }
    }
}

fn serve(log: &Logger, program: &str, args: &[String]) -> Result<(), String> {
    let mut f = FlagSet::new(program);
    f.string("forgejo-url", "", "Forgejo's address, https://git.<domain>");
    f.string("token-file", "/run/forgejo-token/token", "file with the token (runner-spawner token)");
    f.string("namespace", "mainbus-ci", "the namespace of the Jobs");
    f.string("label", "mainbus", "the runs-on label served");
    f.int("max-jobs", 2, "job pods at a time (0: none)");
    f.int("interval", 10, "seconds between two passes");
    f.string("job-image", "", "the job image, by digest");
    f.string("buildkit-image", "", "rootless BuildKit's image, by digest");
    f.string("job-cpu", "500m", "the job container's CPU request");
    f.string("job-memory", "1Gi", "the job container's memory request");
    f.string("job-memory-limit", "2Gi", "the job container's memory limit");
    f.string("buildkit-cpu", "500m", "BuildKit's CPU request");
    f.string("buildkit-memory", "1Gi", "BuildKit's memory request");
    f.string("buildkit-memory-limit", "3Gi", "BuildKit's memory limit");
    f.string("ops-addr", ":9090", "where /healthz and /metrics answer");
    let v = parse(&f, args);
    let (url, job_image, buildkit_image) = (s(&v, "forgejo-url"), s(&v, "job-image"), s(&v, "buildkit-image"));
    if url.is_empty() || job_image.is_empty() || buildkit_image.is_empty() {
        return Err("-forgejo-url, -job-image and -buildkit-image are required".to_string());
    }
    let max_jobs = usize::try_from(int(&v, "max-jobs")).map_err(|_| "-max-jobs must be 0 or more".to_string())?;
    let interval = Duration::from_secs(u64::try_from(int(&v, "interval").max(1)).unwrap_or(10));
    let token = read(&s(&v, "token-file"))?;

    let host = std::env::var("KUBERNETES_SERVICE_HOST").unwrap_or_default();
    let port = std::env::var("KUBERNETES_SERVICE_PORT").unwrap_or_default();
    if host.is_empty() || port.is_empty() {
        return Err("KUBERNETES_SERVICE_HOST and KUBERNETES_SERVICE_PORT are not set".to_string());
    }
    let ca_file = format!("{SERVICE_ACCOUNT_DIR}/ca.crt");
    let ca = std::fs::read(&ca_file).map_err(|e| format!("open {ca_file}: {}", os_error(&e)))?;
    let hostport = if host.contains(':') { format!("[{host}]:{port}") } else { format!("{host}:{port}") };
    let kube = Kube {
        url: format!("https://{hostport}"),
        token_file: format!("{SERVICE_ACCOUNT_DIR}/token"),
        namespace: s(&v, "namespace"),
        http: Client::new(Roots::Pem(ca), Duration::from_secs(15), false)?,
    };
    let forgejo =
        Forgejo { url: url.clone(), token, http: Client::new(Roots::System, Duration::from_secs(15), false)? };
    let settings = Settings {
        namespace: s(&v, "namespace"),
        forgejo_url: url,
        job_image,
        buildkit_image,
        job: Sizes { cpu: s(&v, "job-cpu"), memory: s(&v, "job-memory"), memory_limit: s(&v, "job-memory-limit") },
        buildkit: Sizes {
            cpu: s(&v, "buildkit-cpu"),
            memory: s(&v, "buildkit-memory"),
            memory_limit: s(&v, "buildkit-memory-limit"),
        },
        ttl_seconds: 600,
        deadline_seconds: 3 * 3600 + 15 * 60,
    };
    let account = forgejo.check_account(Instant::now() + Duration::from_secs(30))?;
    let mut spawner = Spawner::new(forgejo, kube, settings, &s(&v, "label"), max_jobs);

    let health = Arc::new(Mutex::new(Health::default()));
    let stop = Arc::new(Stopper::new());
    let listener = http::listen(&s(&v, "ops-addr")).map_err(|e| format!("listen {}: {e}", s(&v, "ops-addr")))?;
    {
        let ops = Arc::new(Ops { health: health.clone(), stale: interval * 30 }) as Arc<dyn Handler>;
        let stop = stop.clone();
        std::thread::spawn(move || http::serve(listener, ops, Limits::default(), stop));
    }
    let term = Arc::new(AtomicBool::new(false));
    for sig in [signal_hook::consts::SIGTERM, signal_hook::consts::SIGINT] {
        signal_hook::flag::register(sig, term.clone()).map_err(|e| e.to_string())?;
    }
    log.info(
        "runner-spawner started",
        &[
            ("version", json!(VERSION)),
            ("account", json!(account)),
            ("label", json!(s(&v, "label"))),
            ("max_jobs", json!(max_jobs)),
        ],
    );
    while !term.load(Ordering::Relaxed) {
        let r = spawner.tick(log, Instant::now() + interval.max(Duration::from_secs(30)));
        record(log, &health, r);
        let until = Instant::now() + interval;
        while Instant::now() < until && !term.load(Ordering::Relaxed) {
            std::thread::sleep(Duration::from_millis(200));
        }
    }
    log.info("runner-spawner stopped", &[]);
    Ok(())
}

fn record(log: &Logger, health: &Mutex<Health>, r: Result<Tick, String>) {
    let mut h = health.lock().unwrap_or_else(|e| e.into_inner());
    h.ticks += 1;
    match r {
        Ok(t) => {
            for e in &t.errors {
                log.warn("pass error", &[("err", json!(e))]);
            }
            h.last_ok = Some(Instant::now());
            h.started += t.started.len() as u64;
            h.reaped += t.reaped.len() as u64;
            h.errors += t.errors.len() as u64;
            h.capped = t.capped;
            h.active = t.active;
            h.orgs = t.orgs;
            h.not_owner = t.not_owner;
            h.shared_cache = t.shared_cache;
        }
        Err(e) => {
            h.failed_ticks += 1;
            log.warn("pass failed", &[("err", json!(e))]);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn healthz_follows_the_last_pass() {
        let health = Arc::new(Mutex::new(Health::default()));
        let ops = Ops { health: health.clone(), stale: Duration::from_secs(60) };
        let get = |p: &str| ops.serve(&Request::new("GET", p).unwrap());
        assert_eq!(get("/healthz").status, 200);
        record(&Logger::discard(), &health, Err("down".into()));
        assert_eq!(get("/healthz").status, 503);
        record(
            &Logger::discard(),
            &health,
            Ok(Tick {
                started: vec!["ci-1".into()],
                reaped: vec!["ci-0".into()],
                not_owner: 1,
                shared_cache: true,
                ..Default::default()
            }),
        );
        assert_eq!(get("/healthz").status, 200);
        let m = String::from_utf8(get("/metrics").body).unwrap();
        assert!(
            m.contains("mainbus_ci_jobs_started_total 1\n")
                && m.contains("mainbus_ci_ticks_failed_total 1\n")
                && m.contains("mainbus_ci_jobs_reaped_total 1\n")
                && m.contains("mainbus_ci_organisations_not_owner 1\n")
                && m.contains("mainbus_ci_shared_cache 1\n"),
            "{m}"
        );
        assert_eq!(get("/other").status, 404);
    }
}
