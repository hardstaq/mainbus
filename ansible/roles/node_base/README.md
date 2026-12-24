# `node_base`

Node preparation on Leap Micro, whose read-only root keeps the nodes
identical and whose snapshots make an update undoable: no unattended update or
reboot, the packages Longhorn and the host firewall need (in a new
snapshot, then a reboot), the data and images disks, the platform's names,
the node's recovery from a hang, and on hcloud and aws keepalived and the
VPN address reconcile. Its check that a node cannot update or reboot by
itself is shared.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/20-nodes.yml` (`mainbus up`, every node), `rebuild.yml` (the rebuilt node) | the preparation above |
| `tasks_from: check_no_self_update` | `node_maintenance` and `rke2_server` (`main.yml`), after a reboot into a new snapshot; also `main.yml` itself | stops the run if the booted snapshot could update or reboot by itself |

## Inputs

[defaults/main.yml](defaults/main.yml): the packages per provider, the
disks and their labels, keepalived and the reconcile. Group variables:
`mainbus_node_data_disk`, `mainbus_node_images_disk`,
`mainbus_node_images_disk_serial`, `mainbus_provider`,
`mainbus_node_recovery*`, and the VPN address variables on hcloud and
aws.

## Facts it leaves

- `node_base_self_update_cmd` (`check_no_self_update.yml`), judged by
  `node_base_self_update_problems` ([vars/main.yml](vars/main.yml)).
- `node_base_install` (`main.yml`): skipped when no package was missing.

## Second run

Safe. "Check which required packages are missing" reads with `rpm -q`;
"Install missing packages in a new snapshot" and the reboot after it run
only when one is missing. "Create a filesystem on the data disk"
(`community.general.filesystem`) leaves an existing filesystem. Every
command with `changed_when: true` here runs only on a condition: a missing
package, a changed sysctl file, a changed keyfile, a wrong SELinux label.

## Check mode

Not supported: "Read whether the node can update or reboot by itself"
is an `ansible.builtin.script` task, which is skipped under `--check`
with no output, so `node_base_self_update_problems` cannot be judged and
the run fails there. `bin/mainbus` passes no `--check`.

## Rollback

None in the role. A package install lands in a new snapshot; going back
is a Leap Micro rollback by hand ([Rolling back a node](https://docs.hardstaq.com/mainbus/maintenance.html#rolling-back-a-node)).

## Upstream

Uses `community.general` (`filesystem`, `modprobe`) and `ansible.posix.mount`.
Partial reuse is recommended as a follow up: `community.general.zypper`
(transactional aware) could replace the `rpm -q` loop and the install, about
15 lines, if its `--continue` behaviour is acceptable. `devsec.hardening` and
`evrardjp.keepalived` assume a mutable OS, so they do not fit.

## Tests and docs

- Suite `node_base` (`tests/node_base/`: no self-update, the reboot and
  disk judgements, hcloud and aws keepalived and the reconcile); also
  `maintain` (its defaults and the VRRP notify script).
- Maintenance page: [Unattended updates](https://docs.hardstaq.com/mainbus/maintenance.html#unattended-updates)
  and [/etc and snapshots](https://docs.hardstaq.com/mainbus/maintenance.html#etc-and-snapshots).
