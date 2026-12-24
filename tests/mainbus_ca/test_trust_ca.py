"""Offline tests of scripts/trust-ca.sh (mainbus trust-ca, trust-ca-remove,
trust-ca-list) and of the CA column of bin/mainbus envs, on stubs only:
certutil keeps a throwaway NSS database as a JSON file, sudo either refuses
everything or runs the command as the test's own user, trust and
update-ca-trust only record their calls, and the system anchors are a
throwaway directory (MAINBUS_TRUST_ANCHORS). The real certutil, trust,
update-ca-trust and sudo are never run, and nothing of this workstation is
read or changed. Part of mainbus test. Checked:
- the CA is added once as "MainBus CA (<env>, <domain>)"; earlier entries of
  the same environment, under that name, of another domain, or under the
  old "MainBus CA (<env>)" and "MainBus local CA (<env>)", are removed;
  another environment's entry stays;
- with sudo the anchor mainbus-ca-<env>.crt is overwritten (0644), the
  manual procedure's mainbus-ca.crt removed and trust extract-compat run;
  without sudo the system store is skipped, its command printed;
- a root with name constraints is shown with them; one without gets the
  warning that names the way to replace it (ADR-0030, "Name constraints");
- -e hlab with a cluster that does not answer (its kubeconfig points at the
  Load Balancer) still trusts the root, and says it did not compare;
- --list names every MainBus entry of both stores with its environment and
  state (current, stale, old name, orphan), and each environment's state;
  --remove takes one environment's entries and anchor away, also an
  orphan's, and leaves the others;
- bin/mainbus envs shows yes, no, stale, nss-only in its CA column;
- an environment name the resolver does not find (bin/mainbus locate), one
  without a domain, or none at all, is refused, and so is a bad name for
  --remove.

The environments local and hlab are a throwaway environment repository,
registered through MAINBUS_REPOS (scripts/mainbus_locate.py).

Needs openssl; without it it is skipped, and said so. Throwaway CAs only:
their keys go to /dev/null.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/trust-ca.sh"
failures = []

# A certutil that keeps the NSS database <dir>/cert9.db as JSON, for the
# options trust-ca.sh and scripts/mainbus_locate.py use (-L, -L -n, -L -n
# -a, -D -n, -A -t -n -i). As NSS does, it files a certificate under the
# nickname its subject already has. It refuses any database outside the
# test's directory.
STUB_CERTUTIL = r'''#!PYTHON
import json, os, re, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["STUB_CERTUTIL_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
def opt(flag):
    return args[args.index(flag) + 1] if flag in args else None
d = opt("-d") or ""
db = Path(d.removeprefix("sql:")).resolve()
if not d.startswith("sql:") or not str(db).startswith(os.environ["STUB_ROOT"] + "/"):
    print(f"stub certutil: refusing database {d!r}, outside the test", file=sys.stderr)
    sys.exit(99)
state = db / "cert9.db"
entries = json.loads(state.read_text()) if state.is_file() else []
def save():
    db.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(entries))
def body(pem):
    return re.sub(r"\s+", "", pem.split("-----BEGIN CERTIFICATE-----")[1].split("-----END CERTIFICATE-----")[0])
nick = opt("-n")
mine = [e for e in entries if e["nick"] == nick]
if "-L" in args and nick is None:
    if not state.is_file():
        print("certutil: function failed: SEC_ERROR_BAD_DATABASE", file=sys.stderr)
        sys.exit(255)
    print("\nCertificate Nickname                                         Trust Attributes")
    print("                                                             SSL,S/MIME,JAR/XPI\n")
    for e in entries:
        print(f"{e['nick']:<60} {e['trust']}")
elif "-L" in args or "-D" in args:
    if not mine:
        print(f"certutil: Could not find cert: {nick}", file=sys.stderr)
        sys.exit(255)
    if "-D" in args:
        entries.remove(mine[0])
        save()
    elif "-a" in args:
        for e in mine:
            print(e["pem"], end="")
    else:
        print(f"Certificate:\n    Subject: {mine[0]['subject']}")
elif "-A" in args:
    pem = Path(opt("-i")).read_text()
    subject = subprocess.run(["openssl", "x509", "-noout", "-subject"], input=pem, capture_output=True, text=True,
                             check=True).stdout.strip()
    same = [e for e in entries if e["subject"] == subject]
    if same:
        nick = same[0]["nick"]
    if not any(e["nick"] == nick and body(e["pem"]) == body(pem) for e in entries):
        entries.append({"nick": nick, "trust": opt("-t"), "pem": pem, "subject": subject})
    save()
else:
    print(f"stub certutil: unexpected {args}", file=sys.stderr)
    sys.exit(98)
'''


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def throwaway_ca(path, cn, constraints=None):
    """A self-signed CA certificate whose key is thrown away at once."""
    ext = ["-addext", "basicConstraints=critical,CA:true", "-addext", "keyUsage=critical,keyCertSign,cRLSign"]
    if constraints:
        ext += ["-addext", f"nameConstraints=critical,{constraints}"]
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-keyout", "/dev/null", "-days", "2", "-subj", f"/O=MainBus/CN={cn}", *ext, "-out", str(path)],
                   check=True, capture_output=True)


def write_stub(path, body):
    path.write_text(body)
    path.chmod(0o755)


class Workstation:
    def __init__(self, sudo=False):
        self.dir = Path(tempfile.mkdtemp(prefix="trust-ca-test-")).resolve()
        self.home = self.dir / "home"
        (self.home / ".pki/nssdb").mkdir(parents=True)
        self.db = self.home / ".pki/nssdb"
        self.anchors = self.dir / "anchors"
        self.anchors.mkdir()
        self.data = self.dir / "data"
        for name, domain in (("local", "local.mainbus.test"), ("hlab", "hlab.mainbus.test"), ("nodomain", "")):
            inv = self.data / "environments" / name / "inventory"
            inv.mkdir(parents=True)
            (inv.parent / ".secrets").mkdir()
            # A release, so the resolver names its pinned tools (bin_dir).
            (inv / "environment.yml").write_text("---\nall:\n  vars:\n    mainbus_env:\n      release: v0.1.0\n"
                                                 + (f"      domain: {domain}\n" if domain else ""))
        self.stubs = self.dir / "stubs"
        self.stubs.mkdir()
        self.logs = {n: self.dir / f"{n}.log" for n in ("sudo", "trust", "update-ca-trust", "certutil")}
        if sudo:
            # Runs the command as this user: the anchors are the test's.
            write_stub(self.stubs / "sudo", f'#!/bin/sh\necho "$*" >> "{self.logs["sudo"]}"\n'
                       '[ "$1" = -n ] && shift\nexec "$@"\n')
        else:
            # Refuses everything, so `sudo -n true` fails and nothing else runs.
            write_stub(self.stubs / "sudo", f'#!/bin/sh\necho "$*" >> "{self.logs["sudo"]}"\nexit 1\n')
        for name in ("trust", "update-ca-trust"):
            write_stub(self.stubs / name, f'#!/bin/sh\necho "$*" >> "{self.logs[name]}"\n')
        write_stub(self.stubs / "certutil", STUB_CERTUTIL.replace("#!PYTHON", "#!" + sys.executable, 1))

    def secrets(self, env_name):
        return self.data / "environments" / env_name / ".secrets"

    def kubectl_unreachable(self, env_name):
        """A kubectl that cannot reach the API, where the script looks for
        the environment's pinned one (scripts/tools-bin.sh, the resolver's
        bin_dir), and a kubeconfig for it."""
        found = subprocess.run([str(ROOT / "scripts/tools-bin.sh"), env_name], capture_output=True, text=True,
                               env=dict(os.environ, HOME=str(self.home), MAINBUS_REPOS=str(self.data)), check=True)
        k = Path(found.stdout.strip()) / "kubectl"
        k.parent.mkdir(parents=True)
        k.write_text("#!/bin/sh\necho 'Unable to connect to the server: dial tcp 203.0.113.10:6443: i/o timeout' >&2\n"
                     "exit 1\n")
        k.chmod(0o755)
        (self.secrets(env_name) / "kubeconfig").write_text("apiVersion: v1\nkind: Config\n")

    def env(self):
        env = dict(os.environ, HOME=str(self.home), PATH=f"{self.stubs}:{os.environ['PATH']}",
                   MAINBUS_REPOS=str(self.data), MAINBUS_TRUST_ANCHORS=str(self.anchors), STUB_ROOT=str(self.dir),
                   STUB_CERTUTIL_LOG=str(self.logs["certutil"]))
        for k in ("MAINBUS_ENV", "MAINBUS_ENV_DIR", "MAINBUS_SECRETS_DIR", "MAINBUS_DATA_ROOT"):
            env.pop(k, None)
        return env

    def run(self, *args):
        return subprocess.run([str(SCRIPT), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=self.env(), check=False)

    def envs_ca(self):
        """The CA column of bin/mainbus envs, per environment."""
        r = subprocess.run([str(ROOT / "bin/mainbus"), "envs"], capture_output=True, text=True, env=self.env(),
                           check=False)
        lines = r.stdout.splitlines()
        return {ln.split()[0]: ln.split()[-1] for ln in lines[1:] if ln.split()}

    def log(self, name):
        return self.logs[name].read_text().splitlines() if self.logs[name].exists() else []

    def entries(self):
        state = self.db / "cert9.db"
        return json.loads(state.read_text()) if state.is_file() else []

    def nicknames(self):
        return sorted(e["nick"] for e in self.entries())

    def pem(self, nick):
        return [e["pem"] for e in self.entries() if e["nick"] == nick]

    def add(self, nick, pem_path):
        subprocess.run([str(self.stubs / "certutil"), "-A", "-d", f"sql:{self.db}", "-t", "C,,", "-n", nick, "-i", str(pem_path)],
                       env=self.env(), check=True)


def body(text):
    return "".join(text.split("-----BEGIN CERTIFICATE-----")[1].split("-----END CERTIFICATE-----")[0].split())


def same_cert(a, b):
    return body(a) == body(b)


def test_constrained_and_replacing():
    w = Workstation()
    try:
        crt = w.secrets("local") / "mainbus-ca.crt"
        throwaway_ca(crt, "MainBus local root CA", "permitted;DNS:local.mainbus.test,excluded;IP:0.0.0.0/0.0.0.0")
        # What earlier runs left: the two old names, the current one under
        # another domain, each with an older CA of this environment, and
        # another environment's CA.
        for i, nick in enumerate(("MainBus local CA (local)", "MainBus CA (local)",
                                  "MainBus CA (local, old.mainbus.test)")):
            throwaway_ca(w.dir / f"old{i}.crt", f"MainBus local old CA {i}")
            w.add(nick, w.dir / f"old{i}.crt")
        throwaway_ca(w.dir / "hlab.crt", "MainBus hlab root CA")
        w.add("MainBus CA (hlab, hlab.mainbus.test)", w.dir / "hlab.crt")
        r = w.run("local")
        check(r.returncode == 0, f"trust-ca local: succeeds ({r.stderr.strip()[-300:]})")
        check("Name constraints: signs only for DNS:local.mainbus.test" in r.stdout and "WARNING" not in r.stdout,
              "trust-ca: a constrained root is shown with its constraints, no warning")
        want = ["MainBus CA (hlab, hlab.mainbus.test)", "MainBus CA (local, local.mainbus.test)"]
        check(w.nicknames() == want, f"trust-ca: one entry per environment, named with its domain, the old names "
              f"and the other domain's gone ({w.nicknames()})")
        check(len(w.pem(want[1])) == 1 and same_cert(w.pem(want[1])[0], crt.read_text()),
              "trust-ca: the local entry is the current root")
        check(same_cert(w.pem(want[0])[0], (w.dir / "hlab.crt").read_text()),
              "trust-ca: the other environment's entry is untouched")
        check(all(c[c.index("-d") + 1] == f"sql:{w.db}" for c in map(json.loads, w.log("certutil"))),
              "trust-ca: certutil only ever on sql:$HOME/.pki/nssdb")
        check("System store skipped (no sudo here)" in r.stdout and "mainbus-ca-local.crt" in r.stdout
              and w.log("sudo") == ["-n true"] and not w.log("trust") and not list(w.anchors.iterdir()),
              "trust-ca: without sudo the system store is skipped, its command printed, nothing else run as root")
        r = w.run("local")
        check(r.returncode == 0 and w.nicknames() == want, "trust-ca: a second run leaves one entry")
    finally:
        shutil.rmtree(w.dir, ignore_errors=True)


def test_system_store():
    w = Workstation(sudo=True)
    try:
        crt = w.secrets("local") / "mainbus-ca.crt"
        throwaway_ca(crt, "MainBus local root CA", "permitted;DNS:local.mainbus.test")
        throwaway_ca(w.anchors / "mainbus-ca-local.crt", "MainBus local old CA")
        throwaway_ca(w.anchors / "mainbus-ca-hlab.crt", "MainBus hlab root CA")
        throwaway_ca(w.anchors / "mainbus-ca.crt", "MainBus manual CA")
        r = w.run("local")
        anchor = w.anchors / "mainbus-ca-local.crt"
        check(r.returncode == 0 and same_cert(anchor.read_text(), crt.read_text())
              and anchor.stat().st_mode & 0o777 == 0o644,
              f"trust-ca with sudo: the anchor is overwritten with the root, mode 0644 ({r.stderr.strip()[-300:]})")
        check(not (w.anchors / "mainbus-ca.crt").exists() and (w.anchors / "mainbus-ca-hlab.crt").exists(),
              "trust-ca with sudo: the manual procedure's mainbus-ca.crt is removed, another environment's kept")
        check(w.log("trust") == ["extract-compat"] and not w.log("update-ca-trust"),
              f"trust-ca with sudo: trust extract-compat once {w.log('trust')} {w.log('update-ca-trust')}")
        check(w.envs_ca().get("local") == "yes" and w.envs_ca().get("hlab") == "unknown",
              f"envs: CA yes for local, unknown for hlab, trusted but without its root here {w.envs_ca()}")
    finally:
        shutil.rmtree(w.dir, ignore_errors=True)


def test_unconstrained_hlab_unreachable():
    w = Workstation()
    try:
        throwaway_ca(w.secrets("hlab") / "mainbus-ca.crt", "MainBus hlab root CA")
        w.kubectl_unreachable("hlab")
        r = w.run("hlab")
        check(r.returncode == 0, f"trust-ca hlab: succeeds with the cluster unreachable ({r.stderr.strip()})")
        check("WARNING: this root CA has no name constraints" in r.stdout and "ADR-0030" in r.stdout
              and "bin/mainbus up hlab -e env_secrets_allow_new_ca=true" in r.stdout
              and "mainbus trust-ca -e hlab" in r.stdout and "mainbus-ca.key.age.unconstrained" in r.stdout,
              "trust-ca: an unconstrained root gets the warning, with the way to replace it")
        check("Cluster not reachable" in r.stdout, "trust-ca hlab: says it did not compare with the cluster")
        check(w.nicknames() == ["MainBus CA (hlab, hlab.mainbus.test)"],
              f"trust-ca hlab: trusted as MainBus CA (hlab, hlab.mainbus.test) ({w.nicknames()})")
        check(w.envs_ca().get("hlab") == "nss-only" and w.envs_ca().get("local") == "no",
              f"envs: CA nss-only for hlab without its anchor, no for local {w.envs_ca()}")
    finally:
        shutil.rmtree(w.dir, ignore_errors=True)


def test_list_and_remove():
    w = Workstation(sudo=True)
    try:
        crt = w.secrets("local") / "mainbus-ca.crt"
        throwaway_ca(crt, "MainBus local root CA", "permitted;DNS:local.mainbus.test")
        throwaway_ca(w.secrets("hlab") / "mainbus-ca.crt", "MainBus hlab root CA")
        r = w.run("local")
        check(r.returncode == 0, f"list: local trusted first ({r.stderr.strip()[-300:]})")
        # hlab: an old name, and an anchor of another CA; gone: in no
        # registered repository.
        throwaway_ca(w.dir / "hlab-old.crt", "MainBus hlab old CA")
        w.add("MainBus CA (hlab)", w.dir / "hlab-old.crt")
        shutil.copy(w.dir / "hlab-old.crt", w.anchors / "mainbus-ca-hlab.crt")
        throwaway_ca(w.dir / "gone.crt", "MainBus gone root CA")
        w.add("MainBus CA (gone, gone.mainbus.test)", w.dir / "gone.crt")
        # Another subject: NSS files a certificate under the nickname its
        # subject has already.
        throwaway_ca(w.dir / "gone-old.crt", "MainBus gone old CA")
        w.add("MainBus local CA (gone)", w.dir / "gone-old.crt")
        shutil.copy(w.dir / "gone.crt", w.anchors / "mainbus-ca-gone.crt")
        throwaway_ca(w.dir / "other.crt", "Someone else's CA")
        w.add("Someone else", w.dir / "other.crt")
        sudo_before, nss_before = len(w.log("sudo")), w.entries()
        r = w.run("--list")
        rows = {(ln.split()[0], " ".join(ln.split()[1:])) for ln in r.stdout.splitlines() if ln.split()}

        def row(store, entry, env, state):
            return any(s == store and rest.startswith(f"{entry} {env} {state}") for s, rest in rows)
        check(r.returncode == 0 and row("nss", "MainBus CA (local, local.mainbus.test)", "local", "current")
              and row("system", "mainbus-ca-local.crt", "local", "current"),
              f"list: local's entry and anchor are current {r.stdout} {r.stderr[-300:]}")
        check(row("nss", "MainBus CA (hlab)", "hlab", "old name: mainbus trust-ca -e hlab")
              and row("system", "mainbus-ca-hlab.crt", "hlab", "stale: another CA than"),
              "list: hlab's old nickname and stale anchor are named, with mainbus trust-ca")
        check(row("nss", "MainBus CA (gone, gone.mainbus.test)", "gone", "ORPHAN")
              and row("nss", "MainBus local CA (gone)", "gone", "ORPHAN")
              and row("system", "mainbus-ca-gone.crt", "gone", "ORPHAN")
              and "1 orphan(s)" in r.stderr and "mainbus trust-ca-remove -e gone" in r.stderr,
              f"list: the orphan's entries are flagged, with mainbus trust-ca-remove {r.stderr[-300:]}")
        check("Someone else" not in r.stdout, "list: entries that are not MainBus's are left out")
        envs = {ln.split(None, 1)[0]: ln.split(None, 1)[1] for ln in r.stdout.splitlines() if len(ln.split()) > 1}
        check(envs.get("local") == "yes" and envs.get("hlab") == "stale: mainbus trust-ca -e hlab"
              and "gone" not in envs,
              "list: each environment's state, as envs shows it")
        check(len(w.log("sudo")) == sudo_before and w.entries() == nss_before,
              "list: changes nothing, no sudo")
        check(w.envs_ca().get("hlab") == "stale", f"envs: CA stale for hlab {w.envs_ca()}")

        trust_before = len(w.log("trust"))
        r = w.run("--remove", "gone")
        check(r.returncode == 0 and w.nicknames() == ["MainBus CA (hlab)", "MainBus CA (local, local.mainbus.test)",
                                                      "Someone else"]
              and not (w.anchors / "mainbus-ca-gone.crt").exists()
              and (w.anchors / "mainbus-ca-local.crt").exists() and len(w.log("trust")) == trust_before + 1,
              f"remove: the orphan's entries and anchor go, the others stay ({w.nicknames()} {r.stderr[-300:]})")
        r = w.run("--list")
        check(r.returncode == 0 and "ORPHAN" not in r.stdout and "orphan" not in r.stderr,
              "list: no orphan after the remove")
        r = w.run("--remove", "local")
        check(r.returncode == 0 and "MainBus CA (local, local.mainbus.test)" not in w.nicknames()
              and not (w.anchors / "mainbus-ca-local.crt").exists() and crt.exists()
              and w.envs_ca().get("local") == "no",
              "remove: a registered environment's CA goes too, its root stays in .secrets")
        r = w.run("--remove", "local")
        check(r.returncode == 0 and "NSS: no entry of local." in r.stdout
              and "System store: no " in r.stdout, f"remove: a second time says there is nothing {r.stdout}")
    finally:
        shutil.rmtree(w.dir, ignore_errors=True)
    w = Workstation()
    try:
        throwaway_ca(w.anchors / "mainbus-ca-gone.crt", "MainBus gone root CA")
        r = w.run("--remove", "gone")
        check(r.returncode == 0 and "System store skipped (no sudo here)" in r.stdout
              and "sudo rm -f " in r.stdout and (w.anchors / "mainbus-ca-gone.crt").exists()
              and w.log("sudo") == ["-n true"],
              f"remove without sudo: the anchor's removal is printed, not run {r.stdout}")
    finally:
        shutil.rmtree(w.dir, ignore_errors=True)


def test_refusals():
    w = Workstation()
    try:
        for args, says in ((["../local"], "Not an environment name"), (["nonexistent"], "No such environment"),
                           (["Local"], "Not an environment name"), ([""], "needs the environment by name"),
                           ([], "needs the environment by name"), (["nodomain"], "names no domain"),
                           (["--remove"], "--remove needs the environment by name"),
                           (["--remove", "../x"], "Not an environment name"),
                           (["--list", "local"], "takes no environment")):
            r = w.run(*args)
            check(r.returncode == 2 and says in r.stderr and w.nicknames() == [],
                  f"trust-ca: {args!r} is refused, nothing trusted {r.stderr.strip()[-200:]}")
        r = w.run("local")
        check(r.returncode == 1 and "No root CA" in r.stderr and w.nicknames() == [],
              "trust-ca: no root CA file is refused, nothing trusted")
    finally:
        shutil.rmtree(w.dir, ignore_errors=True)


def main():
    if not shutil.which("openssl"):
        print("SKIP trust-ca tests: no openssl")
        return
    test_constrained_and_replacing()
    test_system_store()
    test_unconstrained_hlab_unreachable()
    test_list_and_remove()
    test_refusals()
    if failures:
        print(f"\n{len(failures)} trust-ca check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
