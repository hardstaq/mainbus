#!/usr/bin/env python3
"""A stub kubectl for tests/flux/vms_off_run.yml: a cluster with or without
KubeVirt and CDI, as the flux role's tasks/vms-off.yml reads and removes
them. The state is the JSON file state next to this file:

  flux            false before Flux is installed (no Kustomization CRD)
  kustomizations  the Flux Kustomizations of flux-system that exist
  crds            CRD names
  namespaces      namespace names
  workloads       lines "<Kind> <namespace>/<name>" of what the removal
                  would delete with KubeVirt and CDI (VMs, their snapshots,
                  DataVolumes, ...)
  crs             the KubeVirt and CDI resources ("kubevirt", "cdi")
  operators       true while virt-operator and cdi-operator run: deleting
                  the resources then uninstalls (every kubevirt.io CRD but kubevirts and
                  cdis goes, and their hooks); false, the delete times out
  refuse          true: the operators' webhooks refuse the resources'
                  deletion at once (uninstallStrategy
                  BlockUninstallIfWorkloadsExist with a workload left)
  labelled        objects Flux applied for vms and vms-operators,
                  "<kind>/<name>"
  hooks           APIServices and webhook configurations, "<kind>/<name>"

Every call is appended to calls, one line each."""
import json
import re
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
OWN_CRDS = ("kubevirts.kubevirt.io", "cdis.cdi.kubevirt.io")
SELECTOR = "kustomize.toolkit.fluxcd.io/name in (vms,vms-operators),kustomize.toolkit.fluxcd.io/namespace=flux-system"
HOOKS = "apiservices,validatingwebhookconfigurations,mutatingwebhookconfigurations"


def main(args):
    line = " ".join(args)
    with open(os.path.join(HERE, "calls"), "a") as f:
        f.write(line + "\n")
    with open(STATE) as f:
        s = json.load(f)

    def save():
        with open(STATE, "w") as f:
            json.dump(s, f)

    def unknown(kind):
        print(f'error: the server doesn\'t have a resource type "{kind}"', file=sys.stderr)
        return 1

    if args[:3] == ["-n", "flux-system", "get"] and args[3] == "kustomizations.kustomize.toolkit.fluxcd.io":
        if not s.get("flux", True):
            return unknown(args[3])
        for k in s["kustomizations"]:
            print(f"kustomization.kustomize.toolkit.fluxcd.io/{k}")
        return 0
    if args[:3] == ["get", "customresourcedefinitions", "-o"]:
        for c in s["crds"]:
            print(f"customresourcedefinition.apiextensions.k8s.io/{c}")
        return 0
    if args[:4] == ["get", "namespaces", "kubevirt", "cdi"]:
        for n in s["namespaces"]:
            print(f"namespace/{n}")
        return 0
    if args[:2] == ["get", HOOKS]:
        for h in s["hooks"]:
            print(h)
        return 0
    if args[0] == "get" and "-A" in args and "jsonpath" in line:
        missing = [k for k in args[1].split(",") if k not in s["crds"]]
        if missing:
            return unknown(missing[0])
        for w in s["workloads"]:
            print(w)
        return 0
    if args[0] == "delete" and "--all" in args:
        kinds = args[1].split(",")
        missing = [k for k in kinds if k not in s["crds"]]
        if missing:
            return unknown(missing[0])
        if s.get("refuse"):
            print('Error from server (Forbidden): admission webhook "kubevirt-update-validator.kubevirt.io" '
                  'denied the request: there are still Virtual Machine Instance Replica Sets present',
                  file=sys.stderr)
            return 1
        if not s["operators"]:
            print('kubevirt.kubevirt.io "kubevirt" deleted')
            print("error: timed out waiting for the condition on kubevirts/kubevirt", file=sys.stderr)
            return 1
        for cr in s["crs"]:
            print(f'{cr} "{cr}" deleted')
        s["crs"] = []
        s["crds"] = [c for c in s["crds"] if c in OWN_CRDS or not c.endswith("kubevirt.io")]
        s["hooks"] = [h for h in s["hooks"] if not re.search(r"kubevirt|/cdi-|/virt-", h)]
        save()
        return 0
    if args[0] == "delete" and "-l" in args:
        if args[args.index("-l") + 1] != SELECTOR:
            print(f"stub kubectl: unexpected selector {args[args.index('-l') + 1]}", file=sys.stderr)
            return 1
        for o in s["labelled"]:
            print(f"{o} deleted")
        s["labelled"] = []
        s["crds"] = [c for c in s["crds"] if c not in OWN_CRDS]
        s["namespaces"] = []
        save()
        return 0
    print(f"stub kubectl: unexpected {args}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
