# `object_store`

The two buckets on Hetzner Object Storage: Loki's logs bucket
in the cluster project, which `mainbus up` creates and only `mainbus purge
--logs-bucket` deletes, and the backup bucket in the backup project, made
by hand and never created or deleted here (on stage pre and prod its
default retention is kept at Compliance). Every request is signed by curl
(`files/s3-request.sh`, `files/logs_bucket.py`), each key decrypted in
memory and handed over on stdin, never logged.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/16-object-store.yml` (`mainbus up`, hcloud) | judges again, creates the logs bucket, sets the retention |
| `tasks_from: check` | `preflight` (group objectstore, hcloud, once both key files exist) | read only, problems for the preflight's message |
| `tasks_from: logs_bucket_facts` | `ansible/playbooks/logs-bucket.yml` (`mainbus purge --logs-bucket`, before the typed code) | read only: what the logs bucket holds |
| `tasks_from: logs_bucket_delete` | `hcloud_teardown` (`main.yml`, purge with `mainbus_purge_logs_bucket`, after the servers are gone) | empties and deletes the logs bucket |

## Inputs

[defaults/main.yml](defaults/main.yml): endpoint, region, bucket names
and key files from `mainbus_env`, and the delete's wait. The delete reads
the bucket, stage, provider and key file again from the environment file
itself and refuses a variable that differs (`logs_bucket_key.yml`). Extra
vars `bin/mainbus` states on every purge: `mainbus_purge`,
`mainbus_purge_logs_bucket`, `mainbus_purge_logs_bucket_pre`; the typed
code `mainbus_down_confirmed`. Group variables:
`mainbus_backup_object_lock_required`, `mainbus_backup_object_lock_days`.

## Facts it leaves

- `object_store_check_problems` (`check.yml`), `object_store_problems` and
  `object_store_ready` (`read.yml`).
- `object_store_logs_state` (`logs_bucket_facts.yml`,
  `logs_bucket_delete.yml`): the script's answer; `hcloud_teardown` goes on
  only when it is `deleted` or `absent`.

## Second run

Safe. "Create the logs bucket with the cluster project's key" runs only
when the logs key does not list it yet; the retention is written only
when it differs. A second delete finds the bucket absent and says so.

## Check mode

`read.yml` and `logs_bucket_facts.yml` set `check_mode: false` on their
reads, so they work under `--check`. `main.yml`'s writes are commands
skipped there. `logs_bucket_delete.yml` refuses it: "Stop on a dry run,
which would delete for real". `bin/mainbus` passes no `--check`.

## Rollback

None. A deleted logs bucket loses its logs; `mainbus up` creates an empty
one again. The backup bucket is never written but for its retention.

## Upstream

Uses `curl --aws-sigv4`. `amazon.aws.s3_bucket` and `s3_object` with
`endpoint_url` would need boto3, which MainBus decided against (as for
`aws_buckets`). Merging with the S3 client in
[mainbus_aws](../../library/mainbus_aws.py) (about 300 lines) is internal
consolidation, not upstream reuse. Kept as it is.

## Tests and docs

- Suite `object_store` (`tests/object_store/test_object_store.py`, on a
  stub that checks the signatures); `logs_bucket_delete.yml` also in
  `hcloud_teardown`.
- Hetzner Cloud page: [The buckets](https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets).
