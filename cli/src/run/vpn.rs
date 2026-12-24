//! The operator's VPN on this workstation (ADR-0026; platform/wg-portal/
//! README.md, "Connecting as the operator"): the client file mainbus up
//! writes, .secrets/wg-<env>.conf, imported into NetworkManager as the
//! connection wg-<env>, with the environment's domain as routing domain
//! (split DNS) and no autoconnect. One MainBus tunnel at a time: vpn-up first brings down every other environment's
//! connection here, naming each, and vpn-import leaves its connection
//! down. Nothing of the environment changes, so these verbs take no lock
//! and run no playbook; nmcli asks for authorisation itself (polkit).

use std::path::Path;
use std::process::Stdio;

use super::{Run, Step, fail};

impl Run {
    fn nmcli(&self, args: &[&str]) -> Step {
        let mut c = self.command("nmcli");
        c.args(args);
        self.status(c)
    }

    /// The names NetworkManager has (active: only those up).
    fn connections(&self, active: bool) -> Vec<String> {
        let mut c = self.command("nmcli");
        c.args(["-g", "NAME", "connection", "show"]);
        if active {
            c.arg("--active");
        }
        c.stderr(Stdio::inherit())
            .output()
            .map(|o| String::from_utf8_lossy(&o.stdout).lines().map(str::to_string).collect())
            .unwrap_or_default()
    }

    fn vpn_known(&self, name: &str) -> bool {
        self.connections(false).iter().any(|n| n == name)
    }

    fn vpn_active(&self, name: &str) -> bool {
        self.connections(true).iter().any(|n| n == name)
    }

    fn vpn_ready(&self) -> Step {
        let conn = self.loc.get("wg_iface");
        if conn.chars().count() > 15 {
            return fail(format!(
                "mainbus {}: the interface {conn} is longer than Linux's 15 characters: name the environment with at most 12.",
                self.cmd
            ));
        }
        if super::which("nmcli").is_none() {
            return fail(format!(
                "mainbus {}: no nmcli (NetworkManager) here. Without it, wg-quick: platform/wg-portal/README.md, \"Connecting as the operator\".",
                self.cmd
            ));
        }
        Ok(())
    }

    /// The environment's domain, the VPN's routing domain.
    fn environment_domain(&self) -> Step<String> {
        let d = self.loc.get("domain");
        let label = |l: &str| {
            !l.is_empty()
                && l.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
                && !l.starts_with('-')
                && !l.ends_with('-')
        };
        let parts: Vec<&str> = d.split('.').collect();
        if parts.len() < 2 || !parts.iter().all(|l| label(l)) {
            return fail(format!(
                "{}/environment.yml has no domain (mainbus_env.domain): '{d}'",
                self.loc.get("inventory")
            ));
        }
        Ok(d.to_string())
    }
}

/// Once per fresh install: a new wg-portal makes a new operator peer, and
/// mainbus up rewrites the file. An earlier import of the same name is replaced.
pub fn import(run: &mut Run) -> Step {
    run.vpn_ready()?;
    let conn = run.loc.get("wg_iface").to_string();
    let conf = run.loc.get("wg_conf").to_string();
    if !Path::new(&conf).is_file() {
        return fail(format!(
            "No VPN client file for {0}: {conf} (mainbus up -e {0} writes it once wg-portal is Ready).",
            run.env
        ));
    }
    let domain = run.environment_domain()?;
    if run.vpn_known(&conn) {
        run.nmcli(&["connection", "delete", "id", &conn])?;
    }
    run.nmcli(&["connection", "import", "type", "wireguard", "file", &conf])?;
    let search = format!("~{domain}");
    run.nmcli(&["connection", "modify", "id", &conn, "ipv4.dns-search", &search, "connection.autoconnect", "no"])?;
    // NetworkManager may activate an imported connection at once, next to
    // another environment's tunnel: only vpn-up brings one up.
    if run.vpn_active(&conn) {
        eprintln!("NetworkManager brought {conn} up on import; bringing it down: only vpn-up brings a tunnel up.");
        run.nmcli(&["connection", "down", "id", &conn])?;
    }
    println!(
        "NetworkManager connection {conn}: split DNS for {domain}, no autoconnect. Bring it up: mainbus vpn-up -e {}.",
        run.env
    );
    Ok(())
}

pub fn up(run: &mut Run) -> Step {
    run.vpn_ready()?;
    let conn = run.loc.get("wg_iface").to_string();
    if !run.vpn_known(&conn) {
        return fail(format!("No NetworkManager connection {conn}: mainbus vpn-import -e {} first.", run.env));
    }
    // Every environment of every registered repository.
    let out = super::locate_py(&run.root)
        .args(["envs", "--names"])
        .stderr(Stdio::inherit())
        .output()
        .or_else(|e| fail(format!("mainbus {}: cannot run uv: {e}", run.cmd)))?;
    // A list that does not come is no list, as bash's `for ... in $(...)`.
    for other in String::from_utf8_lossy(&out.stdout).split_whitespace() {
        let other = format!("wg-{other}");
        if other != conn && run.vpn_active(&other) {
            eprintln!("Bringing {other} down first: one MainBus tunnel at a time.");
            run.nmcli(&["connection", "down", "id", &other])?;
        }
    }
    run.nmcli(&["connection", "up", "id", &conn])
}

pub fn down(run: &mut Run) -> Step {
    run.vpn_ready()?;
    let conn = run.loc.get("wg_iface").to_string();
    if run.vpn_active(&conn) {
        run.nmcli(&["connection", "down", "id", &conn])
    } else {
        println!("{conn} is not up.");
        Ok(())
    }
}
