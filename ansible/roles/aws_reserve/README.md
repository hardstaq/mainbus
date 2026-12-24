# `aws_reserve`

`mainbus reserve` on aws: the environment's
objects that have a stable identity and no instance, as one CloudFormation
stack `mainbus-<env>`, rendered from `environment.yml` and the inventory
and deployed through change sets; then `provider.yml` written from the
stack's Outputs. Every call goes through the module `mainbus_aws`, which
reads the key from the `MAINBUS_AWS_<KIND>_*` variables `bin/mainbus` sets
for the run, never from a task. Its key check is every aws play's.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml`, `aws_reserve_mode: apply` | `ansible/playbooks/05-aws-reserve.yml` (`mainbus reserve`) | create the stack or execute a change set, write `provider.yml` |
| `tasks/main.yml`, `aws_reserve_mode: plan` | `aws_ops` (`drift.yml`, `mainbus drift`, key cluster_read) | a change set made, read and deleted, never executed |
| `tasks/main.yml`, `aws_reserve_mode: absent` | `aws_teardown` (`purge.yml`, `mainbus purge`) | delete the stack once no instance is left, then `provider.yml` |
| `tasks_from: identity` | `aws_image`, `aws_ops` (`status`, `smoke`, `failover`), `aws_teardown`, with `aws_reserve_identity_kind`; also `main.yml` | `sts:GetCallerIdentity`: the key is the kind's IAM user in the environment's account |
| `tasks_from: purge_check` | `aws_teardown` (`main.yml`, purge, before any call and again with the described stack) | what `absent` would refuse, judged before anything changes |

## Inputs

[defaults/main.yml](defaults/main.yml): `aws_reserve_mode`,
`aws_reserve_allow_replace` (an extra var that lets one run execute a
change set that replaces what holds an address), the health checks and
the waits. Group variables: `mainbus_aws_region`, `mainbus_aws_account_id`,
`mainbus_aws_user_prefix`, `mainbus_aws_endpoint_override` (tests only),
`mainbus_env`, `mainbus_node_ips`. `purge_check.yml` takes
`aws_reserve_purge_described` from its caller.

## Facts it leaves

- `aws_reserve_identity_proven` (`identity.yml`): the kinds proven in this
  run; a proven kind is not asked again.
- `aws_reserve_plan` (`plan.yml`): `exists`, `action`, `changes`,
  `refused`, for `mainbus drift`.
- `aws_reserve_outputs` (`absent.yml`), `aws_reserve_provider_doc`
  (`apply.yml`).

## Second run

Safe: a run that finds the stack as rendered writes nothing to AWS
(`apply.yml`, "Drop the change set when there is nothing to execute or it
is refused"), and "Write provider.yml when it changes" writes only a
changed file. The suite runs it twice with no write.

## Check mode

Refused: "Stop in check mode" (`main.yml`) asserts `not
ansible_check_mode`; `mainbus drift` is the dry run. `identity.yml` and
`purge_check.yml` are reads (the module sends reads under `--check` and
holds back what mutates). `bin/mainbus` passes no `--check`.

## Rollback

A change set that would replace or remove what holds an address or the
network is refused unless `aws_reserve_allow_replace`, and the stack
policy is put back afterwards ("Put the stack policy back"). A create
that does not finish within `aws_reserve_timeout_minutes` is rolled back
by CloudFormation; a failed operation stops the run with its first failed
event and the fix (`wait.yml`).

## Upstream

Uses the repository's own [mainbus_aws](../../library/mainbus_aws.py) module
for the stack and its change sets. `amazon.aws.cloudformation` needs boto3,
and with `create_changeset` it only creates a change set for an existing
stack and leaves executing it to another step, so the judgement of a change
set before it runs would stay MainBus's own anyway. Kept as it is.

## Tests and docs

- Suite `aws_reserve` (`tests/aws_reserve/` on the local AWS); also
  `aws_image`, `aws_ops`, `aws_teardown`, `aws_up`, `stage`.
- AWS page: [mainbus reserve](https://docs.hardstaq.com/mainbus/aws.html#mainbus-reserve),
  [How a run gets the keys](https://docs.hardstaq.com/mainbus/aws.html#how-a-run-gets-the-keys) and
  [status, drift and failover](https://docs.hardstaq.com/mainbus/aws.html#status-drift-and-failover).
