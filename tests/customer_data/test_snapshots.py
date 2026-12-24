"""Customer VolumeSnapshots, the platform side (ADR-0045, point 2).

Offline, from the repository only. Proves:

- exactly one VolumeSnapshotClass is declared under platform/: longhorn-offsite,
  Longhorn's driver, deletionPolicy Delete, type bak (a Longhorn backup in the
  backup store), the cluster's default class, no Flux variable;
- it is applied by the Flux Kustomization longhorn-backup (listed in
  platform/longhorn/backup/kustomization.yaml), never by longhorn, which most
  of the platform waits for;
- Longhorn removes the local snapshot of an on-demand backup once the backup
  completes (autoCleanupSnapshotAfterOnDemandBackupCompleted true), so a
  customer snapshot costs store space and no node disk;
- CDI keeps its host-assisted copy for the classes longhorn (the chart value
  persistence.annotations) and longhorn-nobackup now that a VolumeSnapshotClass
  of Longhorn's driver exists, and longhorn-migratable keeps csi-clone.
"""

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class TaggedLoader(yaml.SafeLoader):
    pass


TaggedLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def docs(path):
    try:
        return [d for d in yaml.load_all(path.read_text(), Loader=TaggedLoader) if isinstance(d, dict)]
    except yaml.YAMLError:
        return []


# >>> The class >>>
classes = [(str(f.relative_to(ROOT)), d) for f in sorted((ROOT / "platform").rglob("*.y*ml"))
           for d in docs(f) if d.get("kind") == "VolumeSnapshotClass"]
check([p for p, _ in classes] == ["platform/longhorn/backup/volumesnapshotclass.yaml"],
      f"exactly one VolumeSnapshotClass under platform/, in platform/longhorn/backup/ {[p for p, _ in classes]}")
vsc = classes[0][1] if len(classes) == 1 else {}
ann = (vsc.get("metadata") or {}).get("annotations") or {}
check(vsc.get("apiVersion") == "snapshot.storage.k8s.io/v1"
      and (vsc.get("metadata") or {}).get("name") == "longhorn-offsite"
      and vsc.get("driver") == "driver.longhorn.io" and vsc.get("deletionPolicy") == "Delete"
      and vsc.get("parameters") == {"type": "bak"},
      "longhorn-offsite: Longhorn's driver, deletionPolicy Delete, parameters {type: bak} and nothing else")
check(ann.get("snapshot.storage.kubernetes.io/is-default-class") == "true",
      "longhorn-offsite is the cluster's default VolumeSnapshotClass (a VolumeSnapshot naming none gets it)")
check("${" not in yaml.safe_dump(vsc),
      "longhorn-offsite carries no Flux variable (a cluster-scoped object, the same everywhere)")
# <<< The class <<<

# >>> Who applies it >>>
lh_backup_kust = yaml.safe_load((ROOT / "platform/longhorn/backup/kustomization.yaml").read_text())
lh_kust = yaml.safe_load((ROOT / "platform/longhorn/kustomization.yaml").read_text())
check("volumesnapshotclass.yaml" in (lh_backup_kust.get("resources") or []),
      "platform/longhorn/backup/kustomization.yaml lists volumesnapshotclass.yaml")
check(not any(r.split("/")[0] == "backup" or "volumesnapshotclass" in r for r in lh_kust.get("resources") or []),
      f"platform/longhorn/kustomization.yaml (Flux Kustomization longhorn) lists neither backup/ nor the class "
      f"{lh_kust.get('resources')}")
lh_backup_flux = next((d for d in docs(ROOT / "layouts/base/longhorn-backup.yaml")
                       if d.get("kind") == "Kustomization"), {})
check((lh_backup_flux.get("metadata") or {}).get("name") == "longhorn-backup"
      and (lh_backup_flux.get("spec") or {}).get("path") == "./platform/longhorn/backup"
      and {"name": "longhorn"} in ((lh_backup_flux.get("spec") or {}).get("dependsOn") or []),
      "the Flux Kustomization longhorn-backup applies ./platform/longhorn/backup, after longhorn")
# <<< Who applies it <<<

# >>> Longhorn's settings >>>
hr = next(d for d in docs(ROOT / "platform/longhorn/helmrelease.yaml") if d.get("kind") == "HelmRelease")
values = hr["spec"]["values"]
check((values.get("defaultSettings") or {}).get("autoCleanupSnapshotAfterOnDemandBackupCompleted") is True,
      "Longhorn removes an on-demand backup's snapshot once the backup completes (a boolean true, not a string)")
p_ann = (values.get("persistence") or {}).get("annotations") or {}
check(p_ann == {"cdi.kubevirt.io/clone-strategy": "copy"},
      f"the class longhorn (chart value persistence.annotations) pins CDI's clone strategy to copy, and nothing "
      f"else: the chart writes is-default-class itself {p_ann}")
# <<< Longhorn's settings <<<

# >>> CDI's clone strategy per class >>>
nb = next((d for d in docs(ROOT / "platform/longhorn/storageclass-nobackup.yaml") if d.get("kind") == "StorageClass"), {})
check((nb.get("metadata") or {}).get("name") == "longhorn-nobackup"
      and ((nb.get("metadata") or {}).get("annotations") or {}).get("cdi.kubevirt.io/clone-strategy") == "copy",
      "longhorn-nobackup pins CDI's clone strategy to copy")
mig = next((d for d in docs(ROOT / "platform/vms/instance/storageclass.yaml") if d.get("kind") == "StorageClass"), {})
check((mig.get("metadata") or {}).get("name") == "longhorn-migratable"
      and ((mig.get("metadata") or {}).get("annotations") or {}).get("cdi.kubevirt.io/clone-strategy") == "csi-clone",
      "longhorn-migratable keeps csi-clone (Longhorn's CSI clone, never a snapshot and a restore)")
# <<< CDI's clone strategy per class <<<

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
