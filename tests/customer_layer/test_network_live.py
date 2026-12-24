"""The offline parts of tests/customer_layer/network_live.py: the stage it
refuses, how a closed case and its control probe make a verdict, the
nslookup parsing, the node choice, and the objects it creates against the
customer namespace policies' requirements. No cluster."""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import network_live as nl  # noqa: E402

ROOT = Path(__file__).parents[2]
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def env(stage=None):
    e = {"release": "v0.1.0", **({"stage": stage} if stage is not None else {})}
    return {"all": {"vars": {"mainbus_env": e}}}


# --- Stage (ADR-0027) ---------------------------------------------------------
check(nl.stage_of(env("lab")) == "lab" and nl.stage_of(env("pre")) == "pre", "the stage is read from mainbus_env")
check(nl.stage_of(env()) == "prod" and nl.stage_of(env("")) == "prod" and nl.stage_of({}) == "prod"
      and nl.stage_of(None) == "prod", "a missing or empty stage is prod, as bin/mainbus reads it")
check(nl.stage_refusal("x", "lab") is None and nl.stage_refusal("x", "pre") is None, "lab and pre run")
r = nl.stage_refusal("cust", "prod")
check(r is not None and "stage 'prod'" in r and "cust" in r, "prod is refused, naming the environment and stage")
check(nl.stage_refusal("x", "staging") is not None, "an unknown stage is refused")
# The libvirt sample (examples/, tests/README.md "The samples"): a lab.
lab = yaml.safe_load((ROOT / "examples/environments/libvirt-sample/inventory/environment.yml").read_text())
check(nl.stage_refusal("libvirt-sample", nl.stage_of(lab)) is None, "a lab, the libvirt sample, may run it")

# --- Verdicts -------------------------------------------------------------------
check(nl.verdict("closed", "closed", "open", paired=True) == (True, "closed, boundary proven"),
      "closed from the customer, open from the control pod: boundary proven")
ok, note = nl.verdict("closed", "closed", "closed", paired=True)
check(ok and "not proven (closed by its own policy)" in note,
      "closed from both: passes, not proven (closed by its own policy)")
ok, note = nl.verdict("closed", "closed", "error (x)", paired=True)
check(ok and "not proven" in note and "boundary proven" not in note, "a failed control probe proves nothing")
check(nl.verdict("closed", "open", "open", paired=True)[0] is False, "open from the customer where closed: fails")
check(nl.verdict("open", "closed")[0] is False and nl.verdict("open", "open") == (True, "open"),
      "an open case passes only when open")
check(nl.verdict("closed", "error (x)", "open", paired=True)[0] is False, "a failed customer probe fails the case")
check(nl.verdict("closed", "closed") == (True, "closed"), "an unpaired closed case passes without a claim")

# --- nslookup ----------------------------------------------------------------
BUSYBOX = """Server:\t\t10.43.0.10
Address:\t10.43.0.10:53

Name:\tauth.local.mainbus.test
Address: 10.43.0.44

"""
check(nl.nslookup_addresses(BUSYBOX) == ["10.43.0.44"], "busybox nslookup: the answer, not the server")
check(nl.nslookup_addresses("Server: 10.43.0.10\nAddress 1: 10.43.0.10 kube-dns\n\nName: x\nAddress 1: 10.43.0.44 x\n")
      == ["10.43.0.44"], "older busybox's 'Address 1:' form")
check(nl.nslookup_addresses("Server: 10.43.0.10\nAddress: 10.43.0.10:53\n\n** server can't find x: NXDOMAIN\n")
      == [], "NXDOMAIN: no answer")

# --- Traefik's vpn entrypoint and authentik (exception vpn-entrypoint) ------------
cases = nl.open_cases("10.43.0.44", "10.77.0.12")
vpn_cases = [c for c in cases if c.host == "10.43.0.44"]
check(len(vpn_cases) == 1 and vpn_cases[0].want == "open" and vpn_cases[0].port == 443
      and all(c.want == "open" for c in cases),
      "traefik-vpn:443 is expected open from a customer pod")
policy = yaml.safe_load((ROOT / "platform/customer-namespaces/policy/network.yaml").read_text())
check(any(r.get("name") == "vpn-entrypoint" and r.get("action") == "Pass" for r in policy["spec"]["egress"]),
      "the boundary the tool expects open has its exception vpn-entrypoint")

# --- The customer backup gateway (exception customer-backup-gateway, ADR-0045) ---
gw = ("mainbus-backup", "customer-backup-gateway")
open_gw, missing = nl.exception_cases({gw})
check(len(open_gw) == 1 and not missing and open_gw[0].want == "open" and not open_gw[0].paired
      and open_gw[0].host == "customer-backup-gateway.mainbus-backup.svc" and open_gw[0].port == 8080
      and "customer-backup-gateway" in open_gw[0].msg,
      "the customer backup gateway's Service is expected open on 8080 from a customer pod")
check(nl.exception_cases(set()) == ([], ["Service mainbus-backup/customer-backup-gateway:8080"]),
      "without a ready customer gateway (no Service, or before mainbus secrets-init) the case is skipped, not failed")
check(("mainbus-backup", "backup-gateway", 8080) in nl.PLATFORM_SERVICES
      and not any(name == "customer-backup-gateway" for _, name, _ in nl.PLATFORM_SERVICES),
      "the platform's backup gateway stays a closed case; the customer's is not among the closed ones")
rules = {r.get("name"): r for r in policy["spec"]["egress"]}
check({rule for *_, rule in nl.EXCEPTION_SERVICES} <= set(rules)
      and all(rules[rule]["action"] == "Pass" for *_, rule in nl.EXCEPTION_SERVICES)
      and rules["customer-backup-gateway"]["protocols"] == [{"destinationNamedPort": "s3"}],
      "every exception the tool expects open is a Pass rule of the boundary (customer-backup-gateway: port s3)")
source_live_nl = (Path(__file__).parent / "network_live.py").read_text()
check("cases, missing = exception_cases(ready)" in source_live_nl
      and 'counts["skipped"] += 1' in source_live_nl.split("cases, missing = exception_cases(ready)", 1)[-1][:200],
      "the tool probes the exceptions' Services with a ready endpoint and counts the others as skipped")

url = nl.discovery_url("local.mainbus.test")
check(url == "https://auth.local.mainbus.test/application/o/kubernetes/.well-known/openid-configuration"
      and (ROOT / f"platform/authentik/blueprints/{nl.DISCOVERY_APPLICATION}.yaml").is_file(),
      "the discovery document is the API server's application's, which every installation has")
cmd = nl.discovery_command(url)
check(cmd[0] == "timeout" and "wget" in cmd and cmd[-1] == url and "-O" in cmd,
      "the discovery document is fetched with busybox wget to stdout, under a timeout")
WGET = ('{"issuer":"https://auth.local.mainbus.test/application/o/kubernetes/","jwks_uri":"x"}'
        "wget: note: TLS certificate validation not implemented\n")
check(nl.discovery_issuer(WGET) == "https://auth.local.mainbus.test/application/o/kubernetes/",
      "the issuer is read from wget's output, its stderr note after the document")
check(nl.discovery_issuer("wget: bad address 'auth.x'\n") is None and nl.discovery_issuer("{not json") is None
      and nl.discovery_issuer("[1]") is None and nl.discovery_issuer('{"no": "issuer"}') is None,
      "no document, broken JSON or no issuer: none")

# --- Nodes ---------------------------------------------------------------------


def node(name, ready="True", unschedulable=False):
    return {"metadata": {"name": name}, "spec": {"unschedulable": unschedulable} if unschedulable else {},
            "status": {"conditions": [{"type": "Ready", "status": ready}]}}


check(nl.pick_nodes({"items": [node("n3"), node("n1"), node("n2", ready="False"), node("n4", unschedulable=True)]})
      == ["n1", "n3"], "only Ready, schedulable nodes, sorted")

# --- Objects, against the policies' requirements --------------------------------
ns = nl.namespace_doc(nl.NS_A)
check(nl.SAME_NAMESPACE_ONLY["metadata"]["name"] == nl.SAME_NAMESPACE_ONLY_NAME
      and nl.SAME_NAMESPACE_ONLY_NAME.startswith("mainbus-"),
      "the test's own NetworkPolicy is named mainbus-*, as every policy MainBus creates")
check(nl.NS_A.startswith("c-") and nl.NS_B.startswith("c-") and len(nl.NS_A) <= 42,
      "the throwaway namespaces have customer names")
check(ns["metadata"]["labels"]["mainbus.hardstaq.com/layer"] == "customer"
      and ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"
      and ns["metadata"]["labels"]["pod-security.kubernetes.io/warn"] == "restricted"
      and ns["metadata"]["annotations"] == {"kustomize.toolkit.fluxcd.io/prune": "disabled"}
      and ns["metadata"]["labels"]["mainbus.hardstaq.com/test"] == "network-live",
      "the namespace carries what mainbus-customer-namespace requires, and the test's label")
cn = lab["all"]["vars"]["mainbus_env"]["customer_namespaces"]
q, lr = nl.quota_docs(nl.NS_A, cn)
example = {d["kind"]: d for f in sorted((ROOT / "platform/forgejo/customer-objects/example").glob("*.yaml"))
           for d in yaml.safe_load_all(f.read_text()) if d}
check(q["metadata"]["name"] == example["ResourceQuota"]["metadata"]["name"] == "customer-quota"
      and set(q["spec"]["hard"]) == set(example["ResourceQuota"]["spec"]["hard"])
      and q["spec"]["hard"]["requests.cpu"] == str(cn["quota"]["cpu"])
      and q["spec"]["hard"]["services.nodeports"] == "0",
      "the quota has the example's name and keys, at the environment's defaults")
check(lr["metadata"]["name"] == example["LimitRange"]["metadata"]["name"] == "customer-limits"
      and lr["spec"]["limits"][0]["defaultRequest"] == {"cpu": cn["container"]["cpu"],
                                                         "memory": cn["container"]["memory"]},
      "the limits have the example's name and shape")
pod = nl.pod_doc(nl.NS_A, "nt-a", "node-1", nl.DEFAULT_IMAGE)
sc = pod["spec"]["containers"][0]["securityContext"]
check(pod["spec"]["nodeName"] == "node-1" and "priorityClassName" not in pod["spec"]
      and sc["runAsNonRoot"] and sc["allowPrivilegeEscalation"] is False and sc["capabilities"] == {"drop": ["ALL"]}
      and sc["seccompProfile"] == {"type": "RuntimeDefault"} and "/tmp/www" in pod["spec"]["containers"][0]["command"][2]
      and "@" not in nl.DEFAULT_IMAGE.split("/")[-1] and nl.DEFAULT_IMAGE.split(":")[-1] != "latest",
      "the probe pod is pinned to its node, names no class, is restricted, serves from /tmp, a tagged image")
ext = nl.external_ip_service_doc(nl.NS_A, "nt-external", "10.43.0.44")
check(ext["metadata"]["namespace"] == nl.NS_A and ext["spec"]["externalIPs"] == ["10.43.0.44"]
      and "externalIPs" not in nl.service_doc(nl.NS_A, "x")["spec"]
      and ext["metadata"]["labels"]["mainbus.hardstaq.com/test"] == "network-live",
      "the externalIPs probe is a customer Service claiming the given address; the test's own Services claim none")
check(nl.external_ip_verdict(1, 'ValidatingAdmissionPolicy "mainbus-customer-services" ... denied request') == (
          True, "refused by mainbus-customer-services")
      and nl.external_ip_verdict(0, "service/nt-external serverside-applied (server dry run)")[0] is False
      and nl.external_ip_verdict(1, "Error from server (Forbidden): services is forbidden")[0] is False,
      "the externalIPs case passes only when mainbus-customer-services refuses it, not on admission or another refusal")
source_live = (Path(__file__).parent / "network_live.py").read_text()
check("k.apply([external_ip_service_doc(NS_A, \"nt-external\", address)], dry=True)" in source_live
      and source_live.count("external_ip_service_doc(") == 2,
      "the externalIPs Service is only ever sent as a server dry run")

# --- The host lock, as bin/mainbus takes it (flock on <dir>/mainbus-<env>.lock) ---
with tempfile.TemporaryDirectory() as d:
    os.environ["MAINBUS_LOCK_DIR"] = d
    fd = nl.hold_lock("x")
    held = subprocess.run(["flock", "--nonblock", str(Path(d) / "mainbus-x.lock"), "true"], check=False)
    second = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                             "import network_live as nl; nl.hold_lock('x')", str(Path(__file__).parent)],
                            capture_output=True, text=True, check=False)
    check(held.returncode != 0 and second.returncode != 0 and "Another mainbus run" in second.stderr
          and "test-customer-network" in second.stderr,
          "the lock is held for the run: flock(1) and a second run are refused, naming the holder")
    os.close(fd)
    check(subprocess.run(["flock", "--nonblock", str(Path(d) / "mainbus-x.lock"), "true"]).returncode == 0,
          "and free again once released")

    # Under the run that holds the lock (mainbus test-full, whose phase this
    # is): this process plays bin/mainbus, holding the lock and named in it.
    lock = Path(d) / "mainbus-x.lock"
    holder = os.open(lock, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    named = f"pid {os.getpid()}, mainbus test-full, by someone, from here, since then\n"
    lock.write_text(named)
    child = [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
             "import network_live as nl; print(nl.hold_lock('x'))", str(Path(__file__).parent)]
    run = {k: v for k, v in os.environ.items() if k not in ("MAINBUS_LOCK_ENV", "MAINBUS_LOCK_PID")}
    under = subprocess.run(child, capture_output=True, text=True, check=False,
                           env=dict(run, MAINBUS_LOCK_ENV="x", MAINBUS_LOCK_PID=str(os.getpid())))
    other = subprocess.run(child, capture_output=True, text=True, check=False,
                           env=dict(run, MAINBUS_LOCK_ENV="y", MAINBUS_LOCK_PID=str(os.getpid())))
    check(under.returncode == 0 and under.stdout.strip() == "None" and "Under run " in under.stderr
          and lock.read_text() == named and other.returncode != 0 and "Another mainbus run" in other.stderr,
          "under the run holding the lock (mainbus test-full) it runs under that one's and leaves the lock file as"
          f" it is; another environment's run is refused {under.stderr.strip()[-200:]}")
    os.close(holder)


# --- The cleanup at the end: under mainbus test-full it waits until its
# namespaces and the control pod are gone, as the next phase is a drill,
# and says what is still there ---
class FakeCluster:
    """The three objects, labelled as the test labels them; a delete removes
    one unless it is in stuck (a namespace that stays Terminating) or in
    late (gone only from its second read after the wait on); a read of one
    in unreadable fails."""

    def __init__(self, stuck=(), late=(), unreadable=()):
        self.calls = []
        self.there = {"pod", "c-netcheck-a", "c-netcheck-b"}
        self.stuck, self.late, self.unreadable = set(stuck), set(late), set(unreadable)
        self.reads = {}

    def run(self, *args, timeout=None):
        self.calls.append(args)
        name = "pod" if "pod" in args else args[2] if args[1] == "namespace" else ""
        if args[0] == "get":
            if "--ignore-not-found" in args:
                if name in self.unreadable:
                    return 1, "Unable to connect to the server"
                self.reads[name] = self.reads.get(name, 0) + 1
                if name in self.late and self.reads[name] > 1:
                    self.there.discard(name)
                return 0, (f"x/{name}" if name in self.there else "")
            if name not in self.there:
                return 1, "NotFound"
            return 0, json.dumps({"metadata": {"labels": {"mainbus.hardstaq.com/test": "network-live"}}})
        if args[0] == "delete" and name not in self.stuck | self.late:
            self.there.discard(name)
        return 0, ""


for wait in (True, False):
    fake = FakeCluster()
    got = nl.cleanup(fake, "mainbus-monitoring", wait=wait)
    deleted = [c for c in fake.calls if c[0] == "delete"]
    waited = [c for c in fake.calls if "wait" in c]
    check(len(deleted) == 3 and (len(waited) == 3 if wait else not waited) and got == ([], [])
          and nl.cleanup_problem(*got) == "",
          f"cleanup(wait={wait}) deletes the control pod and both namespaces"
          f"{' and waits until they are gone' if wait else ' without waiting'} {waited} {got}")
fake = FakeCluster(late={"c-netcheck-a"})
got = nl.cleanup(fake, "mainbus-monitoring", settle=5, poll=0)
check(got == ([], []) and fake.reads["c-netcheck-a"] == 2,
      f"after the wait it reads again until what was still there is gone {got} {fake.reads}")
fake = FakeCluster(stuck={"c-netcheck-b"}, unreadable={"pod"})
got = nl.cleanup(fake, "mainbus-monitoring", settle=0, poll=0)
problem = nl.cleanup_problem(*got)
check(got == (["namespace c-netcheck-b"], ["pod mainbus-monitoring/netcheck-control"])
      and problem == "still there after the wait: namespace c-netcheck-b; could not read (so not known to be gone):"
      " pod mainbus-monitoring/netcheck-control",
      f"what is still there and what could not be read are told apart {got} {problem}")
source = (Path(__file__).parent / "network_live.py").read_text()
check("problem = cleanup_problem(*cleanup(k, ctl_ns, wait=_lock is None))" in source
      and "sys.exit(1 if failures or problem else 0)" in source
      and 'problem = cleanup_problem(*cleanup(k, ctl_ns))\n    if problem:\n        sys.exit(' in source,
      "the cleanup at the end waits when it runs under mainbus test-full's lock (hold_lock gave None), and"
      " what is not known to be gone fails the run; the cleanup at the start exits on it, also run alone")

sys.exit(1 if failures else 0)
