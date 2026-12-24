"""team-access.yaml builds the way Flux builds a customer namespace directory.
Part of mainbus test.

A namespace's directory in the customer repository holds
a fifth file, team-access.yaml. Flux generates a kustomization from every
.yaml file under namespaces/ (no kustomization.yaml in the repository), so
each shape of the directory must build: this lists the directory's files as
that generated kustomization does and runs kustomize (kubectl kustomize, the
pinned one when mainbus test exports MAINBUS_BIN) on

- the lab's example, as the UI and the backfill write it: the developers'
  binding of edit and the viewers' binding of view, in the namespace named;
- the operator's file for a namespace developers may not enter, the block of
  platform/customer-namespaces/README.md ("A namespace no developer may
  enter"): the viewers' binding alone, with the annotation smoke reads;
- the UI's "read only" file, built by the Rust tests (rust/src/customer) and
  not here: only that the README's description of it is the same shape.

and that each result holds exactly the RoleBindings it should. What Flux
itself does with a file is not tested here.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CO = ROOT / "platform/forgejo/customer-objects"
README = ROOT / "platform/customer-namespaces/README.md"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def kubectl():
    found = shutil.which("kubectl", path=os.environ.get("MAINBUS_BIN") or None) or shutil.which("kubectl")
    if not found:
        sys.exit("no kubectl on PATH (mainbus test exports MAINBUS_BIN)")
    return found


def build(files):
    """kustomize's output for a directory of these files, listed as Flux's
    generated kustomization lists them (every .yaml file): its documents."""
    with tempfile.TemporaryDirectory(prefix="mainbus-team-access-") as d:
        for name, text in files.items():
            (Path(d) / name).write_text(text)
        res = "\n".join(f"  - {n}" for n in sorted(files))
        (Path(d) / "kustomization.yaml").write_text(
            f"apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n{res}\n")
        p = subprocess.run([kubectl(), "kustomize", d], capture_output=True, text=True, check=False)
    if p.returncode != 0:
        return None, p.stderr
    return [x for x in yaml.safe_load_all(p.stdout) if x], ""


def bindings(docs):
    return sorted((d["metadata"]["name"], d["roleRef"]["name"], tuple(s["name"] for s in d["subjects"]),
                   (d["metadata"].get("annotations") or {}).get("mainbus.hardstaq.com/developers"))
                  for d in docs if d["kind"] == "RoleBinding")


def readme_block(marker):
    """The fenced yaml block of the README that begins with this comment."""
    text = README.read_text()
    m = re.search(r"```yaml\n(" + re.escape(marker) + r".*?)```", text, re.S)
    return m.group(1) if m else None


def main():
    example = {f.name: f.read_text().replace("c-example", "c-shop") for f in sorted((CO / "example").glob("*.yaml"))}
    docs, err = build(example)
    check(docs is not None, f"the example's five files build together ({err.strip()[:200]})")
    if docs is not None:
        check(bindings(docs) == [
            ("customer-admins", "admin", ("oidc:customer-admins",), None),
            ("customer-developers-edit", "edit", ("oidc:customer-developers",), None),
            ("customer-viewers-view", "view", ("oidc:customer-viewers",), None)],
            f"the example builds to the admins', the developers' (edit) and the viewers' (view) bindings {bindings(docs)}")
        check({d["metadata"].get("namespace") for d in docs if d["kind"] == "RoleBinding"} == {"c-shop"},
              "every binding is in the namespace it was written for")

    block = readme_block("# namespaces/c-<name>/team-access.yaml, developers kept out")
    check(block is not None, "the README has the operator's file for a namespace developers may not enter")
    if block is not None:
        operator = {**{k: v for k, v in example.items() if k != "team-access.yaml"},
                    "team-access.yaml": block.replace("c-<name>", "c-shop")}
        docs, err = build(operator)
        check(docs is not None, f"the operator's file builds with the other four ({err.strip()[:200]})")
        if docs is not None:
            check(bindings(docs) == [
                ("customer-admins", "admin", ("oidc:customer-admins",), None),
                ("customer-viewers-view", "view", ("oidc:customer-viewers",), "excluded")],
                f"it builds to the admins' binding and the viewers' alone, annotated {bindings(docs)}")
        smoke = (ROOT / "scripts/smoke.sh").read_text()
        check("mainbus.hardstaq.com/developers" in smoke and '== "excluded"' in smoke,
              "scripts/smoke.sh reads the annotation the README's file carries")
        check(all(a not in block for a in ("customer-developers", "edit")),
              "the operator's file names neither the developers' group nor the edit role")

    std = readme_block("apiVersion: rbac.authorization.k8s.io/v1\nkind: RoleBinding\nmetadata:\n  name: customer-developers-edit")
    check(std is not None and "name: customer-viewers-view" in std and "oidc:customer-developers" in std
          and "name: edit " in std + " " and "name: view" in std,
          "the README shows the standard file: customer-developers-edit (customer-developers-view with read only) and "
          "customer-viewers-view")
    for text in (std, block):
        if text:
            check(not re.search("[" + chr(0x2013) + chr(0x2014) + "]", text), "the README's files have no en or em dash")

    # The backfill's source, the example, names the namespace in the two bindings and nowhere else.
    ta = (CO / "example/team-access.yaml").read_text()
    check(len(re.findall(r"^  namespace: c-example$", ta, re.M)) == 2,
          "the example's team-access.yaml names c-example only as the two bindings' namespace")

    if failures:
        print(f"\n{len(failures)} team access check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
