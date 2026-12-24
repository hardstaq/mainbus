"""Offline tests of scripts/mainbus-ca.sh, the root kept outside the cluster
and the intermediate cert-manager signs with (ADR-0030,
platform/mainbus-ca/README.md). Part of mainbus test.

Everything runs in a throwaway secrets directory with a throwaway age key
and a private TMPDIR. Checked:
- root creates mainbus-ca.crt (ECDSA P-256, 10 years, CA:true, the marker
  OU) and mainbus-ca.key.age, age-armored; a second run changes nothing;
- no private key in clear is left anywhere: not in the secrets directory,
  not in TMPDIR (which must stay empty);
- root refuses a key without its certificate, and a certificate that is not
  the key's;
- intermediate prints a Secret cert-manager/mainbus-ca: tls.crt the
  intermediate (P-256, 1 year, CA:true, pathlen 0, signed by the root) then
  the root, tls.key its key, ca.crt the root;
- check: current for that Secret; renew when it is missing, expires within
  the threshold, comes from another root (today's in-cluster CA), or has
  another ca.crt;
- name constraints (ADR-0030, "Name constraints"): the root and the
  intermediate carry them, critical, permitted DNS <domain>, every IP
  address excluded; openssl verify accepts a leaf for the domain, a name
  under it and a wildcard under it, and refuses a name outside, a name
  that only ends in the same letters, and an IP address, both for a leaf
  the root signs itself and one the intermediate signs;
- a root made before the constraints is kept ("unchanged, no name
  constraints"), its new intermediates are constrained, and an intermediate
  without them or for another domain is renewed; a constrained root under
  another MAINBUS_DOMAIN, or no valid MAINBUS_DOMAIN, is refused.

Needs the pinned age and age-keygen in ~/.cache/mainbus/bin/<release> (mainbus tools) and
openssl; without them it is skipped, and said so.
"""

import base64
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/mainbus-ca.sh"
# The pinned tools of the newest release, which mainbus test exports as
# MAINBUS_BIN (scripts/tools-bin.sh, also when run by hand).
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
AGE, AGE_KEYGEN = BIN / "age", BIN / "age-keygen"
DOMAIN = "test.mainbus.test"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def openssl(*args, stdin=None):
    return subprocess.run(["openssl", *args], input=stdin, capture_output=True, check=False).stdout.decode()


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-ca-test-"))
        self.secrets = self.dir / "secrets"
        self.secrets.mkdir(mode=0o700)
        self.tmp = self.dir / "tmp"
        self.tmp.mkdir(mode=0o700)
        subprocess.run([str(AGE_KEYGEN), "-o", str(self.secrets / "age.key")], check=True, capture_output=True)
        self.crt = self.secrets / "mainbus-ca.crt"
        self.key = self.secrets / "mainbus-ca.key.age"

    def run(self, *args, stdin="", **extra):
        env = dict(os.environ, MAINBUS_SECRETS_DIR=str(self.secrets), AGE=str(AGE), AGE_KEYGEN=str(AGE_KEYGEN),
                   TMPDIR=str(self.tmp), MAINBUS_DOMAIN=DOMAIN)
        env.update(extra)
        return subprocess.run([str(SCRIPT), *args, "test"], input=stdin, capture_output=True, text=True, env=env,
                              check=False)

    def clear_keys(self):
        """Files under the scratch directory holding a private key in clear."""
        return [str(p) for p in self.dir.rglob("*") if p.is_file() and b"PRIVATE KEY" in p.read_bytes()
                and p.name != "age.key"]


def test_root(s):
    r = s.run("root")
    check(r.returncode == 0 and r.stdout.strip() == "created", f"root: creates the pair ({r.stderr.strip()})")
    text = openssl("x509", "-in", str(s.crt), "-noout", "-text")
    check("CA:TRUE" in text and "prime256v1" in text and "Certificate Sign" in text
          and "OU=Root CA outside the cluster" in text.replace(" = ", "="),
          "root: a P-256 CA certificate with the marker OU")
    days = openssl("x509", "-in", str(s.crt), "-noout", "-checkend", str(3649 * 86400))
    check("will not expire" in days, "root: valid for 10 years")
    check(s.key.read_text().startswith("-----BEGIN AGE ENCRYPTED FILE-----")
          and oct(s.key.stat().st_mode & 0o777) == "0o600",
          "root: the key is age-armored and 0600")
    before = (s.crt.read_bytes(), s.key.read_bytes())
    r = s.run("root")
    check(r.returncode == 0 and r.stdout.strip() == "unchanged" and before == (s.crt.read_bytes(), s.key.read_bytes()),
          "root: a second run changes nothing")
    check(not s.clear_keys() and not list(s.tmp.iterdir()), "root: no clear private key on disk, TMPDIR empty")


def test_root_refusals(s):
    crt = s.crt.read_bytes()
    s.crt.unlink()
    r = s.run("root")
    check(r.returncode != 0 and "root certificate" in r.stderr and "operator-records.html" in r.stderr
          and not s.crt.exists(), "root: refuses a key without its certificate, says how to restore it")
    # A throwaway pair, its key deleted at once: the certificate is another key's.
    other = s.dir / "other"
    other.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "1", "-subj", "/OU=Root CA outside the cluster/CN=other", "-keyout",
                    str(other / "k"), "-out", str(s.crt)], check=True, capture_output=True)
    shutil.rmtree(other)
    r = s.run("root")
    check(r.returncode != 0 and "not the certificate of the key" in r.stderr,
          "root: refuses a certificate that is not the key's")
    s.crt.write_bytes(crt)


def secret_in(manifest):
    doc = yaml.safe_load(manifest)
    data = doc.get("data", {}) if isinstance(doc, dict) else {}
    return doc, {k: base64.b64decode(v).decode() for k, v in data.items()}


def test_intermediate(s):
    r = s.run("intermediate")
    doc, data = secret_in(r.stdout)
    check(r.returncode == 0 and doc["kind"] == "Secret" and doc["type"] == "kubernetes.io/tls"
          and doc["metadata"]["name"] == "mainbus-ca" and doc["metadata"]["namespace"] == "cert-manager"
          and set(data) == {"tls.crt", "tls.key", "ca.crt"}, f"intermediate: the Secret's shape ({r.stderr.strip()})")
    root = s.crt.read_text()
    check(data["ca.crt"] == root and data["tls.crt"].count("BEGIN CERTIFICATE") == 2
          and data["tls.crt"].strip().endswith(root.strip()), "intermediate: tls.crt is it then the root, ca.crt the root")
    inter = data["tls.crt"].split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    text = openssl("x509", "-noout", "-text", stdin=inter.encode())
    check("CA:TRUE, pathlen:0" in text and "prime256v1" in text and "intermediate CA" in text,
          "intermediate: a P-256 CA with pathlen 0")
    check("will not expire" in openssl("x509", "-noout", "-checkend", str(364 * 86400), stdin=inter.encode())
          and "will expire" in openssl("x509", "-noout", "-checkend", str(366 * 86400), stdin=inter.encode()),
          "intermediate: valid for one year")
    s.dir.joinpath("root.pem").write_text(root)
    check(": OK" in openssl("verify", "-x509_strict", "-CAfile", str(s.dir / "root.pem"), stdin=inter.encode()),
          "intermediate: signed by the root")
    pub_key = openssl("pkey", "-pubout", stdin=data["tls.key"].encode())
    pub_crt = openssl("x509", "-noout", "-pubkey", stdin=inter.encode())
    check(pub_key and pub_key == pub_crt, "intermediate: tls.key is the intermediate's key")
    (s.dir / "root.pem").unlink()
    check(not s.clear_keys() and not list(s.tmp.iterdir()), "intermediate: no clear private key on disk, TMPDIR empty")
    return data


def b64(text):
    return base64.b64encode(text.encode()).decode()


def test_check(s, data):
    def verdict(tls, ca, **env):
        r = s.run("check", stdin=f"{tls} {ca}\n", **env)
        return r.stdout.strip() if r.returncode == 0 else f"error: {r.stderr.strip()}"

    check(verdict(b64(data["tls.crt"]), b64(data["ca.crt"])) == "current", "check: a fresh intermediate is current")
    check(verdict("", "").startswith("renew: the cluster has no intermediate"), "check: none yet is renew")
    check(verdict(b64(data["tls.crt"]), b64(data["ca.crt"]), MAINBUS_CA_RENEW_DAYS="400")
          .startswith("renew: the intermediate expires within 400 days"), "check: renew within the threshold")
    # Today's CA: a self-signed root in the cluster, tls.crt = ca.crt = it.
    old = s.dir / "old"
    old.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "30", "-subj", "/O=MainBus/CN=MainBus test root CA", "-keyout", str(old / "k"),
                    "-out", str(old / "c")], check=True, capture_output=True)
    old_crt = (old / "c").read_text()
    shutil.rmtree(old)
    check(verdict(b64(old_crt), b64(old_crt)).startswith("renew: tls.crt is not the intermediate followed"),
          "check: the old in-cluster CA is renew")
    check(verdict(b64(data["tls.crt"]), b64(old_crt)).startswith("renew: ca.crt is not this root"),
          "check: another ca.crt is renew")
    check(not list(s.tmp.iterdir()), "check: TMPDIR empty")


CONSTRAINTS = f"X509v3 Name Constraints: critical\nPermitted:\nDNS:{DOMAIN}\nExcluded:\nIP:0.0.0.0/0.0.0.0\nIP:"


def constraints_text(pem):
    """openssl's view of the name constraints, one item per line, unindented."""
    text = openssl("x509", "-noout", "-ext", "nameConstraints", stdin=pem.encode())
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def leaf(s, ca_pem, ca_key, sans):
    """A leaf as cert-manager makes them (empty subject, critical SAN), signed
    by ca_pem with ca_key, which only goes through stdin. The leaf's own key
    goes to /dev/null."""
    s.dir.joinpath("ca.pem").write_text(ca_pem)
    r = subprocess.run(["openssl", "req", "-new", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-nodes", "-keyout", "/dev/null", "-subj", "/", "-days", "1", "-CA", str(s.dir / "ca.pem"),
                        "-CAkey", "/dev/stdin", "-addext", f"subjectAltName=critical,{sans}",
                        "-addext", "basicConstraints=critical,CA:false", "-addext", "extendedKeyUsage=serverAuth"],
                       input=ca_key, capture_output=True, check=False)
    (s.dir / "ca.pem").unlink()
    return r.stdout.decode()


def verifies(s, root, chain, untrusted=""):
    s.dir.joinpath("root.pem").write_text(root)
    s.dir.joinpath("untrusted.pem").write_text(untrusted)
    r = subprocess.run(["openssl", "verify", "-x509_strict", "-CAfile", str(s.dir / "root.pem")]
                       + (["-untrusted", str(s.dir / "untrusted.pem")] if untrusted else []),
                       input=chain.encode(), capture_output=True, check=False)
    (s.dir / "root.pem").unlink()
    (s.dir / "untrusted.pem").unlink()
    return r.returncode == 0 and b": OK" in r.stdout, (r.stdout + r.stderr).decode().strip().splitlines()[-2:]


def root_key(s):
    return subprocess.run([str(AGE), "-d", "-i", str(s.secrets / "age.key"), str(s.key)], capture_output=True,
                          check=True).stdout


INSIDE = [f"DNS:auth.{DOMAIN}", f"DNS:{DOMAIN}", f"DNS:*.shop.{DOMAIN}", f"DNS:a.b.{DOMAIN}"]
OUTSIDE = ["DNS:example.com", f"DNS:evil{DOMAIN}", f"DNS:{DOMAIN}.example.com", f"DNS:auth.{DOMAIN},IP:10.43.0.44",
           f"DNS:auth.{DOMAIN},IP:::1"]


def test_constraints(s, data):
    root = s.crt.read_text()
    inter = data["tls.crt"].split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    for name, pem in (("root", root), ("intermediate", inter)):
        text = constraints_text(pem)
        check(text.startswith(CONSTRAINTS) and len(text.splitlines()) == 6,
              f"constraints: the {name} is name-constrained, critical, to DNS {DOMAIN}, every IP excluded ({text!r})")
    # The root's own constraints, on leaves it signs itself.
    key = root_key(s)
    for sans in INSIDE:
        ok, why = verifies(s, root, leaf(s, root, key, sans))
        check(ok, f"constraints: a leaf of the root for {sans} verifies {why}")
    for sans in OUTSIDE:
        ok, why = verifies(s, root, leaf(s, root, key, sans))
        check(not ok and "subtree violation" in " ".join(why), f"constraints: a leaf of the root for {sans} is refused {why}")
    del key
    # The real chain: a leaf of the intermediate.
    ikey = data["tls.key"].encode()
    for sans, want in ((INSIDE[0], True), (INSIDE[2], True), (OUTSIDE[0], False), (OUTSIDE[3], False)):
        ok, why = verifies(s, root, leaf(s, inter, ikey, sans), untrusted=inter)
        check(ok == want, f"constraints: a leaf of the intermediate for {sans} {'verifies' if want else 'is refused'} {why}")
    check(not s.clear_keys() and not list(s.tmp.iterdir()), "constraints: no clear private key on disk, TMPDIR empty")


def test_domain_refusals(s, data):
    before = (s.crt.read_bytes(), s.key.read_bytes())
    for cmd in ("root", "intermediate"):
        r = s.run(cmd, MAINBUS_DOMAIN="other.mainbus.test")
        check(r.returncode != 0 and "constrained to other names than other.mainbus.test" in r.stderr
              and "ADR-0030" in r.stderr and not r.stdout, f"{cmd}: a root constrained to another domain is refused")
    r = s.run("check", stdin=f"{b64(data['tls.crt'])} {b64(data['ca.crt'])}\n", MAINBUS_DOMAIN="other.mainbus.test")
    check(r.returncode != 0 and "constrained to other names" in r.stderr, "check: a root of another domain is refused")
    for bad in ("", "local", "Local.Mainbus.Test", "a.test\nnameConstraints=x", ".a.test", "a..test"):
        r = s.run("root", MAINBUS_DOMAIN=bad)
        check(r.returncode != 0 and "MAINBUS_DOMAIN" in r.stderr, f"root: MAINBUS_DOMAIN {bad!r} is refused")
    check(before == (s.crt.read_bytes(), s.key.read_bytes()), "refusals: the root's files are unchanged")


def test_unconstrained_root():
    """A root made by an older version: the same subject and key handling,
    no name constraints. Its key stays in memory and in age's file."""
    s = Scratch()
    try:
        key = subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256"],
                             capture_output=True, check=True).stdout
        recipient = subprocess.run([str(AGE_KEYGEN), "-y", str(s.secrets / "age.key")], capture_output=True,
                                   text=True, check=True).stdout.strip()
        subprocess.run([str(AGE), "-e", "-a", "-r", recipient, "-o", str(s.key)], input=key, check=True)
        s.key.chmod(0o600)
        subprocess.run(["openssl", "req", "-new", "-x509", "-key", "/dev/stdin", "-days", "30",
                        "-subj", "/O=MainBus/OU=Root CA outside the cluster/CN=MainBus test root CA",
                        "-addext", "basicConstraints=critical,CA:true", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                        "-out", str(s.crt)], input=key, capture_output=True, check=True)
        root = s.crt.read_text()
        before = (s.crt.read_bytes(), s.key.read_bytes())
        r = s.run("root")
        check(r.returncode == 0 and r.stdout.strip() == "unchanged, no name constraints"
              and before == (s.crt.read_bytes(), s.key.read_bytes()),
              f"unconstrained root: kept, and said ({r.stdout.strip()!r} {r.stderr.strip()})")
        r = s.run("root", MAINBUS_DOMAIN="other.mainbus.test")
        check(r.returncode == 0 and r.stdout.strip() == "unchanged, no name constraints",
              "unconstrained root: not refused under another domain (it is not constrained to one)")
        _, data = secret_in(s.run("intermediate").stdout)
        inter = data["tls.crt"].split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
        check(constraints_text(inter).startswith(CONSTRAINTS),
              "unconstrained root: its new intermediate is name-constrained to the domain")
        ok, why = verifies(s, root, leaf(s, inter, data["tls.key"].encode(), "DNS:example.com"), untrusted=inter)
        check(not ok, f"unconstrained root: its intermediate cannot sign outside the domain {why}")

        def verdict(tls, **env):
            r = s.run("check", stdin=f"{b64(tls)} {b64(root)}\n", **env)
            return r.stdout.strip() if r.returncode == 0 else f"error: {r.stderr.strip()}"

        check(verdict(data["tls.crt"]) == "current", "unconstrained root: its constrained intermediate is current")
        check(verdict(data["tls.crt"], MAINBUS_DOMAIN="other.mainbus.test")
              == "renew: the intermediate is not name-constrained to other.mainbus.test",
              "unconstrained root: an intermediate for another domain is renewed (a domain change)")
        # An intermediate as mainbus up signed them in an older version.
        old = subprocess.run(["openssl", "req", "-new", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                              "-nodes", "-keyout", "/dev/null", "-days", "300", "-subj", "/O=MainBus/CN=old intermediate",
                              "-CA", str(s.crt), "-CAkey", "/dev/stdin",
                              "-addext", "basicConstraints=critical,CA:true,pathlen:0",
                              "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
                             input=key, capture_output=True, check=True).stdout.decode()
        del key
        check(verdict(old + root) == f"renew: the intermediate is not name-constrained to {DOMAIN}",
              "unconstrained root: an intermediate without constraints is renewed")
        check(not s.clear_keys() and not list(s.tmp.iterdir()),
              "unconstrained root: no clear private key on disk, TMPDIR empty")
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)


def main():
    if not (AGE.is_file() and AGE_KEYGEN.is_file() and shutil.which("openssl")):
        print(f"SKIP mainbus-ca tests: no pinned age in {BIN} (mainbus tools) or no openssl")
        return
    s = Scratch()
    try:
        test_root(s)
        test_root_refusals(s)
        data = test_intermediate(s)
        test_check(s, data)
        test_constraints(s, data)
        test_domain_refusals(s, data)
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)
    test_unconstrained_root()
    if failures:
        print(f"\n{len(failures)} mainbus-ca check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
