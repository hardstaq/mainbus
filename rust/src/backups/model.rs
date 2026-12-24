//! What a backups page shows of a customer namespace, read with the
//! person's token, and applying the objects a
//! form built.
//!
//! The overview never fails as a whole: each section that cannot be read
//! says why in `errors` (403: the account may not read it), and a 401 sets
//! `unauthorized` (the API server did not accept the token). Longhorn's
//! objects, read with the UI's ServiceAccount, only ever add facts to a
//! claim the person's token listed, and only when the Longhorn Volume names
//! this very namespace and claim.

use super::api::{Api, ApiError, Cred, collection_path, object_path};
use super::{
    CUSTOMER_LAYER_SELECTOR, KEY_SECRET, LONGHORN_GROUP_LABEL, LONGHORN_NAMESPACE, NIGHTLY_FALLBACK_LABEL,
    NIGHTLY_LABEL, PLUGIN, QUOTA_NAME, SNAPSHOT_QUOTA_KEY,
};
use crate::clock::parse_rfc3339;
use serde_json::Value;
use std::collections::BTreeMap;
use std::time::Instant;

/// The person's customer namespaces: those the API lists to them with the
/// customer layer's label whose name is a customer name. Whether the person
/// may manage backups in each is `permissions`.
pub fn customer_namespaces(api: &Api, c: &Cred, deadline: Instant) -> Result<Vec<String>, ApiError> {
    let items = api.list(c, "/api/v1/namespaces", CUSTOMER_LAYER_SELECTOR, deadline)?;
    let mut names: Vec<String> = items
        .iter()
        .filter_map(|v| v["metadata"]["name"].as_str())
        .filter(|n| n.strip_prefix("c-").is_some_and(|rest| crate::customer::namespace_name(rest).as_deref() == Ok(n)))
        .map(String::from)
        .collect();
    names.sort();
    names.dedup();
    Ok(names)
}

/// What the person may create in a namespace, as the API server answers
/// SelfSubjectAccessReviews: the forms shown, each by its own right.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Permissions {
    /// create volumesnapshots.snapshot.storage.k8s.io
    pub snapshot: bool,
    /// create persistentvolumeclaims
    pub restore_claim: bool,
    /// create clusters and scheduledbackups.postgresql.cnpg.io
    pub create_database: bool,
    /// create objectstores.barmancloud.cnpg.io
    pub create_store: bool,
    /// create clusters.postgresql.cnpg.io
    pub restore_database: bool,
}

impl Permissions {
    /// The namespace's gate: the rights ADR-0045 aggregates into admin and edit,
    /// creating VolumeSnapshots or CloudNativePG Clusters.
    pub fn any(&self) -> bool {
        self.snapshot || self.restore_database
    }
}

/// Five reviews; the first error stops.
pub fn permissions(api: &Api, c: &Cred, ns: &str, deadline: Instant) -> Result<Permissions, ApiError> {
    let may = |group: &str, resource: &str| api.can_i(c, ns, "create", group, resource, deadline);
    let snapshot = may("snapshot.storage.k8s.io", "volumesnapshots")?;
    let restore_claim = may("", "persistentvolumeclaims")?;
    let clusters = may("postgresql.cnpg.io", "clusters")?;
    let scheduled = may("postgresql.cnpg.io", "scheduledbackups")?;
    let create_store = may("barmancloud.cnpg.io", "objectstores")?;
    Ok(Permissions {
        snapshot,
        restore_claim,
        create_database: clusters && scheduled,
        create_store,
        restore_database: clusters,
    })
}

/// A backups page's facts about one namespace.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Overview {
    pub namespace: String,
    pub may: Permissions,
    pub claims: Vec<ClaimRow>,
    pub snapshots: Vec<SnapshotRow>,
    pub databases: Vec<DatabaseRow>,
    /// Every (ObjectStore, server) of the namespace's archives, a deleted
    /// database's included: the sources of a point in time restore.
    pub archives: Vec<ArchiveRow>,
    pub stores: Vec<StoreRow>,
    /// customer-quota's hard and used values (None: no quota, or unread).
    pub quota: Option<Quota>,
    /// Whether the Secret db-backup exists (None: unread).
    pub key_present: Option<bool>,
    /// Whether Longhorn's objects could be read.
    pub nightly: NightlyState,
    /// The API server did not accept the person's token.
    pub unauthorized: bool,
    /// One sentence per section that could not be read.
    pub errors: Vec<String>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct ClaimRow {
    pub name: String,
    /// The bound capacity, else the requested size.
    pub size: String,
    pub storage_class: String,
    pub access_modes: Vec<String>,
    /// spec.volumeMode: Filesystem (also when unset) or Block (a virtual
    /// machine's disk).
    pub volume_mode: String,
    /// Pending, Bound, Lost.
    pub phase: String,
    /// The PersistentVolume, which Longhorn names its volume after.
    pub volume: String,
    /// Whether its volume is in Longhorn's nightly group "backup": from the
    /// Longhorn Volume when read, else from the class (None: a class the
    /// platform does not know).
    pub nightly_group: Option<bool>,
    /// The latest completed nightly backup (daily or weekly).
    pub last_nightly: Option<BackupFact>,
    /// The Volume's lastBackupAt: a backup of any kind, a snapshot's too.
    pub last_any_at: Option<i64>,
}

impl ClaimRow {
    /// A block volume, or one of the class for virtual machines' disks
    /// (longhorn-migratable, ReadWriteMany Block, platform/vms): a claim
    /// restored from its snapshot as the forms make one (a file system on
    /// longhorn) would stay Pending, so the forms leave it to KubeVirt.
    pub fn vm_disk(&self) -> bool {
        self.volume_mode == "Block" || self.storage_class == "longhorn-migratable"
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct BackupFact {
    pub at: i64,
    pub size_bytes: Option<u128>,
    pub name: String,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct SnapshotRow {
    pub name: String,
    pub source_claim: String,
    pub class: String,
    pub ready: bool,
    pub restore_size: String,
    pub created_at: Option<i64>,
    /// status.error.message, verbatim.
    pub error: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct DatabaseRow {
    pub name: String,
    pub instances: u32,
    pub ready_instances: u32,
    /// CloudNativePG's phase: "Cluster in healthy state" when all is well.
    pub phase: String,
    /// The archiving plugin's barmanObjectName and serverName (default the
    /// Cluster's name); empty store: the Cluster does not archive.
    pub store: String,
    pub server: String,
    /// The condition ContinuousArchiving.
    pub archiving: Option<Condition>,
    /// The latest base backup: the latest completed one, or a failed or a
    /// running one that is newer.
    pub last_base_backup: Option<BaseBackup>,
    /// Its ScheduledBackups.
    pub schedules: Vec<String>,
    pub size: String,
    pub storage_class: String,
    /// Where a point in time restore can go; None: no point yet.
    pub window: Option<Window>,
    /// The PostgreSQL it runs, which a database recovered from its archive
    /// must run too (a data directory opens only with its own major
    /// version).
    pub image: Image,
}

/// A Cluster's PostgreSQL image: spec.imageCatalogRef as it is, else
/// spec.imageName, else the image it runs (status.image).
#[derive(Clone, Debug, Default, PartialEq)]
pub enum Image {
    /// None of them: CloudNativePG's default.
    #[default]
    Default,
    Name(String),
    Catalog(Value),
}

impl Image {
    fn of(c: &Value) -> Image {
        let catalog = &c["spec"]["imageCatalogRef"];
        if catalog.is_object() {
            return Image::Catalog(catalog.clone());
        }
        let name = text(c, &["spec", "imageName"]);
        let name = if name.is_empty() { text(c, &["status", "image"]) } else { name };
        if name.is_empty() { Image::Default } else { Image::Name(name) }
    }

    /// In words, for a page.
    pub fn describe(&self) -> String {
        match self {
            Image::Default => "CloudNativePG's default PostgreSQL".to_string(),
            Image::Name(n) => format!("the image {n}"),
            Image::Catalog(c) => format!(
                "major version {} of the image catalog {}",
                c["major"].as_u64().map(|m| m.to_string()).unwrap_or_else(|| "?".to_string()),
                c["name"].as_str().unwrap_or("?")
            ),
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Condition {
    /// True, False or Unknown.
    pub status: String,
    pub reason: String,
    pub message: String,
    /// lastTransitionTime.
    pub since: Option<i64>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct BaseBackup {
    pub name: String,
    /// CloudNativePG's phase: completed, failed, running and so on.
    pub phase: String,
    pub started_at: Option<i64>,
    pub stopped_at: Option<i64>,
}

/// How far the archive lags behind its database, in seconds: PostgreSQL
/// switches to a new WAL segment, and so archives what it wrote, at the
/// latest every archive_timeout (300 s, CloudNativePG's default, which the
/// databases the forms make keep), and the upload takes a while more (120 s
/// allowed). A target later than that may lie in WAL not archived yet,
/// where recovery ends before reaching it and the new database never
/// starts. Nothing reports the last archived segment's time, so the
/// window's end is held back by this much.
pub const ARCHIVE_LAG: i64 = 420;

/// The times a point in time restore can target.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Window {
    /// The archive's firstRecoverabilityPoint.
    pub first: i64,
    /// Archiving works: the window moves on with the clock, ARCHIVE_LAG
    /// behind it.
    pub until_now: bool,
    /// Otherwise its end, about: ARCHIVE_LAG before archiving stopped, or
    /// for an archive without a running database its last base backup.
    pub until: Option<i64>,
}

impl Window {
    /// The last time inside the window (ARCHIVE_LAG before now while it is
    /// open), never before its first point.
    pub fn end(&self, now: i64) -> i64 {
        let end = if self.until_now { now - ARCHIVE_LAG } else { self.until.unwrap_or(self.first) };
        end.max(self.first)
    }

    pub fn contains(&self, t: i64, now: i64) -> bool {
        t >= self.first && t <= self.end(now)
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct ArchiveRow {
    pub store: String,
    pub server: String,
    /// A Cluster of the namespace archives as this server into this store.
    pub running: bool,
    pub window: Option<Window>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoreRow {
    pub name: String,
    pub endpoint: String,
    pub destination: String,
    pub retention: String,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Quota {
    pub hard: BTreeMap<String, String>,
    pub used: BTreeMap<String, String>,
}

/// The quota keys the forms check.
pub const QUOTA_KEYS: [&str; 5] =
    ["requests.storage", "requests.cpu", "requests.memory", "limits.memory", SNAPSHOT_QUOTA_KEY];

#[derive(Clone, Debug, Default, PartialEq)]
pub enum NightlyState {
    /// Longhorn's Volumes were read with the UI's ServiceAccount.
    Read,
    /// The ServiceAccount may not read them (no such Role), or the UI
    /// has none: the nightly group comes from the class.
    #[default]
    NotAllowed,
    Failed(String),
}

/// CloudNativePG's phase of a Cluster with nothing to wait for.
pub const HEALTHY: &str = "Cluster in healthy state";

impl Overview {
    /// Something is still moving: a snapshot neither ready nor failed, a
    /// claim not bound yet, a Cluster not healthy, a base backup running.
    /// The overview then reloads itself.
    pub fn pending(&self) -> bool {
        self.snapshots.iter().any(|s| !s.ready && s.error.is_none())
            || self.claims.iter().any(|c| c.phase == "Pending")
            || self
                .databases
                .iter()
                .any(|d| d.phase != HEALTHY || d.last_base_backup.as_ref().is_some_and(|b| running_phase(&b.phase)))
    }
}

/// A CNPG Backup's phase that is neither done nor failed.
fn running_phase(phase: &str) -> bool {
    !matches!(phase, "completed" | "failed" | "walArchivingFailing")
}

fn text(v: &Value, path: &[&str]) -> String {
    let mut cur = v;
    for k in path {
        cur = &cur[*k];
    }
    cur.as_str().unwrap_or("").to_string()
}

fn time(v: &Value, path: &[&str]) -> Option<i64> {
    parse_rfc3339(&text(v, path))
}

fn count(v: &Value) -> u32 {
    v.as_u64().map(|n| n.min(u32::MAX as u64) as u32).unwrap_or(0)
}

fn strings(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().filter_map(|s| s.as_str()).map(String::from).collect()).unwrap_or_default()
}

/// Reads one section: Some on success; otherwise the reason goes into the
/// overview, in the person's words.
fn read<T>(ov: &mut Overview, what: &str, r: Result<T, ApiError>) -> Option<T> {
    match r {
        Ok(v) => Some(v),
        Err(e) if e.status == 401 => {
            ov.unauthorized = true;
            None
        }
        Err(e) if e.status == 403 => {
            ov.errors.push(format!("Your account may not read {what} in {}.", ov.namespace));
            None
        }
        Err(e) if e.status == 404 => {
            ov.errors.push(format!("This cluster has no {what} (the kind is not installed)."));
            None
        }
        Err(e) => {
            ov.errors.push(format!("Could not read {what} in {}: {e}", ov.namespace));
            None
        }
    }
}

/// The namespace's overview. sa: the UI's ServiceAccount, for Longhorn in
/// longhorn-system only. Nothing read depends on the time yet: a window
/// still open says so (Window::until_now) and is measured where it is
/// shown or checked (Window::end), so the time is taken but not used.
pub fn overview(api: &Api, person: &Cred, sa: Option<&Cred>, ns: &str, _now: i64, deadline: Instant) -> Overview {
    let mut ov = Overview { namespace: ns.to_string(), ..Default::default() };
    // Nothing is asked about a name that is no namespace's.
    if collection_path("v1", "Secret", ns).is_none() {
        ov.errors.push(format!("{ns:?} is not a namespace name."));
        return ov;
    }
    let path = |v: &str, k: &str| collection_path(v, k, ns).unwrap_or_default();
    let r = permissions(api, person, ns, deadline);
    if let Some(p) = read(&mut ov, "your permissions", r) {
        ov.may = p;
    }
    if ov.unauthorized {
        return ov;
    }
    let list = |v: &str, k: &str| api.list(person, &path(v, k), "", deadline);

    let r = list("v1", "PersistentVolumeClaim");
    let claims = read(&mut ov, "claims", r).unwrap_or_default();
    let r = list("snapshot.storage.k8s.io/v1", "VolumeSnapshot");
    let snapshots = read(&mut ov, "volume snapshots", r).unwrap_or_default();
    let r = list("postgresql.cnpg.io/v1", "Cluster");
    let clusters = read(&mut ov, "databases", r).unwrap_or_default();
    let r = list("postgresql.cnpg.io/v1", "Backup");
    let base_backups = read(&mut ov, "base backups", r).unwrap_or_default();
    let r = list("postgresql.cnpg.io/v1", "ScheduledBackup");
    let schedules = read(&mut ov, "scheduled backups", r).unwrap_or_default();
    let r = list("barmancloud.cnpg.io/v1", "ObjectStore");
    let stores = read(&mut ov, "object stores", r).unwrap_or_default();
    // No quota is no error: the section is simply not shown.
    match api.get(person, &object_path(&path("v1", "ResourceQuota"), QUOTA_NAME), deadline) {
        Ok(q) => ov.quota = Some(quota(&q)),
        Err(e) if e.status == 404 => {}
        Err(e) => {
            read::<()>(&mut ov, "the quota", Err(e));
        }
    }
    let r = api.exists(person, &object_path(&path("v1", "Secret"), KEY_SECRET), deadline);
    ov.key_present = read(&mut ov, "the Secret db-backup", r);

    let volumes = longhorn_volumes(api, sa, deadline, &mut ov.nightly);
    for c in &claims {
        let row = claim_row(api, sa, ns, c, volumes.as_deref(), deadline, &mut ov.nightly);
        ov.claims.push(row);
    }
    ov.snapshots = snapshots.iter().map(snapshot_row).collect();
    ov.stores = stores.iter().map(store_row).collect();
    ov.databases = clusters.iter().map(|c| database_row(c, &base_backups, &schedules, &stores)).collect();
    ov.archives = archives(&stores, &ov.databases);
    ov
}

/// Longhorn's Volumes, with the ServiceAccount only; None when they cannot
/// be read, the state saying why.
fn longhorn_volumes(api: &Api, sa: Option<&Cred>, deadline: Instant, state: &mut NightlyState) -> Option<Vec<Value>> {
    let Some(sa) = sa else {
        *state = NightlyState::NotAllowed;
        return None;
    };
    let path = collection_path("longhorn.io/v1beta2", "Volume", LONGHORN_NAMESPACE).unwrap_or_default();
    match api.list(sa, &path, "", deadline) {
        Ok(v) => {
            *state = NightlyState::Read;
            Some(v)
        }
        Err(e) if e.status == 403 => {
            *state = NightlyState::NotAllowed;
            None
        }
        Err(e) => {
            *state = NightlyState::Failed(format!("Could not read Longhorn's volumes: {e}"));
            None
        }
    }
}

fn claim_row(
    api: &Api,
    sa: Option<&Cred>,
    ns: &str,
    c: &Value,
    volumes: Option<&[Value]>,
    deadline: Instant,
    state: &mut NightlyState,
) -> ClaimRow {
    let name = text(c, &["metadata", "name"]);
    let mut size = text(c, &["status", "capacity", "storage"]);
    if size.is_empty() {
        size = text(c, &["spec", "resources", "requests", "storage"]);
    }
    let storage_class = text(c, &["spec", "storageClassName"]);
    let volume = text(c, &["spec", "volumeName"]);
    let mut row = ClaimRow {
        nightly_group: class_group(&storage_class),
        name,
        size,
        storage_class,
        access_modes: strings(&c["spec"]["accessModes"]),
        volume_mode: match text(c, &["spec", "volumeMode"]) {
            m if m.is_empty() => "Filesystem".to_string(),
            m => m,
        },
        phase: text(c, &["status", "phase"]),
        volume,
        ..Default::default()
    };
    // The Longhorn Volume of this claim: its name is the claim's volume AND
    // it says it serves this namespace's claim of this name. A claim may
    // name any volume in spec.volumeName; a name alone would show another
    // namespace's backups.
    let Some(v) = volumes.unwrap_or_default().iter().find(|v| {
        !row.volume.is_empty()
            && text(v, &["metadata", "name"]) == row.volume
            && text(v, &["status", "kubernetesStatus", "namespace"]) == ns
            && text(v, &["status", "kubernetesStatus", "pvcName"]) == row.name
    }) else {
        return row;
    };
    row.nightly_group = Some(text(v, &["metadata", "labels", LONGHORN_GROUP_LABEL]) == "enabled");
    row.last_any_at = time(v, &["status", "lastBackupAt"]);
    let Some(sa) = sa else {
        return row;
    };
    let path = collection_path("longhorn.io/v1beta2", "Backup", LONGHORN_NAMESPACE).unwrap_or_default();
    match api.list(sa, &path, &format!("backup-volume={}", row.volume), deadline) {
        Ok(backups) => row.last_nightly = last_nightly(&backups),
        Err(e) => {
            if *state == NightlyState::Read {
                *state = if e.status == 403 {
                    NightlyState::NotAllowed
                } else {
                    NightlyState::Failed(format!("Could not read Longhorn's backups: {e}"))
                };
            }
        }
    }
    row
}

/// The platform's classes (platform/longhorn/README.md, "Backups by class").
fn class_group(class: &str) -> Option<bool> {
    match class {
        "longhorn" => Some(true),
        "longhorn-nobackup" | "longhorn-migratable" => Some(false),
        _ => None,
    }
}

/// The latest completed backup the RecurringJobs made.
fn last_nightly(backups: &[Value]) -> Option<BackupFact> {
    backups
        .iter()
        .filter(|b| text(b, &["status", "state"]) == "Completed")
        .filter(|b| {
            let labels = &b["status"]["labels"];
            matches!(labels[NIGHTLY_LABEL].as_str(), Some("daily" | "weekly"))
                || labels.get(NIGHTLY_FALLBACK_LABEL).is_some()
        })
        .filter_map(|b| {
            Some(BackupFact {
                at: time(b, &["status", "backupCreatedAt"])?,
                size_bytes: text(b, &["status", "size"]).parse().ok(),
                name: text(b, &["metadata", "name"]),
            })
        })
        .max_by_key(|f| f.at)
}

fn snapshot_row(s: &Value) -> SnapshotRow {
    let error = s["status"]["error"]["message"].as_str().filter(|m| !m.is_empty()).map(String::from);
    SnapshotRow {
        name: text(s, &["metadata", "name"]),
        source_claim: text(s, &["spec", "source", "persistentVolumeClaimName"]),
        class: text(s, &["spec", "volumeSnapshotClassName"]),
        ready: s["status"]["readyToUse"].as_bool().unwrap_or(false),
        restore_size: text(s, &["status", "restoreSize"]),
        created_at: time(s, &["status", "creationTime"]).or_else(|| time(s, &["metadata", "creationTimestamp"])),
        error,
    }
}

fn store_row(s: &Value) -> StoreRow {
    StoreRow {
        name: text(s, &["metadata", "name"]),
        endpoint: text(s, &["spec", "configuration", "endpointURL"]),
        destination: text(s, &["spec", "configuration", "destinationPath"]),
        retention: text(s, &["spec", "retentionPolicy"]),
    }
}

fn quota(q: &Value) -> Quota {
    let pick = |m: &Value| -> BTreeMap<String, String> {
        QUOTA_KEYS.iter().filter_map(|k| Some((k.to_string(), m[*k].as_str()?.to_string()))).collect()
    };
    Quota { hard: pick(&q["status"]["hard"]), used: pick(&q["status"]["used"]) }
}

/// The recovery window entry of server in store, if the store reports one.
fn recovery_window<'a>(stores: &'a [Value], store: &str, server: &str) -> Option<&'a Value> {
    stores
        .iter()
        .find(|s| text(s, &["metadata", "name"]) == store)
        .and_then(|s| s["status"]["serverRecoveryWindow"].get(server))
}

fn database_row(c: &Value, base_backups: &[Value], schedules: &[Value], stores: &[Value]) -> DatabaseRow {
    let name = text(c, &["metadata", "name"]);
    let plugin = c["spec"]["plugins"]
        .as_array()
        .and_then(|ps| ps.iter().find(|p| p["name"] == PLUGIN && p["isWALArchiver"].as_bool() == Some(true)));
    let (store, server) = match plugin {
        Some(p) => {
            let server = p["parameters"]["serverName"].as_str().filter(|s| !s.is_empty()).unwrap_or(&name);
            (text(p, &["parameters", "barmanObjectName"]), server.to_string())
        }
        None => (String::new(), name.clone()),
    };
    let archiving = c["status"]["conditions"].as_array().and_then(|cs| {
        cs.iter().find(|x| x["type"] == "ContinuousArchiving").map(|x| Condition {
            status: text(x, &["status"]),
            reason: text(x, &["reason"]),
            message: text(x, &["message"]),
            since: time(x, &["lastTransitionTime"]),
        })
    });
    // While archiving works the window moves on with the clock; once it
    // stopped, about until it stopped. ARCHIVE_LAG short of either.
    let window =
        recovery_window(stores, &store, &server).and_then(|w| time(w, &["firstRecoverabilityPoint"])).map(|first| {
            match &archiving {
                Some(a) if a.status == "True" => Window { first, until_now: true, until: None },
                a => {
                    Window { first, until_now: false, until: a.as_ref().and_then(|a| a.since).map(|s| s - ARCHIVE_LAG) }
                }
            }
        });
    let mine: Vec<&Value> = base_backups.iter().filter(|b| text(b, &["spec", "cluster", "name"]) == name).collect();
    DatabaseRow {
        instances: count(&c["spec"]["instances"]),
        ready_instances: count(&c["status"]["readyInstances"]),
        phase: text(c, &["status", "phase"]),
        archiving,
        last_base_backup: last_base_backup(&mine),
        schedules: schedules
            .iter()
            .filter(|s| text(s, &["spec", "cluster", "name"]) == name)
            .map(|s| text(s, &["metadata", "name"]))
            .collect(),
        size: text(c, &["spec", "storage", "size"]),
        storage_class: text(c, &["spec", "storage", "storageClass"]),
        window,
        image: Image::of(c),
        store,
        server,
        name,
    }
}

/// The latest completed base backup by stoppedAt, unless a failure or a
/// backup still running is newer: what the person needs to know first.
fn last_base_backup(backups: &[&Value]) -> Option<BaseBackup> {
    let fact = |b: &Value| BaseBackup {
        name: text(b, &["metadata", "name"]),
        phase: text(b, &["status", "phase"]),
        started_at: time(b, &["status", "startedAt"]),
        stopped_at: time(b, &["status", "stoppedAt"]),
    };
    // A backup's time: when it stopped, else started, else was created.
    let when = |b: &Value| {
        time(b, &["status", "stoppedAt"])
            .or_else(|| time(b, &["status", "startedAt"]))
            .or_else(|| time(b, &["metadata", "creationTimestamp"]))
            .unwrap_or(0)
    };
    let latest = |pick: &dyn Fn(&str) -> bool| {
        backups.iter().filter(|b| pick(&text(b, &["status", "phase"]))).max_by_key(|b| when(b)).copied()
    };
    let completed = latest(&|p| p == "completed");
    let other = latest(&|p| p != "completed");
    match (completed, other) {
        (Some(c), Some(o)) if when(o) > when(c) => Some(fact(o)),
        (Some(c), _) => Some(fact(c)),
        (None, Some(o)) => Some(fact(o)),
        (None, None) => None,
    }
}

/// Every server of every ObjectStore's recovery windows.
fn archives(stores: &[Value], databases: &[DatabaseRow]) -> Vec<ArchiveRow> {
    let mut rows = Vec::new();
    for s in stores {
        let store = text(s, &["metadata", "name"]);
        let Some(windows) = s["status"]["serverRecoveryWindow"].as_object() else {
            continue;
        };
        for (server, w) in windows {
            let db = databases.iter().find(|d| d.store == store && &d.server == server);
            let window = match db {
                Some(d) => d.window,
                // No database archives there any more: recoverable at least
                // to its last base backup; the WAL after it is not known.
                None => time(w, &["firstRecoverabilityPoint"]).map(|first| Window {
                    first,
                    until_now: false,
                    until: time(w, &["lastSuccessfulBackupTime"]),
                }),
            };
            rows.push(ArchiveRow { store: store.clone(), server: server.clone(), running: db.is_some(), window });
        }
    }
    rows
}

/// What happened to one object of an apply.
#[derive(Clone, Debug, PartialEq)]
pub struct Outcome {
    pub kind: String,
    pub name: String,
    /// None: not sent, an earlier object was refused.
    pub result: Option<Result<(), ApiError>>,
}

/// Creates the objects in order with the person's token. A dry run sends
/// every one, so each gets the cluster's verdict; a real apply stops at the
/// first refusal and reports the rest as not sent.
pub fn apply(api: &Api, c: &Cred, objects: &[Value], dry_run: bool, deadline: Instant) -> Vec<Outcome> {
    let mut stopped = false;
    let mut out = Vec::new();
    for o in objects {
        let kind = text(o, &["kind"]);
        let name = text(o, &["metadata", "name"]);
        if stopped {
            out.push(Outcome { kind, name, result: None });
            continue;
        }
        let r = api.create(c, o, dry_run, deadline).map(|_| ());
        stopped = r.is_err() && !dry_run;
        out.push(Outcome { kind, name, result: Some(r) });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backups::objects;
    use crate::testing::kube_api::{FakeApi, NOW, PERSON, SA_TOKEN};
    use serde_json::json;
    use std::time::Duration;

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    fn t(s: &str) -> i64 {
        parse_rfc3339(s).unwrap()
    }

    fn shop(fake: &FakeApi) -> Overview {
        let file = fake.sa_token_file();
        overview(&fake.api(), &Cred::Person(PERSON), Some(&Cred::ServiceAccount(&file)), "c-shop", NOW, soon())
    }

    #[test]
    fn namespaces_of_the_person() {
        let fake = FakeApi::new();
        fake.seed_shop();
        // A labelled namespace whose name is no customer name is dropped.
        fake.put(
            "/api/v1/namespaces",
            json!({"metadata": {"name": "c-mainbus-x", "labels": {"mainbus.hardstaq.com/layer": "customer"}}}),
        );
        let names = customer_namespaces(&fake.api(), &Cred::Person(PERSON), soon()).unwrap();
        assert_eq!(names, vec!["c-other", "c-shop"]);
        let e = customer_namespaces(&fake.api(), &Cred::Person("nobody"), soon()).unwrap_err();
        assert_eq!(e.status, 401);
    }

    #[test]
    fn permissions_per_namespace() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        let shop = permissions(&api, &p, "c-shop", soon()).unwrap();
        assert_eq!(
            shop,
            Permissions {
                snapshot: true,
                restore_claim: true,
                create_database: true,
                create_store: true,
                restore_database: true
            }
        );
        assert!(shop.any());
        let other = permissions(&api, &p, "c-other", soon()).unwrap();
        assert_eq!(other, Permissions::default());
        assert!(!other.any());
        // Clusters without ScheduledBackups: restore, but no new database.
        fake.allow("dev-token", "c-shop", "create", "postgresql.cnpg.io", "clusters");
        fake.user("dev-token", "oidc:dev", &["oidc:customer-developers"]);
        let dev = permissions(&api, &Cred::Person("dev-token"), "c-shop", soon()).unwrap();
        assert!(dev.restore_database && !dev.create_database && !dev.snapshot && dev.any());
        let reviews = fake.requests().iter().filter(|s| s.path.ends_with("selfsubjectaccessreviews")).count();
        assert_eq!(reviews, 15);
    }

    #[test]
    fn overview_of_the_shop() {
        let fake = FakeApi::new();
        fake.seed_shop();
        fake.allow_longhorn_reader();
        let ov = shop(&fake);
        assert!(ov.errors.is_empty(), "{:?}", ov.errors);
        assert!(!ov.unauthorized);
        assert!(ov.may.any());
        assert_eq!(ov.nightly, NightlyState::Read);
        assert_eq!(ov.key_present, Some(true));

        let data = &ov.claims[0];
        assert_eq!(
            (data.name.as_str(), data.size.as_str(), data.storage_class.as_str(), data.phase.as_str()),
            ("data", "10Gi", "longhorn", "Bound")
        );
        assert_eq!(data.access_modes, vec!["ReadWriteOnce"]);
        assert_eq!(data.volume, "pvc-1");
        assert_eq!(data.nightly_group, Some(true));
        assert_eq!(
            data.last_nightly,
            Some(BackupFact {
                at: t("2026-12-09T02:03:00Z"),
                size_bytes: Some(1_288_490_188),
                name: "backup-a".into()
            })
        );
        assert_eq!(data.last_any_at, Some(t("2026-12-09T09:00:00Z")));
        let db = &ov.claims[1];
        assert_eq!((db.name.as_str(), db.nightly_group, db.last_nightly.as_ref()), ("db", Some(false), None));

        let snap = &ov.snapshots[0];
        assert_eq!(
            snap,
            &SnapshotRow {
                name: "data-before-upgrade".into(),
                source_claim: "data".into(),
                class: "longhorn-offsite".into(),
                ready: true,
                restore_size: "10Gi".into(),
                created_at: Some(t("2026-12-08T18:00:00Z")),
                error: None,
            }
        );

        let shop_db = &ov.databases[0];
        assert_eq!((shop_db.name.as_str(), shop_db.instances, shop_db.ready_instances), ("shop-db", 2, 2));
        assert_eq!((shop_db.store.as_str(), shop_db.server.as_str()), ("db-backup", "shop-db"));
        assert_eq!(shop_db.archiving.as_ref().unwrap().status, "True");
        assert_eq!(shop_db.schedules, vec!["shop-db-daily"]);
        assert_eq!((shop_db.size.as_str(), shop_db.storage_class.as_str()), ("4Gi", "longhorn-nobackup"));
        let last = shop_db.last_base_backup.as_ref().unwrap();
        assert_eq!((last.name.as_str(), last.phase.as_str()), ("shop-db-daily-20261209003000", "completed"));
        assert_eq!(last.stopped_at, Some(t("2026-12-09T00:31:00Z")));
        let w = shop_db.window.unwrap();
        assert_eq!(w, Window { first: t("2026-12-02T00:31:00Z"), until_now: true, until: None });
        // Open: it ends ARCHIVE_LAG before now, where the archive surely is.
        assert_eq!(w.end(NOW), NOW - ARCHIVE_LAG);
        assert!(w.contains(NOW - ARCHIVE_LAG, NOW) && !w.contains(NOW - ARCHIVE_LAG + 1, NOW));
        assert!(!w.contains(NOW - 300, NOW) && !w.contains(NOW, NOW) && !w.contains(w.first - 1, NOW));
        // Never before its first point, however young.
        let young = Window { first: NOW - 60, until_now: true, until: None };
        assert_eq!(young.end(NOW), NOW - 60);
        // Its PostgreSQL: the image it runs, no imageName set.
        assert_eq!(shop_db.image, Image::Name(crate::testing::kube_api::SHOP_DB_IMAGE.into()));

        assert_eq!(ov.stores.len(), 1);
        assert_eq!(
            ov.stores[0],
            StoreRow {
                name: "db-backup".into(),
                endpoint: crate::backups::GATEWAY_URL.into(),
                destination: "s3://c-shop/".into(),
                retention: "7d".into(),
            }
        );
        // The archive of a database deleted since: a restore source, up to
        // its last base backup.
        assert_eq!(ov.archives.len(), 2);
        let old = ov.archives.iter().find(|a| a.server == "old-db").unwrap();
        assert!(!old.running);
        assert_eq!(
            old.window,
            Some(Window { first: t("2026-11-25T00:30:00Z"), until_now: false, until: Some(t("2026-12-01T00:30:00Z")) })
        );
        let live = ov.archives.iter().find(|a| a.server == "shop-db").unwrap();
        assert!(live.running && live.window == shop_db.window);

        let q = ov.quota.as_ref().unwrap();
        assert_eq!(q.hard.get("requests.storage").map(String::as_str), Some("50Gi"));
        assert_eq!(q.used.get(SNAPSHOT_QUOTA_KEY).map(String::as_str), Some("1"));
        assert!(!q.hard.contains_key("pods"), "only the keys the forms check");
        assert!(!ov.pending());
    }

    /// Every call about the customer namespace or the cluster carries the
    /// person's token; the ServiceAccount's goes to longhorn-system only.
    /// The Secret's data never reaches the UI.
    #[test]
    fn identity_split() {
        let fake = FakeApi::new();
        fake.seed_shop();
        fake.allow_longhorn_reader();
        shop(&fake);
        let seen = fake.requests();
        assert!(seen.iter().any(|s| s.token == SA_TOKEN));
        for s in &seen {
            let longhorn = s.path.contains("/namespaces/longhorn-system/");
            assert_eq!(s.token, if longhorn { SA_TOKEN } else { PERSON }, "{} {}", s.method, s.path);
            assert!(s.method == "GET" || s.method == "POST", "{}", s.method);
        }
        assert!(!fake.secret_data_sent());
    }

    /// A claim pointing at another namespace's Longhorn volume (spec.volumeName
    /// is the customer's to write), and that namespace's claim of the same
    /// name: neither shows the other's backups.
    #[test]
    fn another_namespace_volume_never_joined() {
        use crate::testing::kube_api::{longhorn_backup, longhorn_volume};
        let fake = FakeApi::new();
        fake.seed_shop();
        fake.allow_longhorn_reader();
        // Each claim names a volume that fails exactly one half of the
        // join, so each half alone keeps another claim's backups out:
        // "spy" names c-other's claim of the same name ("spy" on pvc-8),
        // the namespace decides; "mole" names a volume of c-shop's own
        // claim "elsewhere" (pvc-7), the claim's name decides; "data-9"
        // names c-other's "data" (pvc-9).
        let volumes = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system/volumes";
        fake.put(volumes, longhorn_volume("pvc-8", "c-other", "spy", "2026-12-09T10:00:00Z"));
        fake.put(volumes, longhorn_volume("pvc-7", "c-shop", "elsewhere", "2026-12-09T10:00:00Z"));
        let lh_backups = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system/backups";
        let daily = json!({"RecurringJob": "backup-daily", "mainbus.hardstaq.com/backup": "daily"});
        fake.put(lh_backups, longhorn_backup("backup-8", "pvc-8", "2026-12-09T10:00:00Z", "888", &daily));
        fake.put(lh_backups, longhorn_backup("backup-7", "pvc-7", "2026-12-09T10:00:00Z", "777", &daily));
        for (claim, volume) in [("spy", "pvc-8"), ("mole", "pvc-7"), ("data-9", "pvc-9")] {
            fake.put(
                "/api/v1/namespaces/c-shop/persistentvolumeclaims",
                json!({"metadata": {"name": claim, "namespace": "c-shop"},
                       "spec": {"storageClassName": "longhorn-nobackup", "volumeName": volume,
                                "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
                       "status": {"phase": "Pending"}}),
            );
        }
        let ov = shop(&fake);
        for claim in ["spy", "mole", "data-9"] {
            let c = ov.claims.iter().find(|c| c.name == claim).unwrap();
            assert_eq!((c.last_nightly.as_ref(), c.last_any_at), (None, None), "{claim}");
            // The volumes say "enabled"; the class says no.
            assert_eq!(c.nightly_group, Some(false), "{claim}: from the class only");
        }
        let data = ov.claims.iter().find(|c| c.name == "data").unwrap();
        assert_eq!(data.last_nightly.as_ref().unwrap().name, "backup-a");
        for s in fake.requests() {
            for v in ["pvc-7", "pvc-8", "pvc-9"] {
                assert!(!s.query.contains(v), "a volume of no claim of c-shop's was read: {}", s.query);
            }
        }
        assert!(ov.pending(), "a claim not bound yet");
    }

    #[test]
    fn longhorn_not_allowed_or_absent() {
        let fake = FakeApi::new();
        fake.seed_shop();
        // No Role for the ServiceAccount: the class says.
        let ov = shop(&fake);
        assert_eq!(ov.nightly, NightlyState::NotAllowed);
        assert!(ov.errors.is_empty(), "{:?}", ov.errors);
        let data = &ov.claims[0];
        assert_eq!((data.nightly_group, data.last_nightly.as_ref(), data.last_any_at), (Some(true), None, None));
        // No ServiceAccount at all: the same, and no call with its token.
        let fake = FakeApi::new();
        fake.seed_shop();
        let ov = overview(&fake.api(), &Cred::Person(PERSON), None, "c-shop", NOW, soon());
        assert_eq!(ov.nightly, NightlyState::NotAllowed);
        assert!(fake.requests().iter().all(|s| s.token == PERSON));
        // A broken token file: Failed, with the reason.
        let ov = overview(
            &fake.api(),
            &Cred::Person(PERSON),
            Some(&Cred::ServiceAccount("/nonexistent/token")),
            "c-shop",
            NOW,
            soon(),
        );
        assert_eq!(
            ov.nightly,
            NightlyState::Failed(
                "Could not read Longhorn's volumes: open /nonexistent/token: no such file or directory".into()
            )
        );
    }

    /// A Cluster's PostgreSQL: its catalog reference, else its imageName,
    /// else the image it runs; none of them, CloudNativePG's default.
    #[test]
    fn database_images() {
        let catalog =
            json!({"apiGroup": "postgresql.cnpg.io", "kind": "ClusterImageCatalog", "name": "pg", "major": 16});
        let c = |spec: Value, status: Value| json!({"spec": spec, "status": status});
        let pg16 = "ghcr.io/cloudnative-pg/postgresql:16.11";
        let running = json!({"image": "ghcr.io/cloudnative-pg/postgresql:18.7"});
        assert_eq!(
            Image::of(&c(json!({"imageCatalogRef": catalog, "imageName": pg16}), running.clone())),
            Image::Catalog(catalog.clone())
        );
        assert_eq!(Image::of(&c(json!({"imageName": pg16}), running.clone())), Image::Name(pg16.into()));
        assert_eq!(Image::of(&c(json!({}), running)), Image::Name("ghcr.io/cloudnative-pg/postgresql:18.7".into()));
        assert_eq!(Image::of(&c(json!({}), json!({}))), Image::Default);
        assert_eq!(Image::Catalog(catalog).describe(), "major version 16 of the image catalog pg");
        assert_eq!(Image::Name(pg16.into()).describe(), format!("the image {pg16}"));
    }

    /// A claim's volume mode, Filesystem when unset; Block or the class
    /// longhorn-migratable is a virtual machine's disk.
    #[test]
    fn claim_volume_modes() {
        let fake = FakeApi::new();
        fake.seed_shop();
        fake.put(
            "/api/v1/namespaces/c-shop/persistentvolumeclaims",
            json!({"metadata": {"name": "vm-disk", "namespace": "c-shop"},
                   "spec": {"storageClassName": "longhorn-migratable", "volumeMode": "Block",
                            "accessModes": ["ReadWriteMany"], "resources": {"requests": {"storage": "20Gi"}}},
                   "status": {"phase": "Bound"}}),
        );
        let ov = shop(&fake);
        let mode = |n: &str| {
            let c = ov.claims.iter().find(|c| c.name == n).unwrap();
            (c.volume_mode.clone(), c.vm_disk())
        };
        assert_eq!(mode("data"), ("Filesystem".to_string(), false));
        assert_eq!(mode("vm-disk"), ("Block".to_string(), true));
    }

    #[test]
    fn windows_follow_archiving() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let clusters = "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters";
        let mut c = fake.get(clusters, "shop-db").unwrap();
        c["status"]["conditions"][0] = json!({"type": "ContinuousArchiving", "status": "False", "reason": "ContinuousArchivingFailing",
                                              "message": "unexpected failure invoking barman-cloud-wal-archive",
                                              "lastTransitionTime": "2026-12-09T08:00:00Z"});
        fake.put(clusters, c);
        let ov = shop(&fake);
        let db = &ov.databases[0];
        let a = db.archiving.as_ref().unwrap();
        assert_eq!((a.status.as_str(), a.since), ("False", Some(t("2026-12-09T08:00:00Z"))));
        assert_eq!(a.message, "unexpected failure invoking barman-cloud-wal-archive");
        let w = db.window.unwrap();
        // About ARCHIVE_LAG before archiving stopped: the last segment
        // before the failure may not have left.
        assert_eq!(
            w,
            Window { first: t("2026-12-02T00:31:00Z"), until_now: false, until: Some(t("2026-12-09T07:53:00Z")) }
        );
        assert!(w.contains(t("2026-12-09T07:53:00Z"), NOW) && !w.contains(t("2026-12-09T07:53:01Z"), NOW));
        // No first point yet: no point in time to restore to.
        let stores = "/apis/barmancloud.cnpg.io/v1/namespaces/c-shop/objectstores";
        let mut s = fake.get(stores, "db-backup").unwrap();
        s["status"]["serverRecoveryWindow"]["shop-db"] = json!({});
        fake.put(stores, s);
        let ov = shop(&fake);
        assert_eq!(ov.databases[0].window, None);
        assert_eq!(ov.archives.iter().find(|a| a.server == "shop-db").unwrap().window, None);
    }

    #[test]
    fn last_base_backup_and_pending() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let backups = "/apis/postgresql.cnpg.io/v1/namespaces/c-shop/backups";
        // A newer failure shows first.
        fake.put(
            backups,
            json!({"metadata": {"name": "shop-db-manual", "namespace": "c-shop"}, "spec": {"cluster": {"name": "shop-db"}},
                   "status": {"phase": "failed", "startedAt": "2026-12-09T09:00:00Z", "stoppedAt": "2026-12-09T09:01:00Z"}}),
        );
        let ov = shop(&fake);
        let last = ov.databases[0].last_base_backup.clone().unwrap();
        assert_eq!((last.name.as_str(), last.phase.as_str()), ("shop-db-manual", "failed"));
        assert!(!ov.pending());
        // A running one newer still: pending, the page reloads.
        fake.put(
            backups,
            json!({"metadata": {"name": "shop-db-now", "namespace": "c-shop"}, "spec": {"cluster": {"name": "shop-db"}},
                   "status": {"phase": "running", "startedAt": "2026-12-09T10:00:00Z"}}),
        );
        let ov = shop(&fake);
        assert_eq!(ov.databases[0].last_base_backup.as_ref().unwrap().phase, "running");
        assert!(ov.pending());
    }

    #[test]
    fn pending_states() {
        let base = Overview::default();
        assert!(!base.pending());
        let mut ov = base.clone();
        ov.snapshots.push(SnapshotRow { name: "s".into(), ..Default::default() });
        assert!(ov.pending(), "a snapshot not ready yet");
        ov.snapshots[0].error = Some("Failed to check and update snapshot content".into());
        assert!(!ov.pending(), "a failed snapshot moves no more");
        let mut ov = base.clone();
        ov.databases.push(DatabaseRow { phase: "Setting up primary".into(), ..Default::default() });
        assert!(ov.pending());
        ov.databases[0].phase = HEALTHY.into();
        assert!(!ov.pending());
    }

    #[test]
    fn sections_report_their_errors() {
        let fake = FakeApi::new();
        fake.seed_shop();
        // Someone who may see nothing in c-shop, not even the quota.
        fake.user("viewer", "oidc:v", &["oidc:customer-developers"]);
        fake.allow("viewer", "c-shop", "list", "", "persistentvolumeclaims");
        let ov = overview(&fake.api(), &Cred::Person("viewer"), None, "c-shop", NOW, soon());
        assert!(!ov.may.any());
        assert_eq!(ov.claims.len(), 2);
        assert!(
            ov.errors.contains(&"Your account may not read volume snapshots in c-shop.".to_string()),
            "{:?}",
            ov.errors
        );
        assert!(ov.errors.contains(&"Your account may not read the Secret db-backup in c-shop.".to_string()));
        assert!(ov.errors.contains(&"Your account may not read the quota in c-shop.".to_string()));
        assert_eq!(ov.key_present, None);
        // A token the API server does not accept: unauthorized, nothing else read.
        let ov = overview(&fake.api(), &Cred::Person("expired"), None, "c-shop", NOW, soon());
        assert!(ov.unauthorized && ov.claims.is_empty() && ov.errors.is_empty());
        // A name that is no namespace's: nothing asked at all.
        let before = fake.requests().len();
        let ov = overview(&fake.api(), &Cred::Person(PERSON), None, "c-shop/../x", NOW, soon());
        assert_eq!(ov.errors, vec![r#""c-shop/../x" is not a namespace name."#]);
        assert_eq!(fake.requests().len(), before);
    }

    #[test]
    fn apply_dry_run_and_real() {
        let fake = FakeApi::new();
        fake.seed_shop();
        let api = fake.api();
        let p = Cred::Person(PERSON);
        fake.refuse("Cluster", "A customer database archives its WAL (ADR-0045).");
        let objs = vec![
            objects::database("c-shop", "web-db", 1, 4),
            objects::daily_backup("c-shop", "web-db"),
            objects::volume_snapshot("c-shop", "data-x", "data"),
        ];
        // The dry run sends every object: each gets its verdict.
        let dry = apply(&api, &p, &objs, true, soon());
        assert_eq!(dry.len(), 3);
        assert_eq!(dry[0].result.as_ref().unwrap().as_ref().unwrap_err().status, 422);
        assert_eq!(dry[1].result, Some(Ok(())));
        assert_eq!(dry[2].result, Some(Ok(())));
        assert_eq!(
            fake.list_names("/apis/snapshot.storage.k8s.io/v1/namespaces/c-shop/volumesnapshots"),
            vec!["data-before-upgrade"]
        );
        // The real one stops at the refusal: the rest is not sent.
        let real = apply(&api, &p, &objs, false, soon());
        assert_eq!((real[0].kind.as_str(), real[0].name.as_str()), ("Cluster", "web-db"));
        assert!(real[0].result.as_ref().unwrap().is_err());
        assert_eq!(real[1].result, None);
        assert_eq!(real[2].result, None);
        let posts = fake.requests().iter().filter(|s| s.method == "POST" && !s.path.contains("selfsubject")).count();
        assert_eq!(posts, 4);
        // Without the refusal everything is created, in order.
        let fake = FakeApi::new();
        fake.seed_shop();
        let real = apply(&fake.api(), &p, &objs, false, soon());
        assert!(real.iter().all(|o| o.result == Some(Ok(()))));
        assert_eq!(
            fake.list_names("/apis/postgresql.cnpg.io/v1/namespaces/c-shop/clusters"),
            vec!["shop-db", "web-db"]
        );
    }
}
