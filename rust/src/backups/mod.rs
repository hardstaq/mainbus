//! Self-service backups in customer namespaces (on top of ADR-0045): the
//! library under the MainBus UI's backups pages, no HTML here.
//!
//! The UI adds no power. Every call about a customer namespace carries the
//! signed-in person's own token (their authentik ID token, which the API
//! server trusts as a third OIDC client): RBAC, ADR-0045's admission policies,
//! CloudNativePG's webhook and the quota judge the person, never the UI.
//! The UI's ServiceAccount is used for one thing only, reading Longhorn's
//! Volume and Backup objects in longhorn-system (platform/mainbus-ui/rbac.yaml grants it),
//! and only next to a claim the person's token listed.
//!
//! Writes are creations, nothing else: the client below knows GET and POST
//! only, so nothing existing is ever replaced, changed or removed, and a
//! restore always makes a new claim or a new database. Every write is shown
//! first as YAML with the cluster's own dry-run verdict.
//!
//! - `api`: the Kubernetes API client (GET and POST), with the token named
//!   per call.
//! - `model`: what a backups page shows of a namespace, and applying objects.
//! - `objects`: ADR-0045's canonical examples E2 to E7, built from the forms.
//! - `rules`: the four forms: parsing, defaults, local checks, objects.
//! - `yaml`: the YAML shown before a write.
//! - `quantity`: Kubernetes quantities, exactly.

pub mod api;
pub mod model;
pub mod objects;
pub mod quantity;
pub mod rules;
pub mod yaml;

pub use api::{Api, ApiError, Cred, UserInfo, collection_path};
pub use model::{
    ArchiveRow, BackupFact, BaseBackup, ClaimRow, Condition, DatabaseRow, NightlyState, Outcome, Overview, Permissions,
    Quota, SnapshotRow, StoreRow, Window, apply, customer_namespaces, overview, permissions,
};
pub use rules::{DatabaseForm, FieldError, PitrForm, RestoreClaimForm, SnapshotForm};
pub use yaml::to_yaml;

/// ADR-0045's VolumeSnapshotClass: type bak, so a snapshot is an off-site
/// Longhorn backup (ADR-0045, point 2).
pub const SNAPSHOT_CLASS: &str = "longhorn-offsite";
/// The Secret holding the customer gateway's key, the only one the Barman
/// Cloud plugin may read in a customer namespace (ADR-0045's policy).
pub const KEY_SECRET: &str = "db-backup";
/// The UI's ObjectStore, one per namespace. Its name is the UI's
/// choice; the policy only requires that it names the Secret db-backup.
pub const OBJECT_STORE: &str = "db-backup";
/// The customer backup gateway (ADR-0045, P1), the only endpoint on the backup
/// side a customer ObjectStore may name.
pub const GATEWAY_URL: &str = "http://customer-backup-gateway.mainbus-backup.svc:8080";
/// CloudNativePG's Barman Cloud plugin.
pub const PLUGIN: &str = "barman-cloud.cloudnative-pg.io";
/// Databases live on the class without nightly backups: the archive is
/// the backup, as for the platform database.
pub const DB_STORAGE_CLASS: &str = "longhorn-nobackup";
/// Per instance, request and limit.
pub const DB_CPU: &str = "100m";
pub const DB_MEMORY: &str = "512Mi";
/// The Barman sidecar per instance: requests 10m and 64Mi, limit 256Mi.
pub const SIDECAR_CPU: &str = "10m";
pub const SIDECAR_MEMORY: &str = "64Mi";
pub const SIDECAR_MEMORY_LIMIT: &str = "256Mi";
/// The daily base backup at 00:30 UTC, before the platform's 01:00 and the
/// volumes' 02:00 (E4; CloudNativePG's six-field cron).
pub const SCHEDULE: &str = "0 30 0 * * *";
/// The archive's retention in days: ADR-0045's ceiling and recommendation.
pub const RETENTION_MAX_DAYS: u32 = 30;
pub const RETENTION_DEFAULT_DAYS: u32 = 7;
/// The quota key ADR-0045's MutatingAdmissionPolicy adds (10 by default).
pub const SNAPSHOT_QUOTA_KEY: &str = "count/volumesnapshots.snapshot.storage.k8s.io";
/// The namespace's quota (platform/customer-namespaces).
pub const QUOTA_NAME: &str = "customer-quota";
/// ADR-0045's "Customer backups" dashboard.
pub const DASHBOARD_UID: &str = "mainbus-customer-backups";
pub const LONGHORN_NAMESPACE: &str = "longhorn-system";
/// The label the RecurringJobs put on their backups (daily, weekly);
/// Longhorn's own key for a recurring job's backup is the fallback.
pub const NIGHTLY_LABEL: &str = "mainbus.hardstaq.com/backup";
pub const NIGHTLY_FALLBACK_LABEL: &str = "RecurringJob";
/// A Longhorn Volume in the nightly group "backup" carries this label.
pub const LONGHORN_GROUP_LABEL: &str = "recurring-job-group.longhorn.io/backup";
pub const CUSTOMER_LAYER_SELECTOR: &str = "mainbus.hardstaq.com/layer=customer";
/// The field manager of every write, so the API server's managedFields
/// say the object came through the MainBus UI.
pub const FIELD_MANAGER: &str = "mainbus-ui";
/// The extra the API server's authenticators map preferred_username to.
pub const USERNAME_EXTRA: &str = "mainbus.hardstaq.com/username";

/// The Customer backups dashboard for a namespace, or None without a
/// Grafana host.
pub fn dashboard_url(grafana_host: &str, ns: &str) -> Option<String> {
    if grafana_host.is_empty() {
        return None;
    }
    Some(format!("https://{grafana_host}/d/{DASHBOARD_UID}?var-namespace={}", crate::form::query_escape(ns)))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn repo_path(path: &str) -> std::path::PathBuf {
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(path)
    }

    /// The text of a source file up to its tests, as validate.py splits
    /// rust/src/leavers.rs.
    fn non_test_part(text: &str) -> &str {
        match text.find("\n#[cfg(test)]\n") {
            Some(i) => &text[..i],
            None => text,
        }
    }

    /// Create-only: no file of this module sends, or even names, another
    /// method than GET and POST.
    #[test]
    fn no_write_but_create() {
        let dir = repo_path("rust/src/backups");
        let mut seen = 0;
        for entry in std::fs::read_dir(&dir).unwrap() {
            let path = entry.unwrap().path();
            if path.extension().and_then(|e| e.to_str()) != Some("rs") {
                continue;
            }
            let text = std::fs::read_to_string(&path).unwrap();
            let code = non_test_part(&text);
            for word in ["PUT", "PATCH", "DELETE"] {
                assert!(!code.contains(word), "{} names {word}", path.display());
            }
            seen += 1;
        }
        assert_eq!(seen, 7, "the module's files");
    }

    /// The constants are ADR-0045's: its policies name them. Both files must
    /// exist, so this cannot pass by a policy file moving away.
    #[test]
    fn constants_match_the_policies() {
        let databases = repo_path("platform/customer-namespaces/policy/databases.yaml");
        let snapshots = repo_path("platform/customer-namespaces/policy/snapshots.yaml");
        let db = std::fs::read_to_string(&databases).unwrap();
        for want in [GATEWAY_URL, KEY_SECRET, PLUGIN, "barmanObjectName", "isWALArchiver", "enablePDB"] {
            assert!(db.contains(want), "databases.yaml does not name {want}");
        }
        assert!(db.contains(&format!("<= {RETENTION_MAX_DAYS}")), "databases.yaml: the retention ceiling");
        let snap = std::fs::read_to_string(&snapshots).unwrap();
        for want in [SNAPSHOT_CLASS, SNAPSHOT_QUOTA_KEY, QUOTA_NAME] {
            assert!(snap.contains(want), "snapshots.yaml does not name {want}");
        }
    }

    #[test]
    fn dashboard() {
        assert_eq!(
            dashboard_url("grafana.example.org", "c-shop").as_deref(),
            Some("https://grafana.example.org/d/mainbus-customer-backups?var-namespace=c-shop")
        );
        assert_eq!(dashboard_url("", "c-shop"), None);
    }
}
