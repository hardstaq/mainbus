# `aws_buckets`

The two buckets on S3, both in `aws.backup_region`, another country than
the nodes': Loki's logs bucket with the cluster_write key, the backup
bucket with the backup_write key (no other kind may touch it). Created
when missing, since IAM can grant creating a bucket without deleting it,
then kept as this role sets them: versioning, Object Lock Compliance on
stage pre and prod, the lifecycle, the public access block, encryption,
the bucket policy, the tags. Never deleted here. Every
call goes through `mainbus_aws` with `x-amz-expected-bucket-owner`, so a
bucket of the same name in another account is never read or written. Its
read-only check is the preflight's objectstore group on aws.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/16-aws-buckets.yml` (`mainbus up`, aws) | each key's identity, then each bucket: read, judge, create, write what differs |
| `tasks_from: check` | `preflight` (group objectstore on aws, with `aws_buckets_check_typed_reported` and `aws_buckets_check_keys_reported`) | reads only: each bucket with its kind, and whose the typed keys `backup-store` and `logs-store` are |

## Inputs

[defaults/main.yml](defaults/main.yml): the endpoint override (tests
only) and the two flags by which the preflight says another of its groups
reported a problem already. Group variables: `mainbus_aws_region`,
`mainbus_aws_backup_region`, `mainbus_aws_account_id`,
`mainbus_backup_object_lock_days`, `mainbus_env` (its `logs` and
`backup_store` buckets), `mainbus_age_key`, `mainbus_bin_dir`.
Environment: the `MAINBUS_AWS_<KIND>_*` keys, read by the module only.

## Facts it leaves

- `aws_buckets_check_problems` (`check.yml`), for the preflight's message.
- `aws_buckets_reads`, `aws_buckets_state`, `aws_buckets_problems`
  (`read.yml`), per bucket.

## Second run

Safe: "Write what differs on the bucket" loops over
`mainbus_aws_bucket_changes` (filter_plugins), which is empty when the
bucket already has every setting above, so a second run reads only (a case of the
suite).

## Check mode

`check.yml` reads only; "Decrypt the typed keys with the environment's
age key" and "Ask STS whose each typed key is" set `check_mode: false`.
Under `--check` the module holds back CreateBucket and every Put.
`bin/mainbus` passes no `--check`.

## Rollback

None: buckets are never deleted by MainBus, and no MainBus key may delete
the backup bucket or a version in it. `mainbus purge` leaves both.

## Upstream

Uses the repository's own [mainbus_aws](../../library/mainbus_aws.py) module
(SigV4 with the Python standard library), no AWS collection.
`amazon.aws.s3_bucket` covers versioning, Object Lock, the public access
block, encryption and the policy, so it would fit, but `amazon.aws` needs
boto3 and botocore at every run, which the AWS provider was built to avoid.
Kept as it is.

## Tests and docs

- Suite `aws_buckets` (`tests/aws_buckets/test_aws_buckets.py` on the
  local AWS); also `aws_up`.
- AWS page: [The buckets](https://docs.hardstaq.com/mainbus/aws.html#the-buckets).
