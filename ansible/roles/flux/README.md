# `flux`

Flux through the Flux Operator, which installs Flux and then manages it
from Git like the rest of the platform, on the first server with the
kubectl RKE2 ships: the operator, the environment's ConfigMap
`flux-system/mainbus-environment` (the Flux variables), the sync and SOPS
key Secrets from stdin, then the FluxInstance; from there Flux manages the
platform from Git. Where the VM component is off, it waits before the
ConfigMap for Flux to have let go of it (`vms-off-wait.yml`), and after the
sync removes KubeVirt and CDI if they are still installed (`vms-off.yml`). One part,
`missing.yml`, is shared with `mainbus start`.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/40-flux.yml` (`mainbus up`), after `flux_access` | installs and syncs Flux |
| `tasks_from: missing` | `env_power` (`wake.yml`, when `env_power_flux_missing`, which `start.yml` sets; with the workstation's kubectl as `mainbus_rke2_kubectl`) | adds to the ConfigMap only the Flux variables it lacks, changes no value |

## Inputs

[defaults/main.yml](defaults/main.yml): the work directory, the waits and
the API retries; its last comment names what the role sets itself (never
to be defaulted) and the shared inputs it reads: `mainbus_rke2_kubectl`,
`mainbus_env_problems`, `mainbus_flux_variables`, `mainbus_flux_sources`,
`mainbus_age_key`, `mainbus_sizing_flux_patches`, `mainbus_environment`
and `release.gitops.*`.

## Facts it leaves

- `flux_backup_cluster_id` (`cluster-id.yml`): the first eight characters
  of kube-system's UID, written into the ConfigMap as `backup_cluster_id`
  (read later by `release_drill`).
- `flux_mainbus_image` (`image.yml`, `missing.yml`): the image the
  ConfigMap already names; the `mainbus_image` role moves it.
- `flux_environment_data`, `flux_missing_keys` (`missing.yml`).
- `flux_vms_off_crds`, `flux_vms_off_namespaces` (`vms-off.yml`): the
  `kubevirt.io` CRDs and the namespaces `kubevirt` and `cdi` left, empty
  after a removal.

## Second run

Safe and quiet: every apply goes through `apply.yml`, where "Compare with
the cluster" runs `kubectl diff --server-side` and "Apply" runs only when
it differs. `missing.yml` applies only when keys are missing
(`flux_missing_keys`), and keeps every value the ConfigMap has.
`vms-off.yml` deletes only what is still there: with KubeVirt and CDI
gone it only reads.

## Check mode

Not supported: the reads are `ansible.builtin.command` without
`check_mode: false`, skipped under `--check`, so "Check the cluster's id"
(`cluster-id.yml`) and "Stop if there is no ConfigMap" (`missing.yml`)
refuse the empty reading. `bin/mainbus` passes no `--check`.

## Rollback

None in the role: the next `mainbus up` applies its objects again as
rendered. What Flux applies after it comes from Git.

## Upstream

Applies the Flux Operator's `install.yaml`, pinned by sha256, with RKE2's
`kubectl` on a node. `kubernetes.core.k8s` or `helm` could apply it, and
`andrewrothstein.flux` installs only the CLI. Kept as it is: the node has no
Python Kubernetes client, and the secrets cross on stdin while the module
would take them as arguments.

## Tests and docs

- Suite `flux`: `vms-off.yml` and `vms-off-wait.yml` on a stub kubectl
  (`tests/flux/vms_off_run.yml`). `missing.yml` in `env_power`
  (`tests/env_power/flux_missing_run.yml`), the image in `mainbus_image`,
  the sizing patches in `render`.
- The VM component's removal: [platform/vms/README.md](../../../platform/vms/README.md),
  "Turning the VM component on and off".
- Environments page: [How the shared code reads it](https://docs.hardstaq.com/mainbus/environments.html#how-the-shared-code-reads-it)
  and [Two sources](https://docs.hardstaq.com/mainbus/environments.html#two-sources).
