//! vpn-leavers runs once (a CronJob, platform/vpn-leavers): it disables the
//! wg-portal peers of people who are no longer active members of authentik's
//! VPN groups, and can give peers without an expiry one (src/leavers.rs).
//! Exit status 1 if anything failed, so the Job shows it; 2 for a bad flag;
//! 0 for -h.
//!
//! Secrets are read from files, never from flags or the environment, so
//! they appear in no process listing and no log.
#![forbid(unsafe_code)]

use mainbus::client::{Client, Roots};
use mainbus::flags::{FlagSet, Stop, Value};
use mainbus::leavers::{self, Authentik, Options, WgPortal};
use mainbus::log::{Logger, os_error};
use serde_json::json;
use std::time::{Duration, Instant};

/// Set at build time (Dockerfile, MAINBUS_VERSION).
const VERSION: &str = match option_env!("MAINBUS_VERSION") {
    Some(v) => v,
    None => "dev",
};

fn main() {
    let mut args = std::env::args();
    let program = args.next().unwrap_or_else(|| "vpn-leavers".to_string());
    let mut f = FlagSet::new(&program);
    f.string("authentik-url", "", "authentik's address, https://auth.<domain>");
    f.string("authentik-token-file", "/run/secrets/authentik/token", "file with authentik's API token");
    f.string("wg-portal-url", "", "wg-portal's address, https://vpn.<domain>");
    f.string("wg-portal-user-file", "/run/secrets/wg-portal/username", "file with wg-portal's admin name");
    f.string("wg-portal-token-file", "/run/secrets/wg-portal/api-token", "file with the admin's API token");
    f.string(
        "groups",
        "mainbus-vpn-users,mainbus-admins,customer-admins",
        "authentik groups whose active members keep their peers, comma separated",
    );
    f.int("expiry-days", 0, "give peers without an expiry one this many days ahead (0: never)");
    f.bool("dry-run", false, "log what would change, write nothing");
    let values = match f.parse(&args.collect::<Vec<_>>()) {
        Ok(v) => v,
        Err(Stop::Help(usage)) => {
            eprint!("{usage}");
            std::process::exit(0);
        }
        Err(Stop::Error(msg)) => {
            eprint!("{msg}");
            std::process::exit(2);
        }
    };
    let s = |k: &str| match &values[k] {
        Value::Str(s) => s.clone(),
        _ => String::new(),
    };
    let expiry_days = match values["expiry-days"] {
        Value::Int(n) => n,
        _ => 0,
    };
    let dry_run = matches!(values["dry-run"], Value::Bool(true));

    let log = Logger::stderr();
    let r = run(
        &log,
        &s("authentik-url"),
        &s("authentik-token-file"),
        &s("wg-portal-url"),
        &s("wg-portal-user-file"),
        &s("wg-portal-token-file"),
        &s("groups"),
        expiry_days,
        dry_run,
    );
    if let Err(e) = r {
        log.error("vpn-leavers failed", &[("err", json!(e))]);
        std::process::exit(1);
    }
}

fn read(path: &str) -> Result<String, String> {
    std::fs::read_to_string(path).map(|s| s.trim().to_string()).map_err(|e| format!("open {path}: {}", os_error(&e)))
}

fn parse_groups(raw: &str) -> Result<Vec<String>, String> {
    let groups: Vec<String> = raw.split(',').map(str::trim).filter(|g| !g.is_empty()).map(str::to_string).collect();
    if groups.is_empty() {
        return Err("-groups must name at least one group".to_string());
    }
    Ok(groups)
}

#[allow(clippy::too_many_arguments)]
fn run(
    log: &Logger,
    authentik_url: &str,
    authentik_token_file: &str,
    wg_url: &str,
    wg_user_file: &str,
    wg_token_file: &str,
    groups: &str,
    expiry_days: i64,
    dry_run: bool,
) -> Result<(), String> {
    if authentik_url.is_empty() || wg_url.is_empty() {
        return Err("-authentik-url and -wg-portal-url are required".to_string());
    }
    let groups = parse_groups(groups)?;
    let authentik_token = read(authentik_token_file)?;
    let wg_user = read(wg_user_file)?;
    let wg_token = read(wg_token_file)?;

    // Both are reached through traefik-vpn with TLS; SSL_CERT_DIR adds
    // mainbus-ca to the system roots (the CronJob's environment).
    let http = || Client::new(Roots::System, Duration::from_secs(30), true);
    let deadline = Instant::now() + Duration::from_secs(5 * 60);

    log.info(
        "vpn-leavers started",
        &[("version", json!(VERSION)), ("dry_run", json!(dry_run)), ("expiry_days", json!(expiry_days))],
    );
    let authentik = Authentik { url: authentik_url.to_string(), token: authentik_token, http: http()? };
    let wg = WgPortal { url: wg_url.to_string(), user: wg_user.clone(), token: wg_token, http: http()? };
    let o = Options { groups, admin_user: wg_user, expiry_days, dry_run, now: mainbus::clock::now_unix() };
    let (rep, res) = leavers::run(&authentik, &wg, &o, log, deadline);
    log.info(
        "vpn-leavers done",
        &[
            ("disabled", json!(rep.disabled.len())),
            ("expiry_set", json!(rep.expiry_set.len())),
            ("failed", json!(rep.failed.len())),
            ("dry_run", json!(dry_run)),
        ],
    );
    res
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_groups_trims_and_rejects_empty() {
        assert_eq!(parse_groups("a, b , , c").unwrap(), vec!["a", "b", "c"]);
        assert!(parse_groups("").is_err());
        assert!(parse_groups(" , ").is_err());
    }
}
