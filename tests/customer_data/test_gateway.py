"""The customer backup gateway (ADR-0045, platform/backup/README.md, "The
customer gateway"), offline. Part of mainbus test (suite customer_data).

Proves, without a cluster:

- platform/backup/customer runs the release file's rclone image by digest,
  two replicas spread by hostname, a PDB below that, a ClusterIP Service
  without a pinned address on the port s3 with ClientIP affinity;
- its start script, run by sh against a stub rclone: refuses an empty key
  and then runs no rclone at all; with a key, creates and serves
  backup:customer only (never the whole remote backup:), signs with the
  key of the Secret customer-backup-gateway, opens no metrics listener;
  tells rclone the bucket exists on AWS's S3 only, as the platform gateway;
- its key is the Secret customer-backup-gateway, declared in
  generated_secrets.yml with exactly the keys it reads; the store and crypt
  keys are the platform gateway's own Secrets;
- no label or selector of either gateway reaches the other's pods;
- it is applied by its own Flux Kustomization customer-backup, never by
  backup, and nothing depends on it;
- the Barman Cloud plugin may read Secrets named db-backup and no other,
  and no Secret of that name exists under platform/ or in the generated
  secrets;
- its sizing variables carry the defaults and are well formed for
  ansible/filter_plugins/mainbus_sizing.py.
"""

import importlib.util
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "tests"))
import newest_release  # noqa: E402
CUSTOMER = ROOT / "platform/backup/customer"
PLATFORM = ROOT / "platform/backup"
NAME = "customer-backup-gateway"
POD_LABELS = {"app.kubernetes.io/name": NAME, "app.kubernetes.io/part-of": "backup"}
ENDPOINT = "http://customer-backup-gateway.mainbus-backup.svc:8080"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class TaggedLoader(yaml.SafeLoader):
    """Reads files with custom tags (a Grafana Alloy !KeyOf, for example)."""


TaggedLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def docs_in(path):
    return [d for d in yaml.load_all(path.read_text(), Loader=TaggedLoader) if isinstance(d, dict)]


def docs_of(directory, recursive=False):
    files = sorted(directory.rglob("*.yaml") if recursive else directory.glob("*.yaml"))
    return [d for f in files if ".sops." not in f.name and f.name != "kustomization.yaml" for d in docs_in(f)]


def one(docs, kind, name):
    found = [d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name]
    check(len(found) == 1, f"exactly one {kind} {name}")
    return found[0] if found else {}


def selects(selector, labels):
    return bool(selector) and selector.items() <= labels.items()


cust = docs_of(CUSTOMER)
dep = one(cust, "Deployment", NAME)
svc = one(cust, "Service", NAME)
pdb = one(cust, "PodDisruptionBudget", NAME)
pod = dep.get("spec", {}).get("template", {})
ps = pod.get("spec", {})
containers = ps.get("containers", [])
c = containers[0] if containers else {}

# >>> The objects >>>
kust = yaml.safe_load((CUSTOMER / "kustomization.yaml").read_text())
check(sorted(kust.get("resources", [])) == ["deployment.yaml", "pdb.yaml", "service.yaml"],
      "platform/backup/customer/kustomization.yaml lists the Deployment, Service and PDB, nothing else")
check(sorted((d["kind"], d["metadata"]["name"]) for d in cust)
      == [("Deployment", NAME), ("PodDisruptionBudget", NAME), ("Service", NAME)],
      "platform/backup/customer holds exactly those three objects")
check(all(d["metadata"].get("namespace") == "mainbus-backup" for d in cust), "all three are in mainbus-backup")
check(all(d["metadata"].get("labels", {}).get("app.kubernetes.io/name") == NAME for d in cust)
      and pod.get("metadata", {}).get("labels") == POD_LABELS
      and dep.get("spec", {}).get("selector", {}).get("matchLabels") == {"app.kubernetes.io/name": NAME},
      f"the pods are labelled {POD_LABELS}, the Deployment selects them by name")

release = yaml.safe_load(newest_release.PATH.read_text())
image = release["backup"]["rclone"]["image"]
check(len(containers) == 1 and not ps.get("initContainers") and c.get("name") == "rclone"
      and c.get("image") == image and "@sha256:" in image,
      f"one container rclone, the release file's backup.rclone.image by digest ({image.split('@')[0]})")
platform_dep = one(docs_in(PLATFORM / "deployment.yaml"), "Deployment", "backup-gateway")
check(platform_dep["spec"]["template"]["spec"]["containers"][0]["image"] == image,
      "the same image as the platform gateway (no new pull)")

check(dep["spec"].get("replicas") == 2, "two replicas (ADR-0032)")
spread = ps.get("topologySpreadConstraints", [])
check(any(t.get("topologyKey") == "kubernetes.io/hostname" and t.get("whenUnsatisfiable") == "DoNotSchedule"
          and t.get("maxSkew") == 1 and t.get("labelSelector", {}).get("matchLabels") == {"app.kubernetes.io/name": NAME}
          for t in spread), "spread one per node, required, by its own label")
check(ps.get("automountServiceAccountToken") is False and ps.get("enableServiceLinks") is False,
      "no service account token, no service links")
check(ps.get("securityContext") == platform_dep["spec"]["template"]["spec"]["securityContext"]
      and c.get("securityContext") == platform_dep["spec"]["template"]["spec"]["containers"][0]["securityContext"],
      "the platform gateway's pod and container securityContext (non-root, read-only root, no capabilities)")
check([p for p in c.get("ports", [])] == [{"name": "s3", "containerPort": 8080, "protocol": "TCP"}],
      "one container port, s3 8080 (no metrics listener)")
env = {e["name"]: e for e in c.get("env", [])}
check(env.get("GOMEMLIMIT", {}).get("value") == "200MiB", "GOMEMLIMIT 200MiB, as the platform gateway")

pspec = pdb.get("spec", {})
check(pspec.get("selector", {}).get("matchLabels") == {"app.kubernetes.io/name": NAME}
      and isinstance(pspec.get("minAvailable"), int) and pspec["minAvailable"] < dep["spec"].get("replicas", 1),
      "the PDB selects the customer gateway and keeps fewer pods than it runs")

sspec = svc.get("spec", {})
check(sspec.get("type") == "ClusterIP" and "clusterIP" not in sspec, "the Service is a ClusterIP, no pinned address")
check(sspec.get("selector") == {"app.kubernetes.io/name": NAME}, "the Service selects the customer gateway's pods")
check(sspec.get("sessionAffinity") == "ClientIP", "the Service keeps each client on one replica (ClientIP)")
check(sspec.get("ports") == [{"name": "s3", "port": 8080, "targetPort": "s3", "protocol": "TCP"}],
      "the Service's one port is s3, 8080 to the container port s3")
check(f"http://{svc['metadata']['name']}.{svc['metadata']['namespace']}.svc:{sspec['ports'][0]['port']}" == ENDPOINT,
      f"its endpoint is {ENDPOINT}")
# <<< The objects <<<

# >>> The keys >>>
refs = {name: (e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
        for name, e in env.items() if "secretKeyRef" in (e.get("valueFrom") or {})}
platform_env = {e["name"]: e for e in platform_dep["spec"]["template"]["spec"]["containers"][0]["env"]}
platform_refs = {name: (e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
                 for name, e in platform_env.items() if "secretKeyRef" in (e.get("valueFrom") or {})}
check(refs.get("GATEWAY_ACCESS_KEY_ID") == (NAME, "access-key-id")
      and refs.get("GATEWAY_SECRET_ACCESS_KEY") == (NAME, "secret-access-key"),
      "the auth key comes from the Secret customer-backup-gateway (access-key-id, secret-access-key)")
check(not any(s == "backup-gateway" for s, _ in refs.values()), "it never reads the platform gateway's key")
for var in ("STORE_ACCESS_KEY_ID", "STORE_SECRET_ACCESS_KEY", "CRYPT_PASSWORD", "CRYPT_SALT"):
    check(refs.get(var) == platform_refs.get(var), f"{var} is the platform gateway's own ({refs.get(var)})")
for var in ("STORE_ENDPOINT", "STORE_REGION", "STORE_BUCKET"):
    check(env.get(var, {}).get("value") == platform_env[var]["value"],
          f"{var} is the platform gateway's Flux variable ({platform_env[var]['value']})")
check(set(refs) == {"STORE_ACCESS_KEY_ID", "STORE_SECRET_ACCESS_KEY", "CRYPT_PASSWORD", "CRYPT_SALT",
                    "GATEWAY_ACCESS_KEY_ID", "GATEWAY_SECRET_ACCESS_KEY"}, "no other Secret is read")

generated = yaml.safe_load((ROOT / "ansible/inventory/group_vars/hypervisor/generated_secrets.yml").read_text())
generated = generated["mainbus_generated_secrets"]
entry = [e for e in generated if e.get("name") == NAME]
check(len(entry) == 1 and entry[0].get("file") == "backup/customer-backup-gateway.sops.yaml"
      and entry[0].get("namespace") == "mainbus-backup"
      and entry[0].get("data") == {"access-key-id": {"generate": "password", "length": 24},
                                   "secret-access-key": {"generate": "password", "length": 48}},
      "generated_secrets.yml declares mainbus-backup/customer-backup-gateway in backup/ (applied by backup-secrets), "
      "generated, never copied")
declared = {(e["namespace"], e["name"], k) for e in generated for k in e.get("data", {})}
missing = sorted(f"{s}/{k}" for s, k in refs.values() if ("mainbus-backup", s, k) not in declared)
check(not missing, f"every Secret key the customer gateway reads is a declared generated key {missing or ''}")
check(not any("customer-backup-gateway" in str(v) for e in generated if e.get("name") != NAME
              for v in (e.get("data") or {}).values()),
      "no other generated Secret copies the customer gateway's key (it is handed over, not spread)")
sops = sorted(p.relative_to(ROOT) for p in ROOT.rglob("customer-backup-gateway.sops.yaml") if ".git" not in p.parts)
check(not sops, f"no customer-backup-gateway.sops.yaml in the checkout: the operator's secrets-init writes it {sops or ''}")
# <<< The keys <<<

# >>> The start script, against a stub rclone >>>
script = c.get("command", [None, None, ""])[2]
check(c.get("command", [])[:2] == ["/bin/sh", "-c"], "started by /bin/sh -c")
check("serve s3 backup:customer " in script and "serve s3 backup: " not in script and "backup:customer/" not in script,
      "the script serves backup:customer, never the whole remote backup:")
check("--metrics-addr" not in script, "no metrics listener")
check("${" not in script, "no ${...} in the script, which Flux would substitute")
platform_script = platform_dep["spec"]["template"]["spec"]["containers"][0]["command"][2]
for flags in ("--addr :8080 --vfs-cache-mode off",
              "--multipart-streaming-buffer-limit 64M --multipart-streaming-buffer-total 128M"):
    check(flags in script and flags in platform_script, f"the platform gateway's flags: {flags}")
# On AWS's S3 (ADR-0046) the store's key may not create the bucket: the
# platform gateway's case, the same text, so rclone never asks for it there
# and keeps its own check on every other store.
case_re = re.compile(r'case "\$STORE_ENDPOINT" in\n.*?\n\s*esac', re.S)
case, platform_case = case_re.search(script), case_re.search(platform_script)


def no_check_bucket(endpoint):
    out = subprocess.run(["/bin/sh", "-c", case.group(0) + '\nprintf %s "${RCLONE_CONFIG_STORE_NO_CHECK_BUCKET:-}"'],
                         env={"STORE_ENDPOINT": endpoint, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    return out.stdout


check(case and platform_case and case.group(0) == platform_case.group(0)
      and no_check_bucket("https://s3.eu-west-1.amazonaws.com") == "true"
      and no_check_bucket("https://fsn1.your-objectstorage.com") == ""
      and no_check_bucket("http://garage.local:3900") == "",
      "the platform gateway's no_check_bucket case: set on AWS's S3 only (ADR-0046)")

STUB = """#!/bin/sh
case "$1" in
  obscure) cat >/dev/null; echo obscured ;;
  *) printf 'rclone %s | auth=%s\\n' "$*" "$RCLONE_AUTH_KEY" >> "$STUB_LOG" ;;
esac
"""


def run_script(key_id, secret):
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "rclone"
        stub.write_text(STUB)
        stub.chmod(0o755)
        log = Path(tmp) / "log"
        log.touch()
        env_ = {"PATH": f"{tmp}:/usr/bin:/bin", "HOME": tmp, "STUB_LOG": str(log),
                "STORE_ENDPOINT": "https://store.invalid", "STORE_REGION": "r", "STORE_BUCKET": "b",
                "STORE_ACCESS_KEY_ID": "store-id", "STORE_SECRET_ACCESS_KEY": "store-secret",
                "CRYPT_PASSWORD": "p", "CRYPT_SALT": "s",
                "GATEWAY_ACCESS_KEY_ID": key_id, "GATEWAY_SECRET_ACCESS_KEY": secret}
        r = subprocess.run(["/bin/sh", "-c", script], env=env_, capture_output=True, text=True, timeout=30)
        # The mkdir runs in the background: wait for it a little.
        deadline = time.monotonic() + 5
        while r.returncode == 0 and "mkdir" not in log.read_text() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.1)
        return r, log.read_text().splitlines()


for key_id, secret, what in (("", "", "both values empty"), ("", "test-secret", "the access key id empty"),
                             ("test-id", "", "the secret access key empty")):
    r, calls = run_script(key_id, secret)
    check(r.returncode != 0 and not calls and "refusing" in r.stdout + r.stderr,
          f"refuses to start with {what}, before any rclone runs")

r, calls = run_script("test-id", "test-secret")
check(r.returncode == 0, f"starts with a key (exit {r.returncode})")
mkdirs = [line.split(" | ")[0] for line in calls if line.startswith("rclone mkdir")]
serves = [line for line in calls if line.startswith("rclone serve")]
check(mkdirs == ["rclone mkdir backup:customer"], f"creates backup:customer only ({mkdirs})")
check(len(serves) == 1 and serves[0].split(" | ")[0].startswith("rclone serve s3 backup:customer --addr :8080 ")
      and serves[0].endswith('auth="test-id,test-secret"'),
      "serves backup:customer on :8080, signed with the Secret's two values")
# <<< The start script <<<

# >>> The platform gateway is untouched and apart >>>
platform_docs = docs_of(PLATFORM, recursive=True)
platform_docs = [d for d in platform_docs if d not in cust]
platform_pod_labels = platform_dep["spec"]["template"]["metadata"]["labels"]


def selectors(d):
    spec = d.get("spec") or {}
    out = [spec.get("selector") if d.get("kind") == "Service" else (spec.get("selector") or {}).get("matchLabels")]
    out += [(t.get("labelSelector") or {}).get("matchLabels")
            for t in ((spec.get("template") or {}).get("spec") or {}).get("topologySpreadConstraints", [])]
    return [s for s in out if s]


check(not any(d.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == "backup-gateway" for d in cust)
      and POD_LABELS.get("app.kubernetes.io/name") != "backup-gateway",
      "nothing of the customer gateway is labelled app.kubernetes.io/name: backup-gateway")
check(not any(selects(s, platform_pod_labels) for d in cust for s in selectors(d)),
      "no selector of the customer gateway reaches the platform gateway's pods")
check(not any(selects(s, POD_LABELS) for d in platform_docs for s in selectors(d)),
      "no selector of platform/backup (Service, PDB, Deployment, PodMonitor) reaches the customer gateway's pods")
platform_kust = yaml.safe_load((PLATFORM / "kustomization.yaml").read_text())
check(not any("customer" in str(r) for r in platform_kust.get("resources", [])),
      "platform/backup/kustomization.yaml does not list customer/ (the Kustomization backup never waits for it)")
# <<< The platform gateway <<<

# >>> Flux >>>
layout = docs_in(ROOT / "layouts/base/customer-backup.yaml")
fk = layout[0] if len(layout) == 1 else {}
fspec = fk.get("spec", {})
check(fk.get("kind") == "Kustomization" and fk.get("apiVersion") == "kustomize.toolkit.fluxcd.io/v1"
      and fk["metadata"] == {"name": "customer-backup", "namespace": "flux-system"},
      "layouts/base/customer-backup.yaml is the Flux Kustomization flux-system/customer-backup")
check(fspec.get("path") == "./platform/backup/customer"
      and fspec.get("sourceRef") == {"kind": "GitRepository", "name": "mainbus"},
      "it applies ./platform/backup/customer from the source mainbus")
check(sorted(d["name"] for d in fspec.get("dependsOn", [])) == ["backup-secrets", "namespaces"],
      "it depends on namespaces and backup-secrets, nothing else")
check(fspec.get("wait") is True and fspec.get("prune") is True and fspec.get("timeout") == "5m",
      "wait, prune, timeout 5m")
check((fspec.get("postBuild") or {}).get("substituteFrom") == [{"kind": "ConfigMap", "name": "mainbus-environment"}],
      "it substitutes from the ConfigMap mainbus-environment")
base = yaml.safe_load((ROOT / "layouts/base/kustomization.yaml").read_text())["resources"]
check("customer-backup.yaml" in base and base.index("customer-backup.yaml") == base.index("backup.yaml") + 1,
      "layouts/base/kustomization.yaml lists it right after backup.yaml")
dependents = sorted({d["metadata"]["name"] for f in sorted((ROOT / "layouts").rglob("*.yaml")) for d in docs_in(f)
                     if d.get("kind") == "Kustomization" and d.get("apiVersion", "").startswith("kustomize.toolkit")
                     and any(x.get("name") == "customer-backup" for x in (d.get("spec") or {}).get("dependsOn", []))})
check(not dependents, f"no Flux Kustomization depends on customer-backup {dependents or ''}")
others = sorted({d["metadata"]["name"] for f in sorted((ROOT / "layouts").rglob("*.yaml")) for d in docs_in(f)
                 if d.get("kind") == "Kustomization" and d.get("apiVersion", "").startswith("kustomize.toolkit")
                 and (d.get("spec") or {}).get("path") == "./platform/backup/customer"})
check(others == ["customer-backup"], f"only customer-backup applies ./platform/backup/customer ({others})")
# <<< Flux <<<

# >>> The plugin's permission >>>
rbac = docs_in(ROOT / "platform/barman-cloud/rbac.yaml")
cr = one(rbac, "ClusterRole", "plugin-barman-cloud-customer-credentials")
crb = one(rbac, "ClusterRoleBinding", "plugin-barman-cloud-customer-credentials")
check(cr.get("rules") == [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": ["db-backup"],
                           "verbs": ["get", "list", "watch"]}],
      "the ClusterRole plugin-barman-cloud-customer-credentials: secrets get, list, watch, resourceNames [db-backup] only")
check(crb.get("roleRef") == {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                             "name": "plugin-barman-cloud-customer-credentials"}
      and crb.get("subjects") == [{"kind": "ServiceAccount", "name": "plugin-barman-cloud", "namespace": "cnpg-system"}],
      "bound to cnpg-system/plugin-barman-cloud only")
db_rbac = docs_in(ROOT / "platform/db/backup/plugin-rbac.yaml")
check(one(db_rbac, "Role", "plugin-barman-cloud-credentials")["rules"][0]["verbs"] == cr["rules"][0]["verbs"],
      "the same verbs as the platform database's credentials Role")
db_backup = sorted(f"{d['metadata'].get('namespace')}/{d['metadata']['name']}"
                   for d in docs_of(ROOT / "platform", recursive=True)
                   if d.get("kind") == "Secret" and d.get("metadata", {}).get("name") == "db-backup")
db_backup += [f"{e['namespace']}/{e['name']}" for e in generated if e.get("name") == "db-backup"]
check(not db_backup, f"no Secret named db-backup under platform/ or in the generated secrets {db_backup or ''}")
# <<< The plugin's permission <<<

# >>> Sizing (ADR-0044) >>>
_spec = importlib.util.spec_from_file_location("mainbus_sizing", ROOT / "ansible/filter_plugins/mainbus_sizing.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
res = c.get("resources", {})
want = {("requests", "cpu"): "20m", ("requests", "memory"): "64Mi", ("limits", "memory"): "384Mi"}
check(res == {"requests": {"cpu": "${sizing_backup_customer_gateway_rclone_requests_cpu:=20m}",
                           "memory": "${sizing_backup_customer_gateway_rclone_requests_memory:=64Mi}"},
              "limits": {"memory": "${sizing_backup_customer_gateway_rclone_limits_memory:=384Mi}"}},
      "requests 20m CPU and 64Mi, limit 384Mi, as sizing variables with their defaults (no CPU limit)")
reg = S.scan(str(ROOT))
errors = [e for e in reg.errors if "backup/customer" in e]
check(not errors, f"mainbus_sizing finds no malformed sizing reference there {errors or ''}")
got = {(s, r): reg.default("backup", "customer-gateway-rclone", s, r) for s, r in want}
check(got == want, f"the registry has backup.customer-gateway-rclone with the defaults {want} ({got})")
names = [p for p in S.name_problems(str(ROOT)) if "customer" in p]
check(not names, f"its sizing workload names the container it sizes {names or ''}")
# <<< Sizing <<<

if failures:
    print(f"\n{len(failures)} failed")
    sys.exit(1)
print("\nall passed")
