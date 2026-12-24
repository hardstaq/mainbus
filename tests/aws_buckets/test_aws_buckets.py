"""The two buckets on S3 against the tests' local AWS (roles/aws_buckets,
playbooks/16-aws-buckets.yml, and the preflight's group objectstore on
aws), offline. Part of mainbus test (--suite aws_buckets):

    uv run --group aws-test python tests/aws_buckets/test_aws_buckets.py

The judgements first (filter_plugins/aws_buckets.py, pure), then
tests/aws_stub/serve.py as a process with a copy of
examples/environments/aws-sample named asample (tests/aws_nodes/seed.py),
each playbook run as bin/mainbus runs it (tests/aws_nodes/runner.py, whose
recorder keeps every request as sent):

- stage lab: the first run creates the logs bucket with cluster_write and
  the backup bucket with backup_write in aws.backup_region and writes each
  part ADR-0046 names (versioning of the backup bucket, the lifecycle, the
  public access block, BucketOwnerEnforced, SSE-S3, the policies, the
  tags), no Object Lock; every S3 request but CreateBucket carries
  x-amz-expected-bucket-owner and every PUT with a body its Content-MD5;
  the documents are those the role writes; a second run reads only;
- stage pre: a backup bucket made without Object Lock is refused by the
  preflight and by the run, with reads only; made by the run, it has
  Object Lock at creation and Compliance 14 days; a second run reads
  only; a drifted lifecycle is written back alone;
- the preflight's group objectstore: passes with the typed keys
  (encrypted by the pinned sops to a throwaway age key) answering as
  their own IAM users; refuses a name another account holds, a bucket in
  another region, a typed key that is an operator's, a typed key AWS does
  not know, a missing typed file, a missing operator key; reads only;
- every call allowed by its kind's policy, and no key in any output.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/aws_nodes"))
sys.path.insert(0, str(ROOT / "ansible/roles/aws_buckets/filter_plugins"))
import aws_buckets as fl  # noqa: E402
import runner  # noqa: E402
import seed  # noqa: E402
from runner import actions, check, finish, keys, no_key  # noqa: E402

ENV = "asample"
ACCOUNT = keys.ACCOUNT
LOGS, BACKUP = "mainbusasamplelogs", "mainbusasample"
KINDS = ("cluster_write", "backup_write")
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
SOPS, AGE_KEYGEN = BIN / "sops", BIN / "age-keygen"
STS_IDENTITY = ROOT / "ansible/roles/aws_buckets/files/sts-identity.sh"


# >>> The judgements >>>
def desired(what="backup", lock=False):
    return fl.mainbus_aws_bucket_desired(what, BACKUP if what == "backup" else LOGS, ENV, ACCOUNT, "eu-west-1",
                                         lock, 14, 15)


def answer(result=None, code=None):
    return {"result": result or {}, "error": {"code": code} if code else None}


d = desired("backup", lock=True)
check(fl.mainbus_aws_bucket_changes({"exists": False}, d) == list(fl.PARTS),
      "a missing backup bucket on pre: every part written, Object Lock's after versioning")
check(fl.mainbus_aws_bucket_changes({"exists": False}, desired("logs")) == [p for p in fl.PARTS
                                                                         if p not in ("versioning", "lock")],
      "a missing logs bucket: no versioning, no Object Lock")
check("lock" not in fl.mainbus_aws_bucket_changes({"exists": False}, desired("backup", lock=False)),
      "stage lab: Object Lock neither read nor written")
reads = {"HeadBucket": answer({"BucketRegion": "eu-west-1"}),
         "GetBucketLocation": answer({"LocationConstraint": "eu-west-1"}),
         "GetBucketVersioning": answer({"Status": "Enabled"}),
         "GetObjectLockConfiguration": answer({"ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {
             "Mode": "COMPLIANCE", "Days": "14"}}}),
         "GetBucketLifecycleConfiguration": answer({"Rule": [{"ID": "mainbus", "Filter": {"Prefix": ""},
                                                              "Status": "Enabled",
                                                              "Expiration": {"ExpiredObjectDeleteMarker": "true"},
                                                              "NoncurrentVersionExpiration": {"NoncurrentDays": "15"},
                                                              "AbortIncompleteMultipartUpload": {
                                                                  "DaysAfterInitiation": "2"}}]}),
         "GetPublicAccessBlock": answer({k: "true" for k in fl.PAB}),
         "GetBucketOwnershipControls": answer({"Rule": {"ObjectOwnership": "BucketOwnerEnforced"}}),
         "GetBucketEncryption": answer({"Rule": {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}}),
         "GetBucketPolicy": answer({"Policy": fl.mainbus_aws_bucket_policy("backup", BACKUP, ACCOUNT)}),
         "GetBucketTagging": answer({"TagSet": {"Tag": [{"Key": "mainbus/env", "Value": ENV},
                                                        {"Key": "mainbus/role", "Value": "backup"},
                                                        {"Key": "other", "Value": "kept"}]}})}
st = fl.mainbus_aws_bucket_state(reads)
check(fl.mainbus_aws_bucket_changes(st, d) == [], f"a backup bucket as the ADR has it: nothing to write {st}")
check(fl.mainbus_aws_bucket_problems(st, reads, "backup", BACKUP, ENV, "eu-west-1", True, "backup_write") == [],
      "a backup bucket as the ADR has it: no problem")
drift = dict(reads, GetBucketLifecycleConfiguration=answer(code="NoSuchLifecycleConfiguration"),
             GetBucketPolicy=answer({"Policy": json.dumps({"Version": "2012-10-17", "Statement": []})}),
             GetObjectLockConfiguration=answer({"ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {
                 "Mode": "GOVERNANCE", "Days": "14"}}}))
check(fl.mainbus_aws_bucket_changes(fl.mainbus_aws_bucket_state(drift), d) == ["lock", "lifecycle", "policy"],
      "drift: Governance, no lifecycle, another policy are written back, nothing else")
body = fl.mainbus_aws_bucket_body(d, "tags", st)
check({t["Key"]: t["Value"] for t in body["TagSet"]["Tag"]} == {"mainbus/env": ENV, "mainbus/role": "backup",
                                                               "other": "kept"},
      "tags: the bucket's own are kept with MainBus's (PutBucketTagging replaces the set)")
pol = fl.mainbus_aws_bucket_policy("backup", BACKUP, ACCOUNT)
deny = [s for s in pol["Statement"] if s["Sid"] == "DenyDeletingBackups"][0]
check(sorted(deny["Action"]) == ["s3:BypassGovernanceRetention", "s3:DeleteBucket", "s3:DeleteObjectVersion"]
      and deny["Principal"] == "*" and any(s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
                                           for s in pol["Statement"]),
      "the backup bucket's policy: no bucket or version deleted by anyone, no request without TLS")
check([s["Sid"] for s in fl.mainbus_aws_bucket_policy("logs", LOGS, ACCOUNT)["Statement"]] == ["DenyWithoutTls"],
      "the logs bucket's policy: no request without TLS")
nolock = dict(reads)
del nolock["GetObjectLockConfiguration"]
nolock["GetObjectLockConfiguration"] = answer(code="ObjectLockConfigurationNotFoundError")
p = fl.mainbus_aws_bucket_problems(fl.mainbus_aws_bucket_state(nolock), nolock, "backup", BACKUP, ENV, "eu-west-1",
                                   True, "backup_write")
check(len(p) == 1 and "has no Object Lock" in p[0] and "S3 console" in p[0], f"pre and prod: no Object Lock {p}")
p = fl.mainbus_aws_bucket_problems({}, {"HeadBucket": answer(code="Forbidden")}, "logs", LOGS, ENV, "eu-west-1",
                                   False, "cluster_write")
check(len(p) == 1 and "403" in p[0] and "another account" in p[0], f"a name another account holds {p}")
where = dict(reads, GetBucketLocation=answer({"LocationConstraint": "eu-central-1"}))
p = fl.mainbus_aws_bucket_problems(fl.mainbus_aws_bucket_state(where), where, "backup", BACKUP, ENV, "eu-west-1",
                                   False, "backup_write")
check(len(p) == 1 and "is in eu-central-1, not aws.backup_region eu-west-1" in p[0], f"another region {p}")
denied = dict(reads, GetBucketPolicy=answer(code="AccessDenied"))
p = fl.mainbus_aws_bucket_problems(fl.mainbus_aws_bucket_state(denied), denied, "backup", BACKUP, ENV, "eu-west-1",
                                   False, "backup_write")
check(len(p) == 1 and "GetBucketPolicy: AccessDenied" in p[0], f"a read the policy refuses {p}")
check(fl.mainbus_aws_bucket_problems({"exists": False}, {"HeadBucket": answer(code="NotFound")}, "backup", BACKUP,
                                     ENV, "eu-west-1", True, "backup_write") == [],
      "a bucket that does not exist yet is no problem: mainbus up creates it")


def sts(arn, account=ACCOUNT, status=200):
    return (f"<GetCallerIdentityResponse><GetCallerIdentityResult><Arn>{arn}</Arn><Account>{account}</Account>"
            f"</GetCallerIdentityResult></GetCallerIdentityResponse>\nHTTP {status}")


own = f"arn:aws:iam::{ACCOUNT}:user/mainbus-{ENV}-backup-store"
check(fl.mainbus_aws_typed_identity_problem(sts(own), "backup-store", ENV, ACCOUNT) == "", "a typed key of its user")
p = fl.mainbus_aws_typed_identity_problem(sts(f"arn:aws:iam::{ACCOUNT}:user/mainbus-{ENV}-cluster-write"),
                                          "backup-store", ENV, ACCOUNT)
check("an operator's key" in p and "secret-set" in p, f"an operator's key as a typed key is refused {p}")
p = fl.mainbus_aws_typed_identity_problem(sts(f"arn:aws:iam::{ACCOUNT}:user/mainbus-{ENV}-logs-store"),
                                          "backup-store", ENV, ACCOUNT)
check("not its own user's" in p, f"logs-store's key as backup-store is refused {p}")
p = fl.mainbus_aws_typed_identity_problem("<Error><Code>InvalidClientTokenId</Code></Error>\nHTTP 403",
                                          "logs-store", ENV, ACCOUNT)
check("HTTP 403 InvalidClientTokenId" in p, f"a key AWS does not know {p}")
p = fl.mainbus_aws_typed_identity_problem(sts(own.replace(ACCOUNT, "210987654321"), "210987654321"), "backup-store",
                                          ENV, ACCOUNT)
check("account 210987654321" in p, f"a typed key of another account {p}")
# <<< judgements <<<


def requests_s3(r):
    return [q for q in r["requests"] if q["headers"].get("authorization", "").split("/")[3:4] == ["s3"]]


def check_requests(r, label):
    """Every S3 request: x-amz-expected-bucket-owner but CreateBucket, its
    Content-MD5 right on every PUT with a body; the kind of each bucket."""
    s3 = requests_s3(r)
    bad = []
    for q in s3:
        create = q["method"] == "PUT" and not q["query"]
        if not create and q["headers"].get("x-amz-expected-bucket-owner") != ACCOUNT:
            bad.append(f"no owner {q['method']} {q['path']} {q['query']}")
        if create and "x-amz-expected-bucket-owner" in q["headers"]:
            bad.append("CreateBucket with an owner header")
        if q["method"] == "PUT" and q["body"]:
            md5 = base64.b64encode(hashlib.md5(q["body"]).digest()).decode()
            if q["headers"].get("content-md5") != md5:
                bad.append(f"Content-MD5 of {q['path']} {q['query']}")
    check(s3 and not bad, f"{label}: x-amz-expected-bucket-owner on every S3 request but CreateBucket, Content-MD5"
                          f" on every PUT with a body {bad[:4]}")
    wrong = [e for e in r["log"] if e["service"] == "s3"
             and (e["bucket"], e["kind"]) not in ((LOGS, "cluster_write"), (BACKUP, "backup_write"))]
    check(not wrong, f"{label}: the logs bucket with cluster_write only, the backup bucket with backup_write only"
                     f" {wrong[:3]}")


def put_bodies(r):
    out = {}
    for q in requests_s3(r):
        if q["method"] == "PUT":
            out[(q["path"].strip("/"), next(iter(q["query"]), "create"))] = q
    return out


def lab_cases(c, env_dir):
    r = c.run_buckets()
    check(r["rc"] == 0, f"lab, first run: both buckets made {r['failed']}")
    seq = [(e["kind"], e["action"], e["bucket"]) for e in r["log"]]
    check(seq[:2] == [("cluster_write", "GetCallerIdentity", None), ("backup_write", "GetCallerIdentity", None)],
          "lab, first run: each key's identity asked before anything else")
    writes = actions(r["log"], KINDS, writes_only=True)
    one = ["CreateBucket", "PutBucketLifecycleConfiguration", "PutPublicAccessBlock", "PutBucketOwnershipControls",
           "PutBucketEncryption", "PutBucketPolicy", "PutBucketTagging"]
    check(writes == one + ["CreateBucket", "PutBucketVersioning"] + one[1:],
          f"lab, first run: the logs bucket then the backup bucket, each part once, no Object Lock {writes}")
    check_requests(r, "lab, first run")
    puts = put_bodies(r)
    create = puts[(BACKUP, "create")]
    check(b"<LocationConstraint>eu-west-1</LocationConstraint>" in create["body"]
          and "x-amz-bucket-object-lock-enabled" not in create["headers"]
          and create["headers"].get("x-amz-object-ownership") == "BucketOwnerEnforced",
          "lab: the backup bucket made in aws.backup_region, BucketOwnerEnforced, without Object Lock")
    policy = json.loads(puts[(BACKUP, "policy")]["body"])
    check(policy == fl.mainbus_aws_bucket_policy("backup", BACKUP, ACCOUNT)
          and json.loads(puts[(LOGS, "policy")]["body"]) == fl.mainbus_aws_bucket_policy("logs", LOGS, ACCOUNT),
          "lab: the bucket policies as written")
    life = puts[(BACKUP, "lifecycle")]["body"].decode()
    logs_life = puts[(LOGS, "lifecycle")]["body"].decode()
    check("<NoncurrentDays>15</NoncurrentDays>" in life and "<DaysAfterInitiation>2</DaysAfterInitiation>" in life
          and "<ExpiredObjectDeleteMarker>true</ExpiredObjectDeleteMarker>" in life
          and "Noncurrent" not in logs_life and "<DaysAfterInitiation>2</DaysAfterInitiation>" in logs_life,
          "lab: the lifecycles as written (backups: noncurrent versions 15 days, stale delete markers; both:"
          " unfinished uploads 2 days)")
    s3 = c.seed.client("s3", "backup_write", region="eu-west-1")
    loc = s3.get_bucket_location(Bucket=BACKUP)["LocationConstraint"]
    pab = s3.get_public_access_block(Bucket=BACKUP)["PublicAccessBlockConfiguration"]
    enc = s3.get_bucket_encryption(Bucket=BACKUP)["ServerSideEncryptionConfiguration"]["Rules"][0]
    check(loc == "eu-west-1" and s3.get_bucket_versioning(Bucket=BACKUP).get("Status") == "Enabled"
          and all(pab.values()) and enc["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
          and s3.get_bucket_ownership_controls(Bucket=BACKUP)["OwnershipControls"]["Rules"][0]["ObjectOwnership"]
          == "BucketOwnerEnforced",
          "lab: the backup bucket in eu-west-1, versioned, public access blocked, SSE-S3, owner enforced")
    check(no_key(r["text"]), "lab, first run: no key in the output")
    r = c.run_buckets()
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == [],
          f"lab, second run: reads only {actions(r['log'], KINDS, writes_only=True)} {r['failed']}")
    check_requests(r, "lab, second run")


def pre_cases(c):
    s3 = c.seed.client("s3", "backup_write", region="eu-west-1")
    s3.create_bucket(Bucket=BACKUP, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
    r = c.preflight(typed=False)
    msg = " ".join(r["failed"])
    check(r["rc"] != 0 and "has no Object Lock" in msg and actions(r["log"], KINDS, writes_only=True) == [],
          f"pre: the preflight refuses a backup bucket made without Object Lock, reads only {msg[:300]}")
    r = c.run_buckets()
    check(r["rc"] != 0 and any("has no Object Lock" in f for f in r["failed"])
          and "PutObjectLockConfiguration" not in actions(r["log"])
          and not [a for a in actions(r["log"], ["backup_write"], writes_only=True)],
          f"pre: the run refuses it too and writes nothing to it {r['failed']}")
    logs_create = put_bodies(r).get((LOGS, "create"), {"headers": {"x-amz-bucket-object-lock-enabled": "?"}})
    check("x-amz-bucket-object-lock-enabled" not in logs_create["headers"],
          "pre: the logs bucket, made before, has no Object Lock")
    s3.delete_bucket(Bucket=BACKUP)
    r = c.run_buckets()
    check(r["rc"] == 0, f"pre, first run: both buckets made {r['failed']}")
    check_requests(r, "pre, first run")
    puts = put_bodies(r)
    create = puts[(BACKUP, "create")]
    lock = puts[(BACKUP, "object-lock")]["body"].decode()
    w = actions(r["log"], ["backup_write"], writes_only=True)
    check(create["headers"].get("x-amz-bucket-object-lock-enabled") == "true"
          and "<Mode>COMPLIANCE</Mode>" in lock and "<Days>14</Days>" in lock
          and w[:3] == ["CreateBucket", "PutBucketVersioning", "PutObjectLockConfiguration"],
          f"pre: the backup bucket made with Object Lock, versioned, then Compliance 14 days {w}")
    got = s3.get_object_lock_configuration(Bucket=BACKUP)["ObjectLockConfiguration"]
    # moto adds Years 0 to what it was given (AWS answers Days alone).
    ret = got["Rule"]["DefaultRetention"]
    check(got["ObjectLockEnabled"] == "Enabled" and (ret["Mode"], ret["Days"], ret.get("Years", 0)) == ("COMPLIANCE",
                                                                                                         14, 0),
          f"pre: S3 holds the default retention Compliance 14 days {got}")
    r = c.run_buckets()
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == [],
          f"pre, second run: reads only {actions(r['log'], KINDS, writes_only=True)}")
    s3.put_bucket_lifecycle_configuration(Bucket=BACKUP, LifecycleConfiguration={"Rules": [{
        "ID": "other", "Filter": {"Prefix": ""}, "Status": "Enabled", "Expiration": {"Days": 1}}]})
    r = c.run_buckets()
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == ["PutBucketLifecycleConfiguration"],
          f"pre: a drifted lifecycle is written back alone {actions(r['log'], KINDS, writes_only=True)}")
    r = c.preflight(typed=False)
    check(r["rc"] == 0, f"pre: the preflight passes on the buckets as made {r['failed']}")


class Case:
    def __init__(self, tmp, name, stage):
        self.dir = Path(tmp) / name
        self.dir.mkdir()
        self.aws = runner.Aws(self.dir, ENV)
        self.env_dir = seed.environment(self.dir, ENV, stage=stage)
        self.seed = seed.Seed(self.aws.state, ENV)
        self.calls = []

    def _run(self, playbook, kinds, extra=None):
        r = runner.run(playbook, self.env_dir, self.aws, kinds=kinds, extra=extra)
        self.calls += r["log"]
        return r

    def run_buckets(self, kinds=KINDS):
        return self._run("16-aws-buckets.yml", kinds)

    def preflight(self, kinds=KINDS, typed=True):
        """The preflight's objectstore group (typed False: its typed keys
        said present by the secrets group, as when that ran)."""
        return self._run("preflight.yml", kinds, {"preflight_checks": ["objectstore"],
                                                  "aws_buckets_check_typed_reported": not typed})

    def stop(self):
        self.aws.stop()


def typed_files(c, backup_kind="backup_store", logs_kind="logs_store", logs_key=None):
    """The two typed Secrets, encrypted by the pinned sops to the
    environment's age key (a throwaway one), from the harness's fixed keys
    of the kinds given (or logs_key, an (id, secret) AWS does not know)."""
    secrets = c.env_dir / ".secrets"
    age_key = secrets / "age.key"
    if not age_key.exists():
        subprocess.run([str(AGE_KEYGEN), "-o", str(age_key)], check=True, capture_output=True)
    recipient = subprocess.run([str(AGE_KEYGEN), "-y", str(age_key)], check=True, capture_output=True,
                               text=True).stdout.strip()
    base = c.dir / "clusters" / ENV / "secrets"
    for name, ns, file, key in (("backup-store", "mainbus-backup", "backup/backup-store.sops.yaml",
                                 keys.KEYS[backup_kind]),
                                ("logs-store", "mainbus-monitoring", "monitoring/logs-store.sops.yaml",
                                 logs_key or keys.KEYS[logs_kind])):
        doc = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns},
               "stringData": {"access-key-id": key[0], "secret-access-key": key[1]}}
        out = base / file
        out.parent.mkdir(parents=True, exist_ok=True)
        enc = subprocess.run([str(SOPS), "encrypt", "--age", recipient, "--encrypted-regex", "^(data|stringData)$",
                              "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
                             input=json.dumps(doc), check=True, capture_output=True, text=True)
        out.write_text(enc.stdout)


def preflight_cases(c):
    if not (SOPS.is_file() and AGE_KEYGEN.is_file()):
        print(f"skip the typed keys' identities: no pinned sops and age-keygen in {BIN} (mainbus tools)")
        return
    typed_files(c)
    r = c.preflight()
    sts_calls = [e for e in r["log"] if e["action"] == "GetCallerIdentity"]
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == []
          and sorted(e["kind"] for e in sts_calls) == ["backup_store", "logs_store"] and no_key(r["text"]),
          f"preflight: the buckets and both typed keys, each its own IAM user's, pass with reads only {r['failed']}")
    # The script itself: the key on stdin, never in its argv.
    out = subprocess.run([str(STS_IDENTITY), c.aws.state["url"], "eu-west-1"], capture_output=True, text=True,
                         input="\n".join(keys.KEYS["logs_store"]) + "\n")
    check(f"user/mainbus-{ENV}-logs-store" in out.stdout and out.stdout.rstrip().endswith("HTTP 200"),
          f"sts-identity.sh: signed by curl, the identity and HTTP 200 {out.stdout[-200:]}")
    bad = subprocess.run([str(STS_IDENTITY), "https://example.com", "eu-west-1"], capture_output=True, text=True,
                         input="a\nb\n")
    check(bad.returncode == 2 and "not an STS endpoint" in bad.stderr, "sts-identity.sh: refuses another endpoint")
    for other in ("https://sts.evil.example/x.amazonaws.com", "http://127.0.0.1:1@evil.example"):
        bad = subprocess.run([str(STS_IDENTITY), other, "eu-west-1"], capture_output=True, text=True, input="a\nb\n")
        check(bad.returncode == 2 and "not an STS endpoint" in bad.stderr,
              f"sts-identity.sh: refuses {other} (the whole host is matched)")

    typed_files(c, logs_kind="cluster_write")
    (c.dir / "clusters" / ENV / "secrets/backup/backup-store.sops.yaml").unlink()
    forbidden = "<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
    c.aws.override("s3", "HeadBucket", forbidden, status=403)
    r = c.preflight()
    msg = " ".join(r["failed"])
    words = ["The logs bucket mainbusasamplelogs answers HeadBucket with 403", "The backup bucket mainbusasample"
             " answers HeadBucket with 403", "an operator's key", "Typed keys missing: backup/backup-store.sops.yaml"]
    check(r["rc"] != 0 and all(w in msg for w in words) and actions(r["log"], KINDS, writes_only=True) == []
          and no_key(r["text"]),
          f"preflight: names another account holds, an operator's key as logs-store, a missing typed file, all at"
          f" once, reads only: {msg[:900]}")
    c.aws.override("s3", "HeadBucket", None)
    typed_files(c, logs_key=("AKIA" + "Z" * 16, "x" * 40))
    region = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><LocationConstraint xmlns=\"http://s3.amazonaws.com/doc/"
              "2006-03-01/\">eu-central-1</LocationConstraint>")
    c.aws.override("s3", "GetBucketLocation", region)
    r = c.preflight(kinds=("cluster_write",))
    msg = " ".join(r["failed"])
    check(r["rc"] != 0 and "is in eu-central-1, not aws.backup_region eu-west-1" in msg and "backup_write" in msg
          and "AWS refused the typed key logs-store" in msg and actions(r["log"], KINDS, writes_only=True) == []
          and "backup_write" not in {e["kind"] for e in r["log"]} and no_key(r["text"]),
          f"preflight: another region, a missing operator key, a typed key AWS does not know: {msg[:900]}")
    c.aws.override("s3", "GetBucketLocation", None)


def main():
    tmp = tempfile.mkdtemp(prefix="mainbus-aws-buckets-test-")
    cases = []
    try:
        lab = Case(tmp, "lab", "lab")
        cases.append(lab)
        lab_cases(lab, lab.env_dir)
        preflight_cases(lab)
        pre = Case(tmp, "pre", "pre")
        cases.append(pre)
        pre_cases(pre)
        for x in cases:
            bad = x.aws.refused([e for e in x.calls if e.get("kind") in KINDS + ("backup_store", "logs_store")])
            check(bad == [], f"every call of {x.dir.name} allowed by its kind's policy (policies.yml) {bad[:5]}")
    finally:
        for x in cases:
            x.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
