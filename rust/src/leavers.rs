//! Cuts off VPN access of people who left: disables, in wg-portal, every
//! peer whose linked user is no longer an active member of any of authentik's
//! VPN groups (ADR-0026, platform/wg-portal/README.md, "Leavers").
//! wg-portal does not sync users from authentik, so without this a leaver's
//! WireGuard key keeps working.
//!
//! What it never does: delete a peer (a disabled peer stays for audit and
//! can be enabled again; its only write is a PUT of the peer), touch the
//! operator's peer, or act on an empty answer from authentik.

use crate::client::{Call, Client, url_path};
use crate::form::{encode, path_escape};
use crate::log::Logger;
use serde::Deserialize;
use serde_json::value::RawValue;
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
use std::time::Instant;

/// Options of one run.
pub struct Options {
    /// Groups whose active members keep their peers.
    pub groups: Vec<String>,
    /// wg-portal's local admin: peers it owns (the operator's peer, made by
    /// mainbus up) are never touched.
    pub admin_user: String,
    /// If above 0, gives peers of members that have no expiry one that many
    /// days ahead (ADR-0026's 90 days). Existing dates stay.
    pub expiry_days: i64,
    /// Logs what would change and writes nothing.
    pub dry_run: bool,
    /// The run's time, Unix seconds (the date in reasons and expiries).
    pub now: i64,
}

/// Peers by what happened to them, as "id (display name, user)".
#[derive(Debug, Default)]
pub struct Report {
    pub disabled: Vec<String>,
    pub expiry_set: Vec<String>,
    pub failed: Vec<String>,
}

/// authentik: group members from authentik's API (v3), with a token.
pub struct Authentik {
    /// https://auth.<domain>
    pub url: String,
    pub token: String,
    pub http: Client,
}

/// wg-portal's REST API (v1), as its local admin: HTTP basic with the
/// admin's name and API token.
pub struct WgPortal {
    /// https://vpn.<domain>
    pub url: String,
    pub user: String,
    pub token: String,
    pub http: Client,
}

/// What the job reads of a peer. raw is the whole object as wg-portal sent
/// it: its PUT replaces the record, so every field the job does not change
/// goes back exactly as it came (keys included).
#[derive(Debug, Clone)]
pub struct Peer {
    pub id: String,
    pub user: String,
    pub name: String,
    pub interface: String,
    pub disabled: bool,
    pub expires_at: String,
    raw: BTreeMap<String, Box<RawValue>>,
}

#[derive(Deserialize)]
struct PeerFields {
    #[serde(default, rename = "Identifier")]
    id: Option<String>,
    #[serde(default, rename = "UserIdentifier")]
    user: Option<String>,
    #[serde(default, rename = "DisplayName")]
    name: Option<String>,
    #[serde(default, rename = "InterfaceIdentifier")]
    interface: Option<String>,
    #[serde(default, rename = "Disabled")]
    disabled: Option<bool>,
    #[serde(default, rename = "ExpiresAt")]
    expires_at: Option<String>,
}

#[derive(Deserialize, Default)]
struct Pagination {
    /// 0 on the last page.
    #[serde(default)]
    next: Option<i64>,
}

#[derive(Deserialize)]
struct Page<T> {
    #[serde(default)]
    pagination: Option<Pagination>,
    #[serde(default = "Vec::new")]
    results: Vec<T>,
}

/// Sends call and returns the body of a 2xx answer. The error carries the
/// status and the start of the body, never the credentials.
fn send(http: &Client, call: Call, method: &str, url: &str) -> Result<Vec<u8>, String> {
    let a = http.send(call.limit(16 << 20))?;
    if a.status / 100 != 2 {
        return Err(format!("{method} {}: {}: {}", url_path(url), a.status_line(), a.body_start(200)));
    }
    Ok(a.body)
}

fn decode<T: serde::de::DeserializeOwned>(body: &[u8]) -> Result<T, String> {
    serde_json::from_slice(body).map_err(|e| e.to_string())
}

impl Authentik {
    /// The e-mail addresses, lower case, of the active direct members of
    /// group, and whether the group exists. A group that does not exist has
    /// no members: it is not an error, so customer-admins may come later
    /// (ADR-0024).
    pub fn members(&self, group: &str, deadline: Instant) -> Result<(Vec<String>, bool), String> {
        #[derive(Deserialize)]
        struct Group {
            #[serde(default)]
            pk: Option<String>,
            #[serde(default)]
            name: Option<String>,
        }
        let groups: Page<Group> =
            self.get(&format!("/api/v3/core/groups/?{}", encode(&[("name", group)])), deadline)?;
        let pk = groups
            .results
            .into_iter()
            .filter(|g| g.name.as_deref() == Some(group))
            .map(|g| g.pk.unwrap_or_default())
            .next_back()
            .unwrap_or_default();
        if pk.is_empty() {
            return Ok((Vec::new(), false));
        }
        #[derive(Deserialize)]
        struct User {
            #[serde(default)]
            email: Option<String>,
            #[serde(default)]
            is_active: Option<bool>,
        }
        let mut emails = Vec::new();
        let mut n: i64 = 1;
        while n != 0 {
            let q = encode(&[("groups_by_pk", &pk), ("page", &n.to_string()), ("page_size", "100")]);
            let users: Page<User> = self.get(&format!("/api/v3/core/users/?{q}"), deadline)?;
            for u in users.results {
                let email = u.email.unwrap_or_default();
                let email = email.trim();
                // A deactivated user has left, even while still in the group.
                if u.is_active == Some(true) && !email.is_empty() {
                    emails.push(email.to_lowercase());
                }
            }
            n = users.pagination.and_then(|p| p.next).unwrap_or(0);
        }
        Ok((emails, true))
    }

    fn get<T: serde::de::DeserializeOwned>(&self, path: &str, deadline: Instant) -> Result<T, String> {
        let url = format!("{}{path}", self.url.trim_end_matches('/'));
        let call =
            Call::new("GET", &url).header("Authorization", format!("Bearer {}", self.token)).deadline(Some(deadline));
        decode(&send(&self.http, call, "GET", &url)?)
    }
}

impl WgPortal {
    /// The peers of every interface.
    pub fn peers(&self, deadline: Instant) -> Result<Vec<Peer>, String> {
        #[derive(Deserialize)]
        struct Iface {
            #[serde(default, rename = "Identifier")]
            id: Option<String>,
        }
        let ifaces: Vec<Iface> = decode(&self.call("GET", "/api/v1/interface/all", None, deadline)?)?;
        let mut all = Vec::new();
        for i in ifaces {
            let id = i.id.unwrap_or_default();
            let path = format!("/api/v1/peer/by-interface/{}", path_escape(&id));
            let raws: Vec<BTreeMap<String, Box<RawValue>>> = decode(&self.call("GET", &path, None, deadline)?)?;
            for raw in raws {
                let text = serde_json::to_string(&raw).map_err(|e| e.to_string())?;
                let f: PeerFields = serde_json::from_str(&text).map_err(|e| format!("peer on {id}: {e}"))?;
                all.push(Peer {
                    id: f.id.unwrap_or_default(),
                    user: f.user.unwrap_or_default(),
                    name: f.name.unwrap_or_default(),
                    interface: f.interface.unwrap_or_default(),
                    disabled: f.disabled.unwrap_or(false),
                    expires_at: f.expires_at.unwrap_or_default(),
                    raw,
                });
            }
        }
        Ok(all)
    }

    /// Writes p back: its raw object with Disabled, DisabledReason and
    /// ExpiresAt replaced by p's.
    pub fn update(&self, p: &Peer, reason: &str, deadline: Instant) -> Result<(), String> {
        // Every other field goes back as the raw text wg-portal sent.
        let mut out = p.raw.clone();
        let mut set = |k: &str, v: Value| -> Result<(), String> {
            out.insert(k.to_string(), RawValue::from_string(v.to_string()).map_err(|e| e.to_string())?);
            Ok(())
        };
        set("Disabled", json!(p.disabled))?;
        if p.disabled {
            set("DisabledReason", json!(reason))?;
        }
        set("ExpiresAt", json!(p.expires_at))?;
        let body = serde_json::to_vec(&out).map_err(|e| e.to_string())?;
        // The identifier is the public key, base64 with + and /; wg-portal's
        // route is by-id/{id...}, which takes the rest of the path, unescaped.
        let path = format!("/api/v1/peer/by-id/{}", path_escape(&p.id));
        self.call("PUT", &path, Some(body), deadline).map(|_| ())
    }

    fn call(&self, method: &str, path: &str, body: Option<Vec<u8>>, deadline: Instant) -> Result<Vec<u8>, String> {
        let url = format!("{}{path}", self.url.trim_end_matches('/'));
        let mut call = Call::new(method, &url)
            .basic_auth(&self.user, &self.token)
            .header("Content-Type", "application/json")
            .deadline(Some(deadline));
        if let Some(b) = body {
            call = call.body(b);
        }
        send(&self.http, call, method, &url)
    }
}

/// Reads authentik's members, then reconciles every peer of every interface.
pub fn run(g: &Authentik, w: &WgPortal, o: &Options, log: &Logger, deadline: Instant) -> (Report, Result<(), String>) {
    let mut rep = Report::default();
    let mut members: HashSet<String> = HashSet::new();
    let mut seen = 0;
    for group in &o.groups {
        let (emails, exists) = match g.members(group, deadline) {
            Ok(m) => m,
            Err(e) => return (rep, Err(format!("authentik: members of {group}: {e}"))),
        };
        if !exists {
            log.info("group does not exist in authentik, counted as empty", &[("group", json!(group))]);
        } else {
            seen += 1;
        }
        log.info("group read", &[("group", json!(group)), ("active_members", json!(emails.len()))]);
        members.extend(emails);
    }
    // Never act on an empty answer. Not one group found means something is
    // wrong with authentik or the token: an error. Groups found but empty is a
    // new installation whose operator has not made his account yet (by
    // hand, ADR-0024): nothing to do, and not a failed Job every hour.
    if seen == 0 {
        return (rep, Err("authentik: none of the groups found; refusing to disable anything".to_string()));
    }
    if members.is_empty() {
        log.warn("no active member in any of the groups; changing nothing", &[("groups", json!(o.groups.join(",")))]);
        return (rep, Ok(()));
    }

    let peers = match w.peers(deadline) {
        Ok(p) => p,
        Err(e) => return (rep, Err(format!("wg-portal: {e}"))),
    };
    let reason = format!(
        "Not an active member of {} in authentik; disabled by vpn-leavers on {}",
        o.groups.join(", "),
        crate::clock::date(o.now, 0)
    );
    let admin = o.admin_user.trim().to_lowercase();
    for mut p in peers {
        let owner = p.user.trim().to_lowercase();
        let label = format!("{} ({}, {})", p.id, p.name, p.user);
        let attrs = |extra: Vec<(&'static str, Value)>| {
            let mut a = vec![("peer", json!(p.id)), ("name", json!(p.name)), ("user", json!(p.user))];
            a.extend(extra);
            a.push(("dry_run", json!(o.dry_run)));
            a
        };
        let disable = if owner.is_empty() || owner == admin {
            // The operator's peer, or one an admin made for nobody.
            continue;
        } else if p.disabled {
            // Already off: its reason stays, whoever disabled it.
            continue;
        } else if !members.contains(&owner) {
            log.info("disable", &attrs(vec![]));
            true
        } else if o.expiry_days > 0 && p.expires_at.is_empty() {
            let expires = crate::clock::date(o.now, o.expiry_days);
            log.info("set expiry", &attrs(vec![("expires", json!(expires))]));
            false
        } else {
            continue;
        };
        if disable {
            p.disabled = true;
        } else {
            p.expires_at = crate::clock::date(o.now, o.expiry_days);
        }
        let mut list = if disable { &mut rep.disabled } else { &mut rep.expiry_set };
        if !o.dry_run
            && let Err(e) = w.update(&p, &reason, deadline)
        {
            log.error("update failed", &[("peer", json!(p.id)), ("err", json!(e))]);
            list = &mut rep.failed;
        }
        list.push(label);
    }
    if !rep.failed.is_empty() {
        let n = rep.failed.len();
        return (rep, Err(format!("wg-portal: {n} peer updates failed")));
    }
    (rep, Ok(()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::http::{Request, Response};
    use crate::testing::tls::TestServer;
    use crate::testing::{FnHandler, basic_auth, json as answer};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    #[derive(Clone)]
    struct AuthentikUser {
        email: &'static str,
        active: bool,
    }

    /// authentik's two endpoints the job reads, as authentik 2026.8 answers
    /// them: groups by name, and users by group, paginated.
    #[derive(Default)]
    struct AuthentikState {
        /// Group name to members; a missing name does not exist.
        groups: BTreeMap<String, Vec<AuthentikUser>>,
        fail: bool,
        per_page: usize,
    }

    fn authentik_handler(st: &Mutex<AuthentikState>, r: &Request) -> Response {
        let g = st.lock().unwrap();
        if g.fail {
            return Response::text(500, "boom");
        }
        if r.header("Authorization") != "Bearer authentik-token" {
            return Response::text(403, "no");
        }
        match (r.method.as_str(), r.path.as_str()) {
            ("GET", "/api/v3/core/groups/") => {
                let name = r.query_value("name");
                let results: Vec<Value> = if g.groups.contains_key(&name) {
                    vec![json!({"pk": format!("pk-{name}"), "name": name})]
                } else {
                    vec![]
                };
                answer(200, &json!({"pagination": {"next": 0, "count": results.len()}, "results": results}))
            }
            ("GET", "/api/v3/core/users/") => {
                let pk = r.query_value("groups_by_pk");
                let members = g.groups.get(pk.trim_start_matches("pk-")).cloned().unwrap_or_default();
                let page: usize = r.query_value("page").parse().unwrap_or(1).max(1);
                let per = if g.per_page == 0 { 100 } else { g.per_page };
                let start = ((page - 1) * per).min(members.len());
                let end = (page * per).min(members.len());
                let next = if end < members.len() { page + 1 } else { 0 };
                let results: Vec<Value> =
                    members[start..end].iter().map(|u| json!({"email": u.email, "is_active": u.active})).collect();
                answer(200, &json!({"pagination": {"next": next, "count": members.len()}, "results": results}))
            }
            _ => Response::text(404, "404 page not found"),
        }
    }

    /// wg-portal: peers per interface, every write recorded.
    #[derive(Default)]
    struct WgState {
        /// id to the peer's full JSON object.
        peers: BTreeMap<String, Value>,
        puts: Vec<Value>,
        deletes: usize,
        fail_put: String,
    }

    fn wg_handler(st: &Mutex<WgState>, r: &Request) -> Response {
        let mut w = st.lock().unwrap();
        if r.method == "DELETE" {
            w.deletes += 1;
            return Response::new(204);
        }
        if basic_auth(r) != Some(("mainbus-admin".into(), "wg-token".into())) {
            return Response::text(401, "no");
        }
        if r.method == "GET" && r.path == "/api/v1/interface/all" {
            return answer(200, &json!([{"Identifier": "wg0"}]));
        }
        // wg-portal v2.3.1 registers {id...}: a public key may contain slashes.
        if let Some(id) = r.path.strip_prefix("/api/v1/peer/by-interface/")
            && r.method == "GET"
        {
            let list: Vec<Value> = w.peers.values().filter(|p| p["InterfaceIdentifier"] == id).cloned().collect();
            return answer(200, &Value::Array(list));
        }
        if let Some(id) = r.path.strip_prefix("/api/v1/peer/by-id/")
            && r.method == "PUT"
        {
            let Ok(p) = serde_json::from_slice::<Value>(&r.body) else {
                return Response::text(400, "bad body");
            };
            if p["Identifier"] != id {
                return Response::text(400, "bad body");
            }
            if id == w.fail_put {
                return Response::text(500, r#"{"Code":500,"Message":"db down"}"#);
            }
            w.puts.push(p.clone());
            w.peers.insert(id.to_string(), p.clone());
            return answer(200, &p);
        }
        Response::text(404, "404 page not found")
    }

    /// A peer as wg-portal's API returns it, with fields the job must send
    /// back unchanged.
    fn peer(id: &str, user: &str, disabled: bool, expires: &str) -> Value {
        json!({
            "Identifier": id, "DisplayName": format!("laptop of {user}"), "UserIdentifier": user,
            "InterfaceIdentifier": "wg0", "Disabled": disabled, "DisabledReason": "", "ExpiresAt": expires,
            "PrivateKey": format!("private-{id}"), "Addresses": ["10.44.0.9/32"], "Mode": "client",
            "Mtu": {"Value": 1280.0, "Overridable": true},
        })
    }

    struct World {
        authentik: Arc<Mutex<AuthentikState>>,
        wg: Arc<Mutex<WgState>>,
        g: Authentik,
        w: WgPortal,
    }

    fn new_world() -> World {
        let mut gs = AuthentikState::default();
        gs.groups.insert(
            "mainbus-vpn-users".into(),
            vec![
                AuthentikUser { email: "Ada@Example.test", active: true },
                AuthentikUser { email: "bob@example.test", active: false },
            ],
        );
        gs.groups.insert("mainbus-admins".into(), vec![AuthentikUser { email: "operator@example.test", active: true }]);
        let mut ws = WgState::default();
        for p in [
            peer("ada+/1=", "ada@example.test", false, ""),
            peer("carl+/1=", "carl@example.test", false, ""),
            peer("bob+/1=", "bob@example.test", false, "2027-01-01"),
            peer("op+/1=", "mainbus-admin", false, ""),
            peer("anon+/1=", "", false, ""),
            peer("dan+/1=", "dan@example.test", true, ""),
            peer("opu+/1=", "operator@example.test", false, "2026-12-31"),
        ] {
            ws.peers.insert(p["Identifier"].as_str().unwrap().to_string(), p);
        }
        let (authentik, wg) = (Arc::new(Mutex::new(gs)), Arc::new(Mutex::new(ws)));
        let (g2, w2) = (authentik.clone(), wg.clone());
        let gsrv = TestServer::start(true, Arc::new(FnHandler(move |r: &Request| authentik_handler(&g2, r))));
        let wsrv = TestServer::start(true, Arc::new(FnHandler(move |r: &Request| wg_handler(&w2, r))));
        World {
            authentik,
            wg,
            g: Authentik { url: gsrv.url.clone(), token: "authentik-token".into(), http: gsrv.client() },
            w: WgPortal {
                url: wsrv.url.clone(),
                user: "mainbus-admin".into(),
                token: "wg-token".into(),
                http: wsrv.client(),
            },
        }
    }

    /// 2026-10-29T03:00:00Z.
    const TODAY: i64 = 1_793_242_800;

    fn options() -> Options {
        Options {
            groups: vec!["mainbus-vpn-users".into(), "mainbus-admins".into(), "customer-admins".into()],
            admin_user: "mainbus-admin".into(),
            expiry_days: 0,
            dry_run: false,
            now: TODAY,
        }
    }

    impl World {
        fn run(&self, o: &Options) -> (Report, Result<(), String>) {
            run(&self.g, &self.w, o, &Logger::discard(), Instant::now() + Duration::from_secs(60))
        }

        fn peer(&self, id: &str) -> Value {
            self.wg.lock().unwrap().peers[id].clone()
        }

        fn puts(&self) -> usize {
            self.wg.lock().unwrap().puts.len()
        }
    }

    #[test]
    fn today_is_the_29th() {
        assert_eq!(crate::clock::date(TODAY, 0), "2026-10-29");
    }

    #[test]
    fn leavers_are_disabled_with_a_reason() {
        let w = new_world();
        let (rep, res) = w.run(&options());
        res.expect("run");
        // carl is in no group; bob is in one but deactivated in authentik.
        for id in ["carl+/1=", "bob+/1="] {
            let p = w.peer(id);
            assert_eq!(p["Disabled"], true, "{id} not disabled");
            let reason = p["DisabledReason"].as_str().unwrap_or("");
            assert!(reason.contains("mainbus-vpn-users") && reason.contains("2026-10-29"), "{id} reason {reason:?}");
        }
        assert_eq!(rep.disabled.len(), 2, "{rep:?}");
        assert_eq!(w.wg.lock().unwrap().deletes, 0, "the job never deletes");
    }

    #[test]
    fn members_and_the_operator_are_left_alone() {
        let w = new_world();
        w.run(&options()).1.unwrap();
        // ada matches whatever the case of her address; the operator's peer
        // (owned by wg-portal's admin, or by nobody) is never touched.
        for id in ["ada+/1=", "op+/1=", "anon+/1=", "opu+/1="] {
            assert_eq!(w.peer(id)["Disabled"], false, "{id} was disabled");
        }
        for p in &w.wg.lock().unwrap().puts {
            let id = p["Identifier"].as_str().unwrap();
            assert!(!["op+/1=", "anon+/1=", "dan+/1="].contains(&id), "wrote {id}");
        }
    }

    #[test]
    fn every_other_field_is_sent_back() {
        let w = new_world();
        w.run(&options()).1.unwrap();
        let p = w.peer("carl+/1=");
        // wg-portal's PUT replaces the whole record: anything left out is lost.
        assert_eq!(p["PrivateKey"], "private-carl+/1=");
        assert_eq!(p["Mode"], "client");
        assert_eq!(p["DisplayName"], "laptop of carl@example.test");
        assert_eq!(p["Mtu"]["Value"], 1280.0, "Mtu lost: {}", p["Mtu"]);
        assert_eq!(p["Addresses"], json!(["10.44.0.9/32"]));
    }

    #[test]
    fn dry_run_writes_nothing() {
        let w = new_world();
        let mut o = options();
        o.dry_run = true;
        o.expiry_days = 90;
        let (rep, res) = w.run(&o);
        res.unwrap();
        assert_eq!(w.puts(), 0, "dry run wrote peers");
        assert!(rep.disabled.len() == 2 && rep.expiry_set.len() == 1, "dry run report: {rep:?}");
    }

    #[test]
    fn expiry_is_set_on_peers_without_one() {
        let w = new_world();
        let mut o = options();
        o.expiry_days = 90;
        w.run(&o).1.unwrap();
        assert_eq!(w.peer("ada+/1=")["ExpiresAt"], "2027-01-27");
        assert_eq!(w.peer("opu+/1=")["ExpiresAt"], "2026-12-31", "an existing expiry was changed");
        // The operator's peer has no expiry on purpose (platform/wg-portal).
        assert_eq!(w.peer("op+/1=")["ExpiresAt"], "", "operator's peer got an expiry");
    }

    #[test]
    fn no_expiry_unless_asked() {
        let w = new_world();
        w.run(&options()).1.unwrap();
        assert_eq!(w.peer("ada+/1=")["ExpiresAt"], "");
    }

    #[test]
    fn customer_admins_keep_their_peers() {
        // customer-admins belongs to the customer layer; until it exists the
        // other tests run without it, as a group that counts as empty.
        let w = new_world();
        w.authentik
            .lock()
            .unwrap()
            .groups
            .insert("customer-admins".into(), vec![AuthentikUser { email: "carl@example.test", active: true }]);
        w.run(&options()).1.unwrap();
        assert_eq!(w.peer("carl+/1=")["Disabled"], false, "carl is a customer admin and was disabled");
    }

    #[test]
    fn members_on_later_pages_count() {
        let w = new_world();
        {
            let mut g = w.authentik.lock().unwrap();
            g.per_page = 1;
            g.groups.insert(
                "mainbus-vpn-users".into(),
                vec![
                    AuthentikUser { email: "x@example.test", active: true },
                    AuthentikUser { email: "y@example.test", active: true },
                    AuthentikUser { email: "carl@example.test", active: true },
                ],
            );
        }
        w.run(&options()).1.unwrap();
        assert_eq!(w.peer("carl+/1=")["Disabled"], false, "carl, on page 3, was disabled");
    }

    #[test]
    fn empty_groups_change_nothing_and_are_not_a_failure() {
        // A new installation: the groups exist, the operator has not made his
        // own account yet (by hand, ADR-0024). Nothing to judge, nothing
        // written, and no failed Job (KubeJobFailed) every hour until then.
        let w = new_world();
        {
            let mut g = w.authentik.lock().unwrap();
            g.groups.clear();
            g.groups.insert("mainbus-vpn-users".into(), vec![]);
            g.groups.insert("mainbus-admins".into(), vec![]);
        }
        w.run(&options()).1.expect("empty groups failed the run");
        assert_eq!(w.puts(), 0);
    }

    #[test]
    fn no_group_visible_is_a_fault() {
        // Not one of the groups found: a token that cannot see groups, or a
        // wrong authentik, not a new installation.
        let w = new_world();
        w.authentik.lock().unwrap().groups.clear();
        assert!(w.run(&options()).1.is_err(), "run went on without seeing any group");
        assert_eq!(w.puts(), 0);
    }

    #[test]
    fn authentik_error_changes_nothing() {
        let w = new_world();
        w.authentik.lock().unwrap().fail = true;
        assert!(w.run(&options()).1.is_err(), "run went on after authentik failed");
        assert_eq!(w.puts(), 0);
    }

    #[test]
    fn wrong_authentik_token_changes_nothing() {
        let mut w = new_world();
        w.g.token = "wrong".into();
        assert!(w.run(&options()).1.is_err(), "run went on with a refused token");
        assert_eq!(w.puts(), 0);
    }

    #[test]
    fn one_failed_update_does_not_stop_the_others() {
        let w = new_world();
        w.wg.lock().unwrap().fail_put = "carl+/1=".into();
        let (rep, res) = w.run(&options());
        assert!(res.is_err(), "run reported success with a failed update");
        assert_eq!(w.peer("bob+/1=")["Disabled"], true, "bob was not disabled after carl failed");
        assert!(rep.failed.len() == 1 && rep.failed[0].contains("carl") && rep.disabled.len() == 1, "report: {rep:?}");
    }

    #[test]
    fn trimmed_admin_user_is_still_protected() {
        let w = new_world();
        let mut o = options();
        o.admin_user = " mainbus-admin\n".into();
        o.expiry_days = 90;
        w.run(&o).1.unwrap();
        let op = w.peer("op+/1=");
        assert_eq!(op["Disabled"], false, "operator's peer was disabled");
        assert_eq!(op["ExpiresAt"], "", "operator's peer got an expiry");
    }

    #[test]
    fn whitespace_only_emails_do_not_bypass_empty_members_stop() {
        let w = new_world();
        {
            let mut g = w.authentik.lock().unwrap();
            g.groups.clear();
            g.groups.insert("mainbus-vpn-users".into(), vec![AuthentikUser { email: "   ", active: true }]);
        }
        let (rep, res) = w.run(&options());
        res.expect("whitespace-only members should be treated as empty");
        assert!(rep.disabled.is_empty(), "{rep:?}");
        assert_eq!(w.puts(), 0);
    }
}
