//! The objects the backups pages create: ADR-0045's canonical examples E2 to
//! E7, built from a form's values.
//! Pure functions: the checks are in `rules`, the verdict is the API
//! server's dry run.

use super::model::Image;
use super::{
    DB_CPU, DB_MEMORY, DB_STORAGE_CLASS, GATEWAY_URL, KEY_SECRET, OBJECT_STORE, PLUGIN, SCHEDULE, SIDECAR_CPU,
    SIDECAR_MEMORY, SIDECAR_MEMORY_LIMIT, SNAPSHOT_CLASS,
};
use serde_json::{Value, json};

fn metadata(ns: &str, name: &str) -> Value {
    json!({"name": name, "namespace": ns})
}

/// E6: a VolumeSnapshot of a claim in the off-site class.
pub fn volume_snapshot(ns: &str, name: &str, claim: &str) -> Value {
    json!({
        "apiVersion": "snapshot.storage.k8s.io/v1",
        "kind": "VolumeSnapshot",
        "metadata": metadata(ns, name),
        "spec": {
            "volumeSnapshotClassName": SNAPSHOT_CLASS,
            "source": {"persistentVolumeClaimName": claim}
        }
    })
}

/// E7: a new claim filled from a VolumeSnapshot of the same namespace.
pub fn restored_claim(
    ns: &str,
    name: &str,
    snapshot: &str,
    storage_class: &str,
    access_modes: &[String],
    size_gi: u32,
) -> Value {
    json!({
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": metadata(ns, name),
        "spec": {
            "storageClassName": storage_class,
            "accessModes": access_modes,
            "resources": {"requests": {"storage": format!("{size_gi}Gi")}},
            "dataSource": {"apiGroup": "snapshot.storage.k8s.io", "kind": "VolumeSnapshot", "name": snapshot}
        }
    })
}

/// E2: the namespace's ObjectStore on the customer backup gateway, under
/// s3://<namespace>/, with the key from the Secret db-backup.
pub fn object_store(ns: &str, retention_days: u32) -> Value {
    json!({
        "apiVersion": "barmancloud.cnpg.io/v1",
        "kind": "ObjectStore",
        "metadata": metadata(ns, OBJECT_STORE),
        "spec": {
            "retentionPolicy": format!("{retention_days}d"),
            "configuration": {
                "destinationPath": format!("s3://{ns}/"),
                "endpointURL": GATEWAY_URL,
                "s3Credentials": {
                    "accessKeyId": {"name": KEY_SECRET, "key": "ACCESS_KEY_ID"},
                    "secretAccessKey": {"name": KEY_SECRET, "key": "ACCESS_SECRET_KEY"}
                },
                "wal": {"compression": "gzip"},
                "data": {"compression": "gzip"}
            },
            "instanceSidecarConfiguration": {
                "resources": {
                    "requests": {"cpu": SIDECAR_CPU, "memory": SIDECAR_MEMORY},
                    "limits": {"memory": SIDECAR_MEMORY_LIMIT}
                }
            }
        }
    })
}

/// The instances' resources: the CPU requested only, memory requested
/// and limited alike.
fn resources() -> Value {
    json!({"requests": {"cpu": DB_CPU, "memory": DB_MEMORY}, "limits": {"memory": DB_MEMORY}})
}

/// The archiving plugin every customer Cluster carries (ADR-0045's policy).
fn archiver(parameters: Value) -> Value {
    json!([{"name": PLUGIN, "isWALArchiver": true, "parameters": parameters}])
}

/// A Cluster's common spec; one instance sets enablePDB false, which the
/// policy requires (a PDB on one instance blocks every drain).
fn cluster(ns: &str, name: &str, instances: u32, size_gi: u32, plugins: Value) -> Value {
    let mut spec = json!({
        "instances": instances,
        "storage": {"size": format!("{size_gi}Gi"), "storageClass": DB_STORAGE_CLASS},
        "resources": resources(),
        "plugins": plugins
    });
    if instances == 1 {
        spec["enablePDB"] = json!(false);
    }
    json!({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster", "metadata": metadata(ns, name), "spec": spec})
}

/// E3: a new database archiving into the ObjectStore db-backup.
pub fn database(ns: &str, name: &str, instances: u32, size_gi: u32) -> Value {
    cluster(ns, name, instances, size_gi, archiver(json!({"barmanObjectName": OBJECT_STORE})))
}

/// E4: the daily base backup of a Cluster, owned by its ScheduledBackup.
pub fn daily_backup(ns: &str, cluster: &str) -> Value {
    json!({
        "apiVersion": "postgresql.cnpg.io/v1",
        "kind": "ScheduledBackup",
        "metadata": metadata(ns, &format!("{cluster}-daily")),
        "spec": {
            "cluster": {"name": cluster},
            "schedule": SCHEDULE,
            "immediate": true,
            "backupOwnerReference": "self",
            "method": "plugin",
            "pluginConfiguration": {"name": PLUGIN}
        }
    })
}

/// E5: a new database recovered from the archive of server in store, to
/// target (RFC 3339, UTC), archiving under its own name in the same store,
/// on the PostgreSQL image of the database that wrote the archive.
#[allow(clippy::too_many_arguments)]
pub fn pitr_database(
    ns: &str,
    name: &str,
    store: &str,
    server: &str,
    target_rfc3339: &str,
    instances: u32,
    size_gi: u32,
    image: &Image,
) -> Value {
    let mut c = cluster(ns, name, instances, size_gi, archiver(json!({"barmanObjectName": store, "serverName": name})));
    match image {
        Image::Default => {}
        Image::Name(n) => c["spec"]["imageName"] = json!(n),
        Image::Catalog(r) => c["spec"]["imageCatalogRef"] = r.clone(),
    }
    c["spec"]["bootstrap"] = json!({"recovery": {"source": server, "recoveryTarget": {"targetTime": target_rfc3339}}});
    c["spec"]["externalClusters"] = json!([{
        "name": server,
        "plugin": {"name": PLUGIN, "parameters": {"barmanObjectName": store, "serverName": server}}
    }]);
    c
}

#[cfg(test)]
mod tests {
    use super::*;

    // ADR-0045's examples, transcribed from its spec (sections 1.2 and 2.2)
    // for the canonical inputs.

    #[test]
    fn e2_object_store() {
        let e2 = json!({
            "apiVersion": "barmancloud.cnpg.io/v1",
            "kind": "ObjectStore",
            "metadata": {"name": "db-backup", "namespace": "c-shop"},
            "spec": {
                "retentionPolicy": "7d",
                "configuration": {
                    "destinationPath": "s3://c-shop/",
                    "endpointURL": "http://customer-backup-gateway.mainbus-backup.svc:8080",
                    "s3Credentials": {
                        "accessKeyId": {"name": "db-backup", "key": "ACCESS_KEY_ID"},
                        "secretAccessKey": {"name": "db-backup", "key": "ACCESS_SECRET_KEY"}
                    },
                    "wal": {"compression": "gzip"},
                    "data": {"compression": "gzip"}
                },
                "instanceSidecarConfiguration": {
                    "resources": {"requests": {"cpu": "10m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}}
                }
            }
        });
        assert_eq!(object_store("c-shop", 7), e2);
    }

    #[test]
    fn e3_database() {
        let e3 = json!({
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Cluster",
            "metadata": {"name": "shop-db", "namespace": "c-shop"},
            "spec": {
                "instances": 2,
                "storage": {"size": "4Gi", "storageClass": "longhorn-nobackup"},
                "resources": {"requests": {"cpu": "100m", "memory": "512Mi"}, "limits": {"memory": "512Mi"}},
                "plugins": [{
                    "name": "barman-cloud.cloudnative-pg.io",
                    "isWALArchiver": true,
                    "parameters": {"barmanObjectName": "db-backup"}
                }]
            }
        });
        assert_eq!(database("c-shop", "shop-db", 2, 4), e3);
        // One instance: no PodDisruptionBudget.
        let one = database("c-shop", "shop-db", 1, 4);
        assert_eq!(one["spec"]["enablePDB"], json!(false));
        assert_eq!(one["spec"]["instances"], json!(1));
        assert!(database("c-shop", "shop-db", 3, 4)["spec"].get("enablePDB").is_none());
    }

    #[test]
    fn e4_daily_backup() {
        let e4 = json!({
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "ScheduledBackup",
            "metadata": {"name": "shop-db-daily", "namespace": "c-shop"},
            "spec": {
                "cluster": {"name": "shop-db"},
                "schedule": "0 30 0 * * *",
                "immediate": true,
                "backupOwnerReference": "self",
                "method": "plugin",
                "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"}
            }
        });
        assert_eq!(daily_backup("c-shop", "shop-db"), e4);
    }

    /// E5 as ADR-0045 writes it, plus the resources of E3: the contract gives
    /// every Cluster the UI makes the same requests and limit, so the quota
    /// check and the dry run see what the instance will use.
    #[test]
    fn e5_point_in_time() {
        let e5 = json!({
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Cluster",
            "metadata": {"name": "shop-db-pitr", "namespace": "c-shop"},
            "spec": {
                "instances": 1,
                "enablePDB": false,
                "storage": {"size": "4Gi", "storageClass": "longhorn-nobackup"},
                "resources": {"requests": {"cpu": "100m", "memory": "512Mi"}, "limits": {"memory": "512Mi"}},
                "bootstrap": {
                    "recovery": {"source": "shop-db", "recoveryTarget": {"targetTime": "2026-12-09T10:15:00Z"}}
                },
                "externalClusters": [{
                    "name": "shop-db",
                    "plugin": {
                        "name": "barman-cloud.cloudnative-pg.io",
                        "parameters": {"barmanObjectName": "db-backup", "serverName": "shop-db"}
                    }
                }],
                "plugins": [{
                    "name": "barman-cloud.cloudnative-pg.io",
                    "isWALArchiver": true,
                    "parameters": {"barmanObjectName": "db-backup", "serverName": "shop-db-pitr"}
                }]
            }
        });
        let pitr = |image: &Image| {
            pitr_database("c-shop", "shop-db-pitr", "db-backup", "shop-db", "2026-12-09T10:15:00Z", 1, 4, image)
        };
        assert_eq!(pitr(&Image::Default), e5);
        // The source's PostgreSQL, as its Cluster names it, and nothing else
        // changes.
        let mut named = e5.clone();
        named["spec"]["imageName"] = json!("ghcr.io/cloudnative-pg/postgresql:16.11");
        assert_eq!(pitr(&Image::Name("ghcr.io/cloudnative-pg/postgresql:16.11".into())), named);
        let catalog = json!({"apiGroup": "postgresql.cnpg.io", "kind": "ImageCatalog", "name": "pg", "major": 17});
        let mut cataloged = e5.clone();
        cataloged["spec"]["imageCatalogRef"] = catalog.clone();
        assert_eq!(pitr(&Image::Catalog(catalog)), cataloged);
    }

    #[test]
    fn e6_volume_snapshot() {
        let e6 = json!({
            "apiVersion": "snapshot.storage.k8s.io/v1",
            "kind": "VolumeSnapshot",
            "metadata": {"name": "data-before-upgrade", "namespace": "c-shop"},
            "spec": {"volumeSnapshotClassName": "longhorn-offsite", "source": {"persistentVolumeClaimName": "data"}}
        });
        assert_eq!(volume_snapshot("c-shop", "data-before-upgrade", "data"), e6);
    }

    #[test]
    fn e7_restored_claim() {
        let e7 = json!({
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "data-restored", "namespace": "c-shop"},
            "spec": {
                "storageClassName": "longhorn",
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "10Gi"}},
                "dataSource": {"apiGroup": "snapshot.storage.k8s.io", "kind": "VolumeSnapshot", "name": "data-before-upgrade"}
            }
        });
        let modes = vec!["ReadWriteOnce".to_string()];
        assert_eq!(restored_claim("c-shop", "data-restored", "data-before-upgrade", "longhorn", &modes, 10), e7);
    }
}
