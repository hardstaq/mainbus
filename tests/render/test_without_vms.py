"""An environment without the VM component renders and validates. Part of
mainbus test (the render suite).

The VM component (platform/vms: KubeVirt and CDI) is optional: an
environment without a virtualization section in environment.yml selects
neither layouts/components/vms (clusters/<env>/platform.yaml) nor, with one
source, vms.yaml (clusters/<env>/kustomization.yaml), and Flux
gets no virtualization_infra_replicas (ansible/inventory/group_vars/all.yml,
mainbus_vm_component). A Hetzner Cloud environment runs without it
(ADR-0038).

The hcloud sample is one (examples/environments/hcloud-sample, rendered by
the render suite). This test builds a libvirt one besides: a throwaway
copy of the repository whose libvirt sample has neither the VM component
(its platform.yaml's ../components/vms) nor the virtualization section. It
renders the copy with tests/render/render.yml, as the render suite renders
the repository (the hcloud and the aws sample too, which validate.py
reads), and runs
tests/render/validate.py on it, which must pass. The repository itself is
never changed.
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
# The samples' data root (examples/, tests/README.md "The samples"), as a
# path in the repository, and the libvirt sample in it.
DATA = "examples"
ENV = "libvirt-sample"
VM_RESOURCES = ("vms-operators.yaml", "vms.yaml")
# What mainbus test passes the render (tests/suites.toml, suite render), for
# both samples.
RENDER_EXTRA = ["-e", "mainbus_ssh_public_key=ssh-ed25519 AAAATEST mainbus-test", "-e", "mainbus_rke2_token=TESTTOKEN"]
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def copy_repository(dst):
    """Every file git would commit, as it is in the working tree."""
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                           capture_output=True, text=True, check=True).stdout.split("\0")
    for rel in filter(None, files):
        src = ROOT / rel
        if src.is_file():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst / rel)


def index(repo):
    """A git index of the copy: validate.py asks git which files it has."""
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)


def drop_vm_component(repo):
    """The environment without the VM component: the Component
    ../components/vms out of its Kustomization platform
    (clusters/<env>/platform.yaml, ADR-0040), and the virtualization section
    out of environment.yml. A clusters/<env>/ without platform.yaml (the
    flat copy, gone with the single-source mode) has the Kustomizations vms
    and vms-operators taken out instead."""
    pfile = repo / f"{DATA}/clusters/{ENV}/platform.yaml"
    if pfile.is_file():
        text = pfile.read_text()
        kept = text.replace("  components:\n    - ../components/vms\n", "", 1)
        check(kept != text and "components" not in "".join(
                  str((d.get("spec") or {}).get("components") or "") for d in yaml.safe_load_all(kept) if d),
              f"fixture: clusters/{ENV}/platform.yaml selected ../components/vms, now removed")
        pfile.write_text(kept)
        resources = []
    else:
        kfile = repo / f"{DATA}/clusters/{ENV}/kustomization.yaml"
        text = kfile.read_text()
        kept = "".join(ln for ln in text.splitlines(keepends=True)
                       if ln.strip() not in {f"- {r}" for r in VM_RESOURCES})
        check(len(text.splitlines()) - len(kept.splitlines()) == len(VM_RESOURCES),
              f"fixture: clusters/{ENV}/kustomization.yaml listed {', '.join(VM_RESOURCES)}, now removed")
        kfile.write_text(kept)
        for r in VM_RESOURCES:
            (repo / f"{DATA}/clusters/{ENV}" / r).unlink()
        resources = yaml.safe_load(kept)["resources"]
    efile = repo / f"{DATA}/environments/{ENV}/inventory/environment.yml"
    text = efile.read_text()
    without = re.sub(r"^( +)virtualization:\n(?:\1 +\S.*\n)+", "", text, count=1, flags=re.M)
    check("virtualization" in yaml.safe_load(text)["all"]["vars"]["mainbus_env"]
          and "virtualization" not in yaml.safe_load(without)["all"]["vars"]["mainbus_env"],
          f"fixture: environments/{ENV} had a virtualization section, now removed")
    efile.write_text(without)
    check(not set(resources) & set(VM_RESOURCES) and not list((repo / f"{DATA}/clusters/{ENV}").glob("vms*")),
          f"fixture: clusters/{ENV} selects no VM component")


def main():
    bindir = Path(sys.executable).parent
    tmp = Path(tempfile.mkdtemp(prefix="mainbus-render-novm-"))
    try:
        repo = tmp / "repo"
        repo.mkdir()
        copy_repository(repo)
        drop_vm_component(repo)
        index(repo)
        env = dict(os.environ, ANSIBLE_NO_TARGET_SYSLOG="True")
        env.pop("MAKEFLAGS", None)
        render = subprocess.run([str(bindir / "ansible-playbook"), "-i", "ansible/inventory",
                                 "-i", f"{DATA}/environments/{ENV}/inventory", "tests/render/render.yml",
                                 *RENDER_EXTRA],
                                cwd=repo, env=env, capture_output=True, text=True)
        check(render.returncode == 0, "the environment without the VM component renders"
              + ("" if render.returncode == 0 else "\n" + (render.stdout + render.stderr)[-4000:]))
        # The hcloud and the aws sample too, as mainbus test renders them:
        # validate.py reads every output.
        for name in ("hcloud-sample", "aws-sample"):
            sample = subprocess.run([str(bindir / "ansible-playbook"), "-i", "ansible/inventory",
                                     "-i", f"{DATA}/environments/{name}/inventory", "tests/render/render.yml",
                                     *RENDER_EXTRA, "-e", f"render_out={repo / 'tests/render/out' / name}"],
                                    cwd=repo, env=env, capture_output=True, text=True)
            check(sample.returncode == 0, f"the {name.split('-')[0]} sample renders beside it"
                  + ("" if sample.returncode == 0 else "\n" + (sample.stdout + sample.stderr)[-4000:]))
            if sample.returncode != 0:
                break
        if render.returncode == 0 and sample.returncode == 0:
            cm = yaml.safe_load((repo / "tests/render/out/mainbus-environment.yaml").read_text())
            check("virtualization_infra_replicas" not in cm["data"]
                  and cm["data"].get("storage_replicas") is not None,
                  "its ConfigMap mainbus-environment has no virtualization_infra_replicas, and the rest")
            val = subprocess.run([sys.executable, "tests/render/validate.py"], cwd=repo, env=env,
                                 capture_output=True, text=True)
            failed = [ln for ln in val.stdout.splitlines() if ln.startswith("FAIL ")]
            check(val.returncode == 0 and not failed,
                  "tests/render/validate.py passes on it" + ("" if val.returncode == 0 and not failed else
                                                             "\n" + "\n".join([*failed, val.stderr[-4000:]])))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
