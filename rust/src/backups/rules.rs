//! The four forms of the backups pages: their
//! values as typed, their defaults, and the checks that say early and in
//! plain words what the cluster would refuse. The API server's dry run is
//! the authority; these only spare the person a round trip, and catch what
//! a dry run cannot see (a database's pods and claims meet the quota only
//! once they are made).
//!
//! Every form makes new objects only: a name already taken by an object of
//! that kind is refused here, and by the API server (409) anyway.

use super::api::dns_label;
use super::model::{ArchiveRow, Image, Overview, SnapshotRow};
use super::objects;
use super::quantity::{bytes, fmt_bytes, millis};
use super::{OBJECT_STORE, RETENTION_DEFAULT_DAYS, RETENTION_MAX_DAYS, SNAPSHOT_QUOTA_KEY};
use crate::clock::{parse_rfc3339, rfc3339};
use crate::form::get;
use serde_json::Value;

/// A check that failed: the form field it is about (the HTML name), or
/// FORM for the form as a whole (the quota).
#[derive(Clone, Debug, PartialEq)]
pub struct FieldError {
    pub field: &'static str,
    pub message: String,
}

/// The field of an error about the whole form.
pub const FORM: &str = "form";

fn err(field: &'static str, message: impl Into<String>) -> FieldError {
    FieldError { field, message: message.into() }
}

/// The classes a restored claim may take: with or without nightly backups.
pub const RESTORE_CLASSES: [&str; 2] = ["longhorn", "longhorn-nobackup"];
/// A typo guard on sizes; the quota decides the rest.
pub const MAX_SIZE_GI: u32 = 16_384;
const GIB: u128 = 1 << 30;

/// What CloudNativePG needs per instance, by quota key: the instance's
/// requests and limit plus the Barman sidecar's.
fn per_instance(size_gi: u32) -> [(&'static str, u128); 4] {
    [
        ("requests.storage", u128::from(size_gi) * GIB),
        ("requests.cpu", 110),
        ("requests.memory", 576 << 20),
        ("limits.memory", 768 << 20),
    ]
}

/// A quota key's remaining amount (bytes, or millicores for CPU); None when
/// the namespace has no such limit or a value does not parse.
fn left(ov: &Overview, key: &str) -> Option<u128> {
    let q = ov.quota.as_ref()?;
    let parse = if key.ends_with(".cpu") { millis } else { bytes };
    let hard = parse(q.hard.get(key)?)?;
    let used = match q.used.get(key) {
        Some(u) => parse(u)?,
        None => 0,
    };
    Some(hard.saturating_sub(used))
}

/// An amount of a quota key for a person: millicores for CPU, else bytes.
fn amount(key: &str, n: u128) -> String {
    if key.ends_with(".cpu") { format!("{n}m") } else { fmt_bytes(n) }
}

/// Each need against what the quota has left.
fn quota_errors(ov: &Overview, needs: &[(&'static str, u128)]) -> Vec<FieldError> {
    let mut out = Vec::new();
    for (key, need) in needs {
        if let Some(l) = left(ov, key)
            && *need > l
        {
            out.push(err(
                FORM,
                format!(
                    "This needs {} of {key}; the namespace's quota has {} left. Free some first, or ask the \
                     operator for a larger quota.",
                    amount(key, *need),
                    amount(key, l)
                ),
            ));
        }
    }
    out
}

/// A name for a VolumeSnapshot or a claim: a DNS label.
fn check_label(name: &str, errors: &mut Vec<FieldError>) {
    if name.is_empty() {
        errors.push(err("name", "Enter a name."));
    } else if !dns_label(name) {
        errors.push(err(
            "name",
            "Use lowercase letters, digits and hyphens, at most 63 characters, starting and ending with a letter \
             or digit.",
        ));
    }
}

/// ^[a-z]([-a-z0-9]{0,38}[a-z0-9])?$: a database's name, short enough for
/// <name>-daily, <name>-rw and its pods' names.
pub fn database_name_ok(name: &str) -> bool {
    let b = name.as_bytes();
    let last = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    !b.is_empty()
        && b.len() <= 40
        && b[0].is_ascii_lowercase()
        && last(b[b.len() - 1])
        && b.iter().all(|&c| last(c) || c == b'-')
}

/// A database's name: the pattern, no Cluster of that name, and no archive
/// of that name in the store it will archive into (a new database meeting
/// an old archive stops archiving, ADR-0045 section 1.4).
fn check_database_name(ov: &Overview, name: &str, store: &str, errors: &mut Vec<FieldError>) {
    if name.is_empty() {
        errors.push(err("name", "Enter a name."));
    } else if !database_name_ok(name) {
        errors.push(err(
            "name",
            "Use lowercase letters, digits and hyphens, at most 40 characters, starting with a letter and ending \
             with a letter or digit.",
        ));
    } else if ov.databases.iter().any(|d| d.name == name) {
        errors.push(err("name", format!("A database named {name} exists already; choose another name.")));
    } else if let Some(d) = ov.databases.iter().find(|d| d.store == store && d.server == name) {
        errors.push(err(
            "name",
            format!(
                "The database {} archives into {store} as {name}: a new database of that name would not archive. \
                 Choose another name.",
                d.name
            ),
        ));
    } else if archive_taken(ov, store, name) {
        errors.push(err(
            "name",
            format!(
                "The archive {store} already holds a database named {name}, a deleted one's: a new database of \
                 that name would not archive. Choose another name."
            ),
        ));
    }
}

fn archive_taken(ov: &Overview, store: &str, server: &str) -> bool {
    ov.archives.iter().any(|a| a.store == store && a.server == server)
}

/// A whole number from min to max, or the message.
fn whole(value: &str, min: u32, max: u32, field: &'static str, what: &str, errors: &mut Vec<FieldError>) -> u32 {
    match value.parse::<u32>() {
        Ok(n) if (min..=max).contains(&n) => n,
        _ => {
            errors.push(err(field, format!("Enter {what} from {min} to {max}.")));
            0
        }
    }
}

fn instances(value: &str, errors: &mut Vec<FieldError>) -> u32 {
    match value {
        "1" => 1,
        "2" => 2,
        "3" => 3,
        _ => {
            errors.push(err("instances", "Choose 1, 2 or 3 instances."));
            0
        }
    }
}

/// The first n characters of base, without a trailing hyphen.
fn cut(base: &str, n: usize) -> String {
    let s: String = base.chars().take(n).collect();
    s.trim_end_matches('-').to_string()
}

/// <stem><suffix>, else <stem><suffix>-2, -3... while taken; the stem is
/// cut so the whole fits max characters.
fn free_name(stem: &str, suffix: &str, max: usize, taken: impl Fn(&str) -> bool) -> String {
    for n in 1..1000 {
        let tail = if n == 1 { suffix.to_string() } else { format!("{suffix}-{n}") };
        let name = format!("{}{tail}", cut(stem, max.saturating_sub(tail.len())));
        if !taken(&name) {
            return name;
        }
    }
    String::new()
}

/// Whole GiB holding a quantity, rounded up, at least 1.
fn gib_up(q: &str) -> Option<u32> {
    let b = bytes(q)?;
    u32::try_from(b.div_ceil(GIB).max(1)).ok()
}

/// A time as a datetime-local input sends it (2026-12-09T10:15 or with
/// seconds), read as UTC; a full RFC 3339 time is taken as it is.
pub fn parse_target(s: &str) -> Option<i64> {
    let s = s.trim();
    parse_rfc3339(s).or_else(|| parse_rfc3339(&format!("{s}Z"))).or_else(|| parse_rfc3339(&format!("{s}:00Z")))
}

/// A time for a datetime-local input: 2026-12-09T10:15:00, UTC.
pub fn datetime_local(unix: i64) -> String {
    rfc3339(unix).trim_end_matches('Z').to_string()
}

fn checkbox(value: &str) -> bool {
    matches!(value, "on" | "true" | "1" | "yes")
}

/// Snapshot now.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SnapshotForm {
    pub claim: String,
    pub name: String,
}

impl SnapshotForm {
    pub fn from_pairs(p: &[(String, String)]) -> Self {
        SnapshotForm { claim: get(p, "claim").trim().to_string(), name: get(p, "name").trim().to_string() }
    }

    /// The claim the link named if it is bound, else the first bound one;
    /// the name <claim>-<YYYYMMDD>-<HHMM>, UTC.
    pub fn defaults(ov: &Overview, now: i64, hint: &str) -> Self {
        let bound: Vec<&str> = ov.claims.iter().filter(|c| c.phase == "Bound").map(|c| c.name.as_str()).collect();
        let claim = bound.iter().find(|c| **c == hint).or(bound.first()).copied().unwrap_or("").to_string();
        let name = if claim.is_empty() { String::new() } else { snapshot_name(&claim, now) };
        SnapshotForm { claim, name }
    }

    pub fn check(&self, ov: &Overview, _now: i64) -> Result<Vec<Value>, Vec<FieldError>> {
        let mut errors = Vec::new();
        match ov.claims.iter().find(|c| c.name == self.claim) {
            None => errors.push(err("claim", "Choose a claim of this namespace.")),
            Some(c) if c.phase != "Bound" => {
                errors.push(err("claim", format!("The claim {} is not bound to a volume yet.", c.name)))
            }
            Some(_) => {}
        }
        check_label(&self.name, &mut errors);
        if ov.snapshots.iter().any(|s| s.name == self.name) {
            errors.push(err(
                "name",
                format!("A volume snapshot named {} exists already; choose another name.", self.name),
            ));
        }
        // The count the quota allows: its used value, else the snapshots
        // listed.
        if let Some(q) = &ov.quota
            && let Some(hard) = q.hard.get(SNAPSHOT_QUOTA_KEY).and_then(|h| bytes(h))
        {
            let used = q.used.get(SNAPSHOT_QUOTA_KEY).and_then(|u| bytes(u)).unwrap_or(ov.snapshots.len() as u128);
            if used >= hard {
                errors.push(err(
                    FORM,
                    format!(
                        "This namespace has {used} of {hard} snapshots; delete one first with kubectl or Headlamp."
                    ),
                ));
            }
        }
        if !errors.is_empty() {
            return Err(errors);
        }
        Ok(vec![objects::volume_snapshot(&ov.namespace, &self.name, &self.claim)])
    }
}

fn snapshot_name(claim: &str, now: i64) -> String {
    let t = rfc3339(now);
    // 2026-12-09T10:15:00Z: -20261209-1015
    let stamp = format!("-{}{}{}-{}{}", &t[0..4], &t[5..7], &t[8..10], &t[11..13], &t[14..16]);
    format!("{}{stamp}", cut(claim, 63 - stamp.len()))
}

/// Restore a snapshot into a new claim.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct RestoreClaimForm {
    pub snapshot: String,
    pub name: String,
    pub storage_class: String,
    /// GiB, as typed.
    pub size_gi: String,
}

impl RestoreClaimForm {
    pub fn from_pairs(p: &[(String, String)]) -> Self {
        RestoreClaimForm {
            snapshot: get(p, "snapshot").trim().to_string(),
            name: get(p, "name").trim().to_string(),
            storage_class: get(p, "storage_class").trim().to_string(),
            size_gi: get(p, "size").trim().to_string(),
        }
    }

    /// The snapshot the link named if it is ready, else the first ready
    /// one, never a virtual machine's disk's; the name <source
    /// claim>-restored (-2, -3 while taken); the source claim's class if a
    /// restore may take it, else longhorn; the snapshot's size rounded up
    /// to GiB.
    pub fn defaults(ov: &Overview, _now: i64, hint: &str) -> Self {
        let ready: Vec<_> = ov.snapshots.iter().filter(|s| restorable(ov, s)).collect();
        let Some(snap) = ready.iter().find(|s| s.name == hint).or(ready.first()).copied() else {
            return RestoreClaimForm::default();
        };
        let source = ov.claims.iter().find(|c| c.name == snap.source_claim);
        let base = if snap.source_claim.is_empty() { snap.name.as_str() } else { snap.source_claim.as_str() };
        let name = free_name(base, "-restored", 63, |n| ov.claims.iter().any(|c| c.name == n));
        let storage_class = match source {
            Some(c) if RESTORE_CLASSES.contains(&c.storage_class.as_str()) => c.storage_class.clone(),
            _ => RESTORE_CLASSES[0].to_string(),
        };
        let size = gib_up(&snap.restore_size).or_else(|| source.and_then(|c| gib_up(&c.size))).unwrap_or(1);
        RestoreClaimForm { snapshot: snap.name.clone(), name, storage_class, size_gi: size.to_string() }
    }

    pub fn check(&self, ov: &Overview, _now: i64) -> Result<Vec<Value>, Vec<FieldError>> {
        let mut errors = Vec::new();
        let snap = ov.snapshots.iter().find(|s| s.name == self.snapshot && s.ready);
        match snap {
            None => errors.push(err("snapshot", "Choose a ready volume snapshot of this namespace.")),
            Some(s) if vm_disk_snapshot(ov, s) => errors.push(err("snapshot", VM_DISK_RESTORE)),
            Some(_) => {}
        }
        check_label(&self.name, &mut errors);
        if ov.claims.iter().any(|c| c.name == self.name) {
            errors.push(err("name", format!("A claim named {} exists already; choose another name.", self.name)));
        }
        if !RESTORE_CLASSES.contains(&self.storage_class.as_str()) {
            errors.push(err("storage_class", "Choose longhorn (nightly backups) or longhorn-nobackup."));
        }
        let size = whole(&self.size_gi, 1, MAX_SIZE_GI, "size", "a whole number of GiB", &mut errors);
        if let Some(s) = snap
            && let Some(min) = gib_up(&s.restore_size)
            && size != 0
            && size < min
        {
            errors.push(err(
                "size",
                format!("The snapshot holds {}; the new claim needs at least {min} GiB.", s.restore_size),
            ));
        }
        if size != 0 {
            errors.extend(quota_errors(ov, &[("requests.storage", u128::from(size) * GIB)]));
        }
        let Some(snap) = snap.filter(|_| errors.is_empty()) else {
            return Err(errors);
        };
        let modes = ov
            .claims
            .iter()
            .find(|c| c.name == snap.source_claim)
            .map(|c| c.access_modes.clone())
            .filter(|m| !m.is_empty())
            .unwrap_or_else(|| vec!["ReadWriteOnce".to_string()]);
        Ok(vec![objects::restored_claim(&ov.namespace, &self.name, &snap.name, &self.storage_class, &modes, size)])
    }
}

/// Why a virtual machine's disk's snapshot is not restored here.
pub const VM_DISK_RESTORE: &str = "This snapshot is of a virtual machine's disk (a block volume): a claim restored \
     here would be a file system and stay Pending. Restore it with KubeVirt (a VirtualMachineRestore), or with \
     kubectl as a Block claim of class longhorn-migratable.";

/// The snapshot is of a claim of this namespace that is a virtual machine's
/// disk (ClaimRow::vm_disk). A snapshot whose claim is gone cannot tell.
pub fn vm_disk_snapshot(ov: &Overview, s: &SnapshotRow) -> bool {
    ov.claims.iter().any(|c| c.name == s.source_claim && c.vm_disk())
}

/// The restore form takes it: ready, and no virtual machine's disk's.
pub fn restorable(ov: &Overview, s: &SnapshotRow) -> bool {
    s.ready && !vm_disk_snapshot(ov, s)
}

/// Create a database (E2 when the namespace has no ObjectStore
/// db-backup yet, E3, E4).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct DatabaseForm {
    pub name: String,
    pub instances: String,
    /// GiB, as typed.
    pub size_gi: String,
    /// Days, as typed; used only when the ObjectStore is made with this
    /// database, otherwise the store's own retention holds.
    pub retention_days: String,
}

impl DatabaseForm {
    pub fn from_pairs(p: &[(String, String)]) -> Self {
        DatabaseForm {
            name: get(p, "name").trim().to_string(),
            instances: get(p, "instances").trim().to_string(),
            size_gi: get(p, "size").trim().to_string(),
            retention_days: get(p, "retention").trim().to_string(),
        }
    }

    /// Two instances of 4 GiB, a week of archive by default; the name is the person's to choose.
    pub fn defaults(_ov: &Overview, _now: i64, _hint: &str) -> Self {
        DatabaseForm {
            name: String::new(),
            instances: "2".to_string(),
            size_gi: "4".to_string(),
            retention_days: RETENTION_DEFAULT_DAYS.to_string(),
        }
    }

    /// Whether the namespace has the ObjectStore db-backup already.
    pub fn store_exists(ov: &Overview) -> bool {
        ov.stores.iter().any(|s| s.name == OBJECT_STORE)
    }

    /// Whether the objects may be sent: only with the Secret db-backup (the
    /// operator's key, which the UI never makes); without it the form offers
    /// the YAML only.
    pub fn apply_allowed(ov: &Overview) -> bool {
        ov.key_present == Some(true)
    }

    pub fn check(&self, ov: &Overview, _now: i64) -> Result<Vec<Value>, Vec<FieldError>> {
        let mut errors = Vec::new();
        check_database_name(ov, &self.name, OBJECT_STORE, &mut errors);
        let n = instances(&self.instances, &mut errors);
        let size = whole(&self.size_gi, 1, MAX_SIZE_GI, "size", "a whole number of GiB", &mut errors);
        let new_store = !Self::store_exists(ov);
        let retention = if new_store {
            whole(&self.retention_days, 1, RETENTION_MAX_DAYS, "retention", "a number of days", &mut errors)
        } else {
            0
        };
        if n != 0 && size != 0 {
            let needs = per_instance(size).map(|(k, v)| (k, v * u128::from(n)));
            errors.extend(quota_errors(ov, &needs));
        }
        if !errors.is_empty() {
            return Err(errors);
        }
        let mut out = Vec::new();
        if new_store {
            out.push(objects::object_store(&ov.namespace, retention));
        }
        out.push(objects::database(&ov.namespace, &self.name, n, size));
        out.push(objects::daily_backup(&ov.namespace, &self.name));
        Ok(out)
    }
}

/// Restore a database to a point in time into a new database.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct PitrForm {
    /// "<store>/<server>": an archive of the namespace.
    pub source: String,
    pub name: String,
    /// As typed, read as UTC: 2026-12-09T10:15:00.
    pub target_time: String,
    pub instances: String,
    /// GiB, as typed.
    pub size_gi: String,
    /// Back the new database up daily too, default off.
    pub daily_backup: bool,
}

/// The archive a source names, "<store>/<server>".
pub fn archive<'a>(ov: &'a Overview, source: &str) -> Option<&'a ArchiveRow> {
    let (store, server) = source.split_once('/')?;
    ov.archives.iter().find(|a| a.store == store && a.server == server)
}

/// The PostgreSQL image of the database that archives as a's server into
/// a's store; a deleted database's archive has none to tell
/// (Image::Default).
pub fn source_image(ov: &Overview, a: &ArchiveRow) -> Image {
    ov.databases
        .iter()
        .find(|d| d.store == a.store && d.server == a.server)
        .map(|d| d.image.clone())
        .unwrap_or_default()
}

impl PitrForm {
    pub fn from_pairs(p: &[(String, String)]) -> Self {
        PitrForm {
            source: get(p, "source").trim().to_string(),
            name: get(p, "name").trim().to_string(),
            target_time: get(p, "target_time").trim().to_string(),
            instances: get(p, "instances").trim().to_string(),
            size_gi: get(p, "size").trim().to_string(),
            daily_backup: checkbox(get(p, "daily_backup")),
        }
    }

    /// The archive the link named if it has a window, else the first that
    /// has one; the name <server>-pitr (-pitr-2 while taken); the window's
    /// end (ARCHIVE_LAG ago while archiving works); one instance; the
    /// source database's size, else 4 GiB.
    pub fn defaults(ov: &Overview, now: i64, hint: &str) -> Self {
        let usable: Vec<&ArchiveRow> = ov.archives.iter().filter(|a| a.window.is_some()).collect();
        let hinted = archive(ov, hint).filter(|a| a.window.is_some());
        let Some(a) = hinted.or(usable.first().copied()) else {
            return PitrForm { instances: "1".to_string(), size_gi: "4".to_string(), ..Default::default() };
        };
        let name = free_name(&a.server, "-pitr", 40, |n| {
            ov.databases.iter().any(|d| d.name == n || (d.store == a.store && d.server == n))
                || archive_taken(ov, &a.store, n)
        });
        let w = a.window.unwrap_or_default();
        let target = w.end(now);
        let size = ov
            .databases
            .iter()
            .find(|d| d.store == a.store && d.server == a.server)
            .and_then(|d| gib_up(&d.size))
            .unwrap_or(4);
        PitrForm {
            source: format!("{}/{}", a.store, a.server),
            name,
            target_time: datetime_local(target),
            instances: "1".to_string(),
            size_gi: size.to_string(),
            daily_backup: false,
        }
    }

    pub fn check(&self, ov: &Overview, now: i64) -> Result<Vec<Value>, Vec<FieldError>> {
        let mut errors = Vec::new();
        let source = archive(ov, &self.source).filter(|a| a.window.is_some());
        if source.is_none() {
            errors.push(err("source", "Choose an archive of this namespace with a point in time to restore to."));
        }
        let store = source.map(|a| a.store.as_str()).unwrap_or(OBJECT_STORE);
        check_database_name(ov, &self.name, store, &mut errors);
        let target = parse_target(&self.target_time);
        match (target, source.and_then(|a| a.window)) {
            (None, _) => errors.push(err("target_time", "Enter a time as 2026-12-09T10:15:00, in UTC.")),
            (Some(t), _) if t > now => errors.push(err("target_time", "The time is in the future.")),
            (Some(t), Some(w)) if w.until_now && t > w.end(now) => errors.push(err(
                "target_time",
                format!(
                    "The archive reaches only to about {} (UTC): PostgreSQL archives its WAL at the latest every \
                     5 minutes, and the upload takes a little more. Choose an earlier time, or wait a few minutes.",
                    datetime_local(w.end(now))
                ),
            )),
            (Some(t), Some(w)) if !w.contains(t, now) => errors.push(err(
                "target_time",
                format!(
                    "Choose a time between {} and {} (UTC): the archive holds nothing to restore outside it.",
                    datetime_local(w.first),
                    datetime_local(w.end(now))
                ),
            )),
            _ => {}
        }
        let n = instances(&self.instances, &mut errors);
        let size = whole(&self.size_gi, 1, MAX_SIZE_GI, "size", "a whole number of GiB", &mut errors);
        if n != 0 && size != 0 {
            let needs = per_instance(size).map(|(k, v)| (k, v * u128::from(n)));
            errors.extend(quota_errors(ov, &needs));
        }
        let (Some(a), Some(t)) = (source, target) else {
            return Err(errors);
        };
        if !errors.is_empty() {
            return Err(errors);
        }
        let ns = &ov.namespace;
        // The PostgreSQL of the database still writing this archive, else
        // CloudNativePG's default (Image::Default; the form says so).
        let image = source_image(ov, a);
        let mut out = vec![objects::pitr_database(ns, &self.name, &a.store, &a.server, &rfc3339(t), n, size, &image)];
        if self.daily_backup {
            out.push(objects::daily_backup(ns, &self.name));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backups::model::{
        ARCHIVE_LAG, ArchiveRow, ClaimRow, DatabaseRow, Image, Permissions, Quota, SnapshotRow, StoreRow, Window,
    };
    use serde_json::json;

    /// 2026-12-09T10:20:00Z.
    const NOW: i64 = 1_796_811_600;
    const FIRST: i64 = 1_796_171_460; // 2026-12-02T00:31:00Z

    fn pairs(kv: &[(&str, &str)]) -> Vec<(String, String)> {
        kv.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
    }

    fn fields(r: Result<Vec<Value>, Vec<FieldError>>) -> Vec<&'static str> {
        r.unwrap_err().iter().map(|e| e.field).collect()
    }

    fn messages(r: Result<Vec<Value>, Vec<FieldError>>) -> Vec<String> {
        r.unwrap_err().into_iter().map(|e| e.message).collect()
    }

    /// c-shop as the fake's fixtures show it.
    fn shop() -> Overview {
        let quota = |pairs: &[(&str, &str)]| pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
        Overview {
            namespace: "c-shop".into(),
            may: Permissions {
                snapshot: true,
                restore_claim: true,
                create_database: true,
                create_store: true,
                restore_database: true,
            },
            claims: vec![
                ClaimRow {
                    name: "data".into(),
                    size: "10Gi".into(),
                    storage_class: "longhorn".into(),
                    access_modes: vec!["ReadWriteOnce".into()],
                    phase: "Bound".into(),
                    volume: "pvc-1".into(),
                    nightly_group: Some(true),
                    ..Default::default()
                },
                ClaimRow {
                    name: "db".into(),
                    size: "4Gi".into(),
                    storage_class: "longhorn-nobackup".into(),
                    access_modes: vec!["ReadWriteOnce".into()],
                    phase: "Bound".into(),
                    volume: "pvc-2".into(),
                    nightly_group: Some(false),
                    ..Default::default()
                },
            ],
            snapshots: vec![SnapshotRow {
                name: "data-before-upgrade".into(),
                source_claim: "data".into(),
                class: "longhorn-offsite".into(),
                ready: true,
                restore_size: "10Gi".into(),
                created_at: Some(NOW - 3600),
                error: None,
            }],
            databases: vec![DatabaseRow {
                name: "shop-db".into(),
                instances: 2,
                ready_instances: 2,
                phase: "Cluster in healthy state".into(),
                store: "db-backup".into(),
                server: "shop-db".into(),
                size: "4Gi".into(),
                storage_class: "longhorn-nobackup".into(),
                window: Some(Window { first: FIRST, until_now: true, until: None }),
                ..Default::default()
            }],
            archives: vec![
                ArchiveRow {
                    store: "db-backup".into(),
                    server: "old-db".into(),
                    running: false,
                    window: Some(Window { first: FIRST - 7 * 86_400, until_now: false, until: Some(FIRST - 86_400) }),
                },
                ArchiveRow {
                    store: "db-backup".into(),
                    server: "shop-db".into(),
                    running: true,
                    window: Some(Window { first: FIRST, until_now: true, until: None }),
                },
            ],
            stores: vec![StoreRow {
                name: "db-backup".into(),
                endpoint: crate::backups::GATEWAY_URL.into(),
                destination: "s3://c-shop/".into(),
                retention: "7d".into(),
            }],
            quota: Some(Quota {
                hard: quota(&[
                    ("requests.storage", "50Gi"),
                    ("requests.cpu", "2"),
                    ("requests.memory", "8Gi"),
                    ("limits.memory", "16Gi"),
                    (SNAPSHOT_QUOTA_KEY, "10"),
                ]),
                used: quota(&[
                    ("requests.storage", "14Gi"),
                    ("requests.cpu", "220m"),
                    ("requests.memory", "1152Mi"),
                    ("limits.memory", "1536Mi"),
                    (SNAPSHOT_QUOTA_KEY, "1"),
                ]),
            }),
            key_present: Some(true),
            ..Default::default()
        }
    }

    #[test]
    fn snapshot_form() {
        let ov = shop();
        let d = SnapshotForm::defaults(&ov, NOW, "data");
        assert_eq!(d, SnapshotForm { claim: "data".into(), name: "data-20261209-1020".into() });
        assert_eq!(SnapshotForm::defaults(&ov, NOW, "nope").claim, "data", "the first bound claim");
        assert_eq!(SnapshotForm::defaults(&ov, NOW, "db").claim, "db");
        assert_eq!(SnapshotForm::defaults(&Overview::default(), NOW, ""), SnapshotForm::default());
        // A long claim is cut so the name fits 63.
        let mut long = shop();
        long.claims[0].name = format!("{}-x", "a".repeat(60));
        let n = SnapshotForm::defaults(&long, NOW, &long.claims[0].name.clone()).name;
        assert_eq!(n.len(), 63);
        assert!(n.ends_with("-20261209-1020"));
        let form =
            SnapshotForm::from_pairs(&pairs(&[("claim", " data "), ("name", "data-before-upgrade-2"), ("x", "y")]));
        assert_eq!(form, SnapshotForm { claim: "data".into(), name: "data-before-upgrade-2".into() });
        let objs = form.check(&ov, NOW).unwrap();
        assert_eq!(objs, vec![objects::volume_snapshot("c-shop", "data-before-upgrade-2", "data")]);

        let bad = |claim: &str, name: &str| SnapshotForm { claim: claim.into(), name: name.into() }.check(&ov, NOW);
        assert_eq!(fields(bad("nope", "ok")), vec!["claim"]);
        assert_eq!(fields(bad("data", "")), vec!["name"]);
        assert_eq!(fields(bad("data", "Data")), vec!["name"]);
        assert_eq!(fields(bad("data", &"a".repeat(64))), vec!["name"]);
        assert_eq!(fields(bad("data", "-a")), vec!["name"]);
        assert!(bad("data", &"a".repeat(63)).is_ok());
        assert_eq!(
            messages(bad("data", "data-before-upgrade")),
            vec!["A volume snapshot named data-before-upgrade exists already; choose another name."]
        );
        let mut pending = shop();
        pending.claims[0].phase = "Pending".into();
        let r = SnapshotForm { claim: "data".into(), name: "n".into() }.check(&pending, NOW);
        assert_eq!(messages(r), vec!["The claim data is not bound to a volume yet."]);
        assert_eq!(SnapshotForm::defaults(&pending, NOW, "data").claim, "db");

        // The quota's count: full is refused.
        let mut full = shop();
        full.quota.as_mut().unwrap().used.insert(SNAPSHOT_QUOTA_KEY.into(), "10".into());
        let r = SnapshotForm { claim: "data".into(), name: "n".into() }.check(&full, NOW);
        assert_eq!(
            messages(r),
            vec!["This namespace has 10 of 10 snapshots; delete one first with kubectl or Headlamp."]
        );
        // Without a used value the listed snapshots count.
        let mut counted = shop();
        let q = counted.quota.as_mut().unwrap();
        q.used.remove(SNAPSHOT_QUOTA_KEY);
        q.hard.insert(SNAPSHOT_QUOTA_KEY.into(), "1".into());
        assert_eq!(fields(SnapshotForm { claim: "data".into(), name: "n".into() }.check(&counted, NOW)), vec![FORM]);
        // An unparsable or absent key: no local check.
        let mut odd = shop();
        odd.quota.as_mut().unwrap().hard.insert(SNAPSHOT_QUOTA_KEY.into(), "ten".into());
        assert!(SnapshotForm { claim: "data".into(), name: "n".into() }.check(&odd, NOW).is_ok());
        odd.quota = None;
        assert!(SnapshotForm { claim: "data".into(), name: "n".into() }.check(&odd, NOW).is_ok());
    }

    #[test]
    fn restore_claim_form() {
        let ov = shop();
        let d = RestoreClaimForm::defaults(&ov, NOW, "data-before-upgrade");
        assert_eq!(
            d,
            RestoreClaimForm {
                snapshot: "data-before-upgrade".into(),
                name: "data-restored".into(),
                storage_class: "longhorn".into(),
                size_gi: "10".into()
            }
        );
        // E7 for the canonical inputs.
        assert_eq!(
            d.check(&ov, NOW).unwrap(),
            vec![objects::restored_claim(
                "c-shop",
                "data-restored",
                "data-before-upgrade",
                "longhorn",
                &["ReadWriteOnce".to_string()],
                10
            )]
        );
        // Taken names move on: -2, -3.
        let mut taken = shop();
        for n in ["data-restored", "data-restored-2"] {
            taken.claims.push(ClaimRow { name: n.into(), phase: "Bound".into(), ..Default::default() });
        }
        assert_eq!(RestoreClaimForm::defaults(&taken, NOW, "").name, "data-restored-3");
        // A restore size not in whole GiB rounds up; a source class the
        // restore may not take falls back to longhorn.
        let mut odd = shop();
        odd.snapshots[0].restore_size = "1288490188".into();
        odd.claims[0].storage_class = "standard".into();
        let d = RestoreClaimForm::defaults(&odd, NOW, "");
        assert_eq!((d.size_gi.as_str(), d.storage_class.as_str()), ("2", "longhorn"));
        // Not ready, or none: an empty form.
        let mut none = shop();
        none.snapshots[0].ready = false;
        assert_eq!(RestoreClaimForm::defaults(&none, NOW, "data-before-upgrade"), RestoreClaimForm::default());
        let r = RestoreClaimForm::defaults(&ov, NOW, "").check(&none, NOW);
        assert_eq!(fields(r), vec!["snapshot"]);
        // A virtual machine's disk (Block, or the class longhorn-migratable)
        // is never restored here: not offered, refused if sent.
        for (mode, class) in [("Block", "longhorn"), ("Filesystem", "longhorn-migratable")] {
            let mut vm = shop();
            vm.claims[0].volume_mode = mode.into();
            vm.claims[0].storage_class = class.into();
            assert!(!restorable(&vm, &vm.snapshots[0]), "{mode} {class}");
            assert_eq!(RestoreClaimForm::defaults(&vm, NOW, "data-before-upgrade"), RestoreClaimForm::default());
            let r = RestoreClaimForm::defaults(&ov, NOW, "").check(&vm, NOW);
            assert_eq!(messages(r), vec![VM_DISK_RESTORE.to_string()], "{mode} {class}");
        }
        let mut gone = shop();
        gone.claims[0].volume_mode = "Block".into();
        gone.claims[0].name = "renamed".into();
        assert!(restorable(&gone, &gone.snapshots[0]), "a snapshot whose claim is gone cannot tell");

        let form = |name: &str, class: &str, size: &str| RestoreClaimForm {
            snapshot: "data-before-upgrade".into(),
            name: name.into(),
            storage_class: class.into(),
            size_gi: size.into(),
        };
        assert!(form("copy", "longhorn-nobackup", "12").check(&ov, NOW).is_ok());
        assert_eq!(fields(form("data", "longhorn", "10").check(&ov, NOW)), vec!["name"]);
        assert_eq!(fields(form("copy", "longhorn-migratable", "10").check(&ov, NOW)), vec!["storage_class"]);
        assert_eq!(fields(form("copy", "standard", "10").check(&ov, NOW)), vec!["storage_class"]);
        assert_eq!(
            messages(form("copy", "longhorn", "9").check(&ov, NOW)),
            vec!["The snapshot holds 10Gi; the new claim needs at least 10 GiB."]
        );
        for size in ["0", "-1", "ten", "", "1.5", "16385"] {
            assert_eq!(fields(form("copy", "longhorn", size).check(&ov, NOW)), vec!["size"], "{size}");
        }
        // 50Gi hard, 14Gi used: 36Gi left.
        assert!(form("copy", "longhorn", "36").check(&ov, NOW).is_ok());
        assert_eq!(
            messages(form("copy", "longhorn", "37").check(&ov, NOW)),
            vec![
                "This needs 37 GiB of requests.storage; the namespace's quota has 36 GiB left. Free some first, or ask \
                 the operator for a larger quota."
            ]
        );
        // The source claim's access modes travel; without them, ReadWriteOnce.
        let mut rwx = shop();
        rwx.claims[0].access_modes = vec!["ReadWriteMany".into()];
        let o = &form("copy", "longhorn", "10").check(&rwx, NOW).unwrap()[0];
        assert_eq!(o["spec"]["accessModes"], json!(["ReadWriteMany"]));
        let mut gone = shop();
        gone.claims.remove(0);
        let o = &form("copy", "longhorn", "10").check(&gone, NOW).unwrap()[0];
        assert_eq!(o["spec"]["accessModes"], json!(["ReadWriteOnce"]));
    }

    #[test]
    fn database_form() {
        let ov = shop();
        let d = DatabaseForm::defaults(&ov, NOW, "");
        assert_eq!(
            d,
            DatabaseForm { name: "".into(), instances: "2".into(), size_gi: "4".into(), retention_days: "7".into() }
        );
        let form = DatabaseForm::from_pairs(&pairs(&[
            ("name", "web-db"),
            ("instances", "2"),
            ("size", "4"),
            ("retention", "9"),
        ]));
        assert_eq!(form.retention_days, "9");
        // The store exists: no ObjectStore, the store's retention holds.
        assert_eq!(
            form.check(&ov, NOW).unwrap(),
            vec![objects::database("c-shop", "web-db", 2, 4), objects::daily_backup("c-shop", "web-db")]
        );
        // The first database of a namespace brings the store (E2, E3, E4
        // for the canonical inputs).
        let mut first = shop();
        first.stores.clear();
        first.databases.clear();
        first.archives.clear();
        let shop_db = DatabaseForm {
            name: "shop-db".into(),
            instances: "2".into(),
            size_gi: "4".into(),
            retention_days: "7".into(),
        };
        assert_eq!(
            shop_db.check(&first, NOW).unwrap(),
            vec![
                objects::object_store("c-shop", 7),
                objects::database("c-shop", "shop-db", 2, 4),
                objects::daily_backup("c-shop", "shop-db")
            ]
        );
        // A running database archiving under another server name holds
        // that name in its store, base backup or not.
        let mut g2 = shop();
        g2.databases[0].server = "shop-db-g2".into();
        let f = DatabaseForm { name: "shop-db-g2".into(), ..shop_db.clone() };
        assert_eq!(
            messages(f.check(&g2, NOW)),
            vec![
                "The database shop-db archives into db-backup as shop-db-g2: a new database of that name would not \
                 archive. Choose another name."
            ]
        );
        for r in ["0", "31", "", "7d", "-1"] {
            let f = DatabaseForm { retention_days: r.into(), ..shop_db.clone() };
            assert_eq!(fields(f.check(&first, NOW)), vec!["retention"], "{r:?}");
        }
        for r in ["1", "30"] {
            assert!(DatabaseForm { retention_days: r.into(), ..shop_db.clone() }.check(&first, NOW).is_ok());
        }
        // With the store in place retention is not read at all.
        assert!(DatabaseForm { retention_days: "99".into(), ..form.clone() }.check(&ov, NOW).is_ok());

        let named = |n: &str| DatabaseForm { name: n.into(), ..form.clone() }.check(&ov, NOW);
        assert!(named(&format!("a{}", "b".repeat(39))).is_ok());
        for bad in ["", "1db", "Db", "db-", "a_b", &format!("a{}", "b".repeat(40))] {
            assert_eq!(fields(named(bad)), vec!["name"], "{bad:?}");
        }
        assert_eq!(messages(named("shop-db")), vec!["A database named shop-db exists already; choose another name."]);
        // A deleted database's archive keeps its name.
        assert_eq!(
            messages(named("old-db")),
            vec![
                "The archive db-backup already holds a database named old-db, a deleted one's: a new database of that \
                 name would not archive. Choose another name."
            ]
        );
        for i in ["0", "4", "two", ""] {
            assert_eq!(fields(DatabaseForm { instances: i.into(), ..form.clone() }.check(&ov, NOW)), vec!["instances"]);
        }
        for i in ["1", "3"] {
            assert!(DatabaseForm { instances: i.into(), ..form.clone() }.check(&ov, NOW).is_ok());
        }
        assert_eq!(fields(DatabaseForm { size_gi: "0".into(), ..form.clone() }.check(&ov, NOW)), vec!["size"]);
        // Quota: 3 x 12Gi is 36Gi, all that is left; 3 x 13Gi is not.
        assert!(DatabaseForm { instances: "3".into(), size_gi: "12".into(), ..form.clone() }.check(&ov, NOW).is_ok());
        let r = DatabaseForm { instances: "3".into(), size_gi: "13".into(), ..form.clone() }.check(&ov, NOW);
        assert_eq!(fields(r), vec![FORM]);
        // CPU: 2 - 0.22 = 1780m left; 3 x 110m fits, a tighter quota not.
        let mut tight = shop();
        tight.quota.as_mut().unwrap().hard.insert("requests.cpu".into(), "500m".into());
        let r = DatabaseForm { instances: "3".into(), ..form.clone() }.check(&tight, NOW);
        assert_eq!(
            messages(r),
            vec![
                "This needs 330m of requests.cpu; the namespace's quota has 280m left. Free some first, or ask the operator for a larger quota."
            ]
        );
        let mut mem = shop();
        mem.quota.as_mut().unwrap().hard.insert("limits.memory".into(), "2Gi".into());
        let r = DatabaseForm { instances: "1".into(), ..form.clone() }.check(&mem, NOW);
        assert_eq!(
            messages(r),
            vec![
                "This needs 768 MiB of limits.memory; the namespace's quota has 512 MiB left. Free some first, or ask the operator for a larger quota."
            ]
        );
        // Without the Secret: objects to show, nothing to send.
        let mut keyless = shop();
        keyless.key_present = Some(false);
        assert!(form.check(&keyless, NOW).is_ok());
        assert!(!DatabaseForm::apply_allowed(&keyless));
        keyless.key_present = None;
        assert!(!DatabaseForm::apply_allowed(&keyless));
        assert!(DatabaseForm::apply_allowed(&ov));
    }

    /// The default restore of the deleted database's archive old-db.
    fn old_form_default(ov: &Overview) -> Vec<Value> {
        PitrForm::defaults(ov, NOW, "db-backup/old-db").check(ov, NOW).unwrap()
    }

    #[test]
    fn pitr_form() {
        let ov = shop();
        let d = PitrForm::defaults(&ov, NOW, "db-backup/shop-db");
        assert_eq!(
            d,
            PitrForm {
                source: "db-backup/shop-db".into(),
                name: "shop-db-pitr".into(),
                target_time: "2026-12-09T10:13:00".into(),
                instances: "1".into(),
                size_gi: "4".into(),
                daily_backup: false,
            }
        );
        // E5 for the canonical inputs.
        assert_eq!(
            d.check(&ov, NOW).unwrap(),
            vec![objects::pitr_database(
                "c-shop",
                "shop-db-pitr",
                "db-backup",
                "shop-db",
                "2026-12-09T10:13:00Z",
                1,
                4,
                &Image::Default
            )]
        );
        // A deleted database's archive: the default time is kept inside its
        // window; the first usable archive without a hint.
        let old = PitrForm::defaults(&ov, NOW, "db-backup/old-db");
        assert_eq!((old.name.as_str(), old.target_time.as_str()), ("old-db-pitr", "2026-12-01T00:31:00"));
        assert!(old.check(&ov, NOW).is_ok());
        assert_eq!(PitrForm::defaults(&ov, NOW, "nope").source, "db-backup/old-db");
        // Taken names move on, by a Cluster or an archive key.
        let mut taken = shop();
        taken.databases.push(DatabaseRow { name: "shop-db-pitr".into(), ..Default::default() });
        taken.archives.push(ArchiveRow {
            store: "db-backup".into(),
            server: "shop-db-pitr-2".into(),
            ..Default::default()
        });
        assert_eq!(PitrForm::defaults(&taken, NOW, "db-backup/shop-db").name, "shop-db-pitr-3");
        // A long server name is cut to fit 40.
        let mut long = shop();
        long.archives[1].server = "a".repeat(40);
        let n = PitrForm::defaults(&long, NOW, &format!("db-backup/{}", "a".repeat(40))).name;
        assert_eq!(n, format!("{}-pitr", "a".repeat(35)));

        let form = |t: &str| PitrForm { target_time: t.into(), ..d.clone() };
        assert!(form("2026-12-09T10:13").check(&ov, NOW).is_ok(), "datetime-local without seconds");
        assert!(form("2026-12-09T10:13:00Z").check(&ov, NOW).is_ok(), "the open window's end");
        // An open window ends ARCHIVE_LAG before now: the last minutes'
        // WAL may not be archived yet, and recovery would stop short.
        assert_eq!(ARCHIVE_LAG, 420);
        let lag = vec![
            "The archive reaches only to about 2026-12-09T10:13:00 (UTC): PostgreSQL archives its WAL at the latest \
             every 5 minutes, and the upload takes a little more. Choose an earlier time, or wait a few minutes."
                .to_string(),
        ];
        for recent in ["2026-12-09T10:13:01", "2026-12-09T10:15:00", "2026-12-09T10:20:00"] {
            assert_eq!(messages(form(recent).check(&ov, NOW)), lag, "{recent}");
        }
        assert_eq!(messages(form("2026-12-09T10:20:01").check(&ov, NOW)), vec!["The time is in the future."]);
        assert_eq!(
            messages(form("2026-12-02T00:30:59").check(&ov, NOW)),
            vec![
                "Choose a time between 2026-12-02T00:31:00 and 2026-12-09T10:13:00 (UTC): the archive holds nothing \
                 to restore outside it."
            ]
        );
        assert!(form("2026-12-02T00:31:00").check(&ov, NOW).is_ok());
        for bad in ["", "yesterday", "2026-12-09", "09.12.2026 10:15"] {
            assert_eq!(fields(form(bad).check(&ov, NOW)), vec!["target_time"], "{bad:?}");
        }
        // A stopped archive ends where archiving stopped.
        let old_form = |t: &str| PitrForm {
            source: "db-backup/old-db".into(),
            name: "x".into(),
            target_time: t.into(),
            ..d.clone()
        };
        assert_eq!(fields(old_form("2026-12-01T00:31:01").check(&ov, NOW)), vec!["target_time"]);
        assert!(old_form("2026-12-01T00:31:00").check(&ov, NOW).is_ok());

        // The source database's PostgreSQL goes with it; a deleted
        // database's archive has none to tell.
        let mut pinned = shop();
        pinned.databases[0].image = Image::Name("ghcr.io/cloudnative-pg/postgresql:16.11".into());
        let out = d.check(&pinned, NOW).unwrap();
        assert_eq!(out[0]["spec"]["imageName"], "ghcr.io/cloudnative-pg/postgresql:16.11");
        let catalog = json!({"apiGroup": "postgresql.cnpg.io", "kind": "ImageCatalog", "name": "pg", "major": 17});
        pinned.databases[0].image = Image::Catalog(catalog.clone());
        let out = d.check(&pinned, NOW).unwrap();
        assert_eq!((&out[0]["spec"]["imageCatalogRef"], out[0]["spec"].get("imageName")), (&catalog, None));
        let out = old_form_default(&pinned);
        assert!(out[0]["spec"].get("imageName").is_none() && out[0]["spec"].get("imageCatalogRef").is_none());

        let src = |s: &str| PitrForm { source: s.into(), ..d.clone() }.check(&ov, NOW);
        assert_eq!(fields(src("db-backup/none")), vec!["source"]);
        assert_eq!(fields(src("shop-db")), vec!["source"]);
        let mut windowless = shop();
        windowless.archives[1].window = None;
        assert_eq!(fields(d.check(&windowless, NOW)), vec!["source"]);
        assert_eq!(PitrForm::defaults(&windowless, NOW, "db-backup/shop-db").source, "db-backup/old-db");

        assert_eq!(fields(PitrForm { name: "shop-db".into(), ..d.clone() }.check(&ov, NOW)), vec!["name"]);
        assert_eq!(fields(PitrForm { name: "old-db".into(), ..d.clone() }.check(&ov, NOW)), vec!["name"]);
        assert_eq!(fields(PitrForm { instances: "5".into(), ..d.clone() }.check(&ov, NOW)), vec!["instances"]);
        assert_eq!(fields(PitrForm { size_gi: "x".into(), ..d.clone() }.check(&ov, NOW)), vec!["size"]);
        assert_eq!(fields(PitrForm { size_gi: "37".into(), ..d.clone() }.check(&ov, NOW)), vec![FORM]);
        // Two instances: no enablePDB; the daily backup when ticked.
        let two = PitrForm { instances: "2".into(), daily_backup: true, ..d.clone() }.check(&ov, NOW).unwrap();
        assert_eq!(two.len(), 2);
        assert!(two[0]["spec"].get("enablePDB").is_none());
        assert_eq!(two[1], objects::daily_backup("c-shop", "shop-db-pitr"));
        let f = PitrForm::from_pairs(&pairs(&[
            ("source", "db-backup/shop-db"),
            ("name", "x"),
            ("target_time", "2026-12-09T10:15"),
            ("instances", "1"),
            ("size", "4"),
            ("daily_backup", "on"),
        ]));
        assert!(f.daily_backup && f.size_gi == "4" && f.target_time == "2026-12-09T10:15");
        assert!(!PitrForm::from_pairs(&pairs(&[("daily_backup", "")])).daily_backup);
        assert!(!PitrForm::from_pairs(&[]).daily_backup);
        // No archive at all: a form without a source.
        let empty = PitrForm::defaults(&Overview::default(), NOW, "");
        assert_eq!((empty.source.as_str(), empty.instances.as_str()), ("", "1"));
    }

    #[test]
    fn targets_and_names() {
        assert_eq!(parse_target("2026-12-09T10:15"), Some(NOW - 300));
        assert_eq!(parse_target(" 2026-12-09T10:15:00 "), Some(NOW - 300));
        assert_eq!(parse_target("2026-12-09T11:15:00+01:00"), Some(NOW - 300));
        assert_eq!(datetime_local(NOW), "2026-12-09T10:20:00");
        assert_eq!(free_name("a", "", 63, |n| n == "a"), "a-2");
        assert_eq!(free_name("data", "-restored", 63, |n| n == "data-restored"), "data-restored-2");
        assert_eq!(free_name("abcdef", "-x", 6, |n| n == "abcd-x"), "ab-x-2");
        assert_eq!(cut("ab-cd", 3), "ab");
        assert!(database_name_ok("a") && database_name_ok("a1") && !database_name_ok("a-"));
    }
}
