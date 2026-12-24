# `aws_nodes`

The nodes on AWS: each
instance launched from the AMI of `mainbus node-image` with its network
interface and volumes, its first boot from a seed for Combustion (built
on the workstation, uploaded as a snapshot), the data and images volumes
formatted over SSH only when blank, the seed then deleted. A node whose
first boot is done is only converged, never patched. Every call goes
through `mainbus_aws` with the cluster_write key `bin/mainbus` hands the
run. No absent path: `aws_teardown` terminates the instances. Its
read-only lookup is the preflight's aws group.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/10-aws-nodes.yml` (`mainbus up`, aws) | look up, judge, then each node: first boot (create, resume) or keep |
| `tasks_from: check` | `preflight` (group aws) | Describe, Get and Lookup calls and RunInstances in DryRun only |

## Inputs

[defaults/main.yml](defaults/main.yml): `aws_nodes_nodes`, the endpoint
override (tests only), the SSH and AWS waits, the seed's size and
`mkfs.ext4`. Group variables: `mainbus_aws_region`,
`mainbus_aws_endpoint_override`, `mainbus_env` (its `aws` section), the
generated `provider.yml` of `mainbus reserve`. Environment: the
`MAINBUS_AWS_<KIND>_*` keys, read by the module only.

## Facts it leaves

- `aws_nodes_found` (`lookup.yml`): what exists, the judgement's input.
- `aws_nodes_check_problems` (`check.yml`), with
  `aws_nodes_check_identities` and `aws_nodes_check_dry_runs`, for the
  preflight's message.
- `aws_nodes_now` (`running.yml`): the instance as AWS last described it.

## Second run

Safe: `keep.yml` writes only what differs, so a second run reads only (a
case of the suite). `first_boot.yml` resumes from any point: the instance
keeps the tag `mainbus/first-boot=pending` until the end, and a launch is
repeated with the same ClientToken, so AWS answers the instance it
launched then instead of a second one.

## Check mode

`check.yml` is reads and DryRun calls; "Ask mkfs.ext4 its version" sets
`check_mode: false`. Under `--check` the module sends reads and DryRun
calls and holds back every call that mutates; the SSH commands are
skipped. `bin/mainbus` passes no `--check`.

## Rollback

None: a node is rebuilt, never rolled back. A seed once launched from is
tagged `mainbus/launched` and never used again.

## Upstream

Uses the repository's own [mainbus_aws](../../library/mainbus_aws.py) module
and `ansible.builtin.known_hosts`. `amazon.aws.ec2_instance` and `ec2_vol`
could create the instances and volumes, at the cost of boto3 and botocore at
runtime, the same trade-off as for `aws_buckets`. The first boot and seed
logic stays MainBus's own either way, so the role is kept as it is.

## Tests and docs

- Suite `aws_nodes` (`tests/aws_nodes/`: the judgement, the preflight's
  aws group, the first boot, a second run, runs stopped and resumed, on
  the local AWS); also `aws_up`.
- AWS page: [The nodes](https://docs.hardstaq.com/mainbus/aws.html#the-nodes) and
  [mainbus up](https://docs.hardstaq.com/mainbus/aws.html#mainbus-up).
