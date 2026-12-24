"""The judgements of the two buckets on S3 (roles/aws_buckets; ADR-0046,
"The buckets"; https://docs.hardstaq.com/mainbus/aws.html#the-buckets): pure functions of what the
module mainbus_aws read and of the environment, no call to AWS.
Role-local, so the shared filters stay as they are.

A bucket's desired state (mainbus_aws_bucket_desired) and its read state
(mainbus_aws_bucket_state) have the same flat shape: exists, region,
versioning, lock, lifecycle, public_access, ownership, encryption,
policy, tags. mainbus_aws_bucket_changes lists the parts that differ, in
the order mainbus up writes them; mainbus_aws_bucket_body is each part's
document for the module. mainbus_aws_bucket_problems is what stops a run
(and the preflight's group objectstore on aws), and
mainbus_aws_typed_identity_problem judges a typed key's sts identity.
"""

from __future__ import annotations

import json
import os
import re

# The parts mainbus up writes, in this order: versioning before Object
# Lock's configuration (AWS requires it), the lifecycle, then the access
# settings, the policy last but the tags.
PARTS = ("versioning", "lock", "lifecycle", "public_access", "ownership", "encryption", "policy", "tags")
# The S3 action that writes each part, and the one that reads it.
PUT = {"versioning": "PutBucketVersioning", "lock": "PutObjectLockConfiguration",
       "lifecycle": "PutBucketLifecycleConfiguration", "public_access": "PutPublicAccessBlock",
       "ownership": "PutBucketOwnershipControls", "encryption": "PutBucketEncryption", "policy": "PutBucketPolicy",
       "tags": "PutBucketTagging"}
GET = {"versioning": "GetBucketVersioning", "lock": "GetObjectLockConfiguration",
       "lifecycle": "GetBucketLifecycleConfiguration", "public_access": "GetPublicAccessBlock",
       "ownership": "GetBucketOwnershipControls", "encryption": "GetBucketEncryption", "policy": "GetBucketPolicy",
       "tags": "GetBucketTagging"}
# What S3 answers for a part never set: none of it, not an error.
NOT_SET = {"NoSuchLifecycleConfiguration", "NoSuchPublicAccessBlockConfiguration",
           "ServerSideEncryptionConfigurationNotFoundError", "OwnershipControlsNotFoundError", "NoSuchBucketPolicy",
           "NoSuchTagSet", "NoSuchTagSetError", "ObjectLockConfigurationNotFoundError"}
PAB = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
LIFECYCLE_ID = "mainbus"


def _list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def _text(value):
    return "" if value is None else str(value).strip()


def mainbus_aws_bucket_policy(what, bucket, account, kinds=None):
    """The bucket policy (ADR-0046, "The buckets"): every request without
    TLS denied; on the backup bucket also, for every principal,
    DeleteBucket, DeleteObjectVersion and BypassGovernanceRetention, so no
    key, MainBus's or another of the account, deletes a version or the
    bucket (lifecycle expiry is S3's own and not refused)."""
    arn = f"arn:aws:s3:::{bucket}"
    statements = [{"Sid": "DenyWithoutTls", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
                   "Resource": [arn, arn + "/*"], "Condition": {"Bool": {"aws:SecureTransport": "false"}}}]
    if what == "backup":
        statements.append({"Sid": "DenyDeletingBackups", "Effect": "Deny", "Principal": "*",
                           "Action": ["s3:DeleteBucket", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention"],
                           "Resource": [arn, arn + "/*"]})
    return {"Version": "2012-10-17", "Statement": statements}


def mainbus_aws_bucket_desired(what, bucket, env, account, region, lock_required, lock_days, noncurrent_days):
    """The state mainbus up keeps a bucket in. what: backup or logs."""
    backup = what == "backup"
    rule = {"id": LIFECYCLE_ID, "status": "Enabled", "abort_days": "2",
            "noncurrent_days": str(int(noncurrent_days)) if backup else "",
            "delete_markers": "true" if backup else ""}
    return {
        "exists": True,
        "region": region,
        # The backup bucket keeps every version (Object Lock needs it, and a
        # deleted backup stays a noncurrent version for noncurrent_days);
        # Loki's bucket is left unversioned, as S3 creates it: Loki's
        # compactor deletes its own chunks.
        "versioning": "Enabled" if backup else None,
        "lock": ({"enabled": "Enabled", "mode": "COMPLIANCE", "days": str(int(lock_days))}
                 if backup and lock_required else None),
        "lifecycle": [rule],
        "public_access": {k: "true" for k in PAB},
        "ownership": "BucketOwnerEnforced",
        "encryption": "AES256",
        "policy": mainbus_aws_bucket_policy(what, bucket, account),
        "tags": {"mainbus/env": str(env), "mainbus/role": what},
    }


def mainbus_aws_bucket_body(desired, part, state=None):
    """The module's body for writing one part of desired (the tags merged
    into those the bucket has: PutBucketTagging replaces the set)."""
    if part == "versioning":
        return {"Status": desired["versioning"]}
    if part == "lock":
        lock = desired["lock"]
        return {"ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": lock["mode"], "Days": int(lock["days"])}}}
    if part == "lifecycle":
        rules = []
        for r in desired["lifecycle"]:
            rule = {"ID": r["id"], "Filter": {"Prefix": ""}, "Status": r["status"]}
            if r["delete_markers"]:
                rule["Expiration"] = {"ExpiredObjectDeleteMarker": True}
            if r["noncurrent_days"]:
                rule["NoncurrentVersionExpiration"] = {"NoncurrentDays": int(r["noncurrent_days"])}
            rule["AbortIncompleteMultipartUpload"] = {"DaysAfterInitiation": int(r["abort_days"])}
            rules.append(rule)
        return {"Rule": rules}
    if part == "public_access":
        return {k: True for k in PAB}
    if part == "ownership":
        return {"Rule": {"ObjectOwnership": desired["ownership"]}}
    if part == "encryption":
        return {"Rule": {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": desired["encryption"]}}}
    if part == "policy":
        return desired["policy"]
    if part == "tags":
        tags = {**((state or {}).get("tags") or {}), **desired["tags"]}
        return {"TagSet": {"Tag": [{"Key": k, "Value": v} for k, v in tags.items()]}}
    raise ValueError(part)


def _result(reads, action):
    r = (reads or {}).get(action) or {}
    return r if isinstance(r, dict) else {}


def _code(r):
    return ((r or {}).get("error") or {}).get("code") or ""


def mainbus_aws_bucket_state(reads):
    """The flat state of a bucket from the module's answers by action
    (HeadBucket, GetBucketLocation and each part's Get...)."""
    head = _result(reads, "HeadBucket")
    if not head or _code(head) in ("NotFound", "NoSuchBucket"):
        return {"exists": False}
    out = {"exists": True}
    loc = _result(reads, "GetBucketLocation").get("result") or {}
    region = loc.get("LocationConstraint", loc) if isinstance(loc, dict) else loc
    out["region"] = _text(region if not isinstance(region, dict) else "") or "us-east-1"
    ver = _result(reads, "GetBucketVersioning").get("result") or {}
    out["versioning"] = _text(ver.get("Status")) if isinstance(ver, dict) else ""
    lock = _result(reads, "GetObjectLockConfiguration")
    if lock:
        doc = lock.get("result") or {}
        rule = ((doc.get("Rule") or [{}])[0] if isinstance(doc.get("Rule"), list) else doc.get("Rule")) or {}
        ret = (rule.get("DefaultRetention") if isinstance(rule, dict) else None) or {}
        out["lock"] = ({"enabled": _text(doc.get("ObjectLockEnabled")), "mode": _text(ret.get("Mode")),
                        "days": _text(ret.get("Days"))} if not _code(lock) and doc else None)
    rules = []
    for r in _list((_result(reads, "GetBucketLifecycleConfiguration").get("result") or {}).get("Rule")):
        if not isinstance(r, dict):
            continue
        exp = r.get("Expiration") if isinstance(r.get("Expiration"), dict) else {}
        nve = r.get("NoncurrentVersionExpiration") if isinstance(r.get("NoncurrentVersionExpiration"), dict) else {}
        amu = (r.get("AbortIncompleteMultipartUpload")
               if isinstance(r.get("AbortIncompleteMultipartUpload"), dict) else {})
        rules.append({"id": _text(r.get("ID")), "status": _text(r.get("Status")),
                      "abort_days": _text(amu.get("DaysAfterInitiation")),
                      "noncurrent_days": _text(nve.get("NoncurrentDays")),
                      "delete_markers": _text(exp.get("ExpiredObjectDeleteMarker")).lower()})
    out["lifecycle"] = rules
    pab = _result(reads, "GetPublicAccessBlock").get("result") or {}
    out["public_access"] = {k: _text(pab.get(k)).lower() for k in PAB} if isinstance(pab, dict) and pab else {}
    own = _result(reads, "GetBucketOwnershipControls").get("result") or {}
    rule = own.get("Rule") if isinstance(own, dict) else None
    rule = rule[0] if isinstance(rule, list) and rule else rule
    out["ownership"] = _text((rule or {}).get("ObjectOwnership")) if isinstance(rule, dict) else ""
    enc = _result(reads, "GetBucketEncryption").get("result") or {}
    rule = enc.get("Rule") if isinstance(enc, dict) else None
    rule = rule[0] if isinstance(rule, list) and rule else rule
    default = (rule or {}).get("ApplyServerSideEncryptionByDefault") if isinstance(rule, dict) else None
    out["encryption"] = _text((default or {}).get("SSEAlgorithm")) if isinstance(default, dict) else ""
    pol = (_result(reads, "GetBucketPolicy").get("result") or {}).get("Policy")
    if isinstance(pol, str):
        try:
            pol = json.loads(pol)
        except ValueError:
            pass
    out["policy"] = pol or None
    tagset = (_result(reads, "GetBucketTagging").get("result") or {}).get("TagSet")
    tags = _list((tagset or {}).get("Tag")) if isinstance(tagset, dict) else _list(tagset)
    out["tags"] = {_text(t.get("Key")): _text(t.get("Value")) for t in tags if isinstance(t, dict)}
    return out


def _policy_equal(a, b):
    def norm(p):
        if not isinstance(p, dict):
            return p
        sts = []
        for s in _list(p.get("Statement")):
            s = dict(s)
            for k in ("Action", "Resource"):
                if isinstance(s.get(k), list):
                    s[k] = sorted(s[k])
                elif k in s:
                    s[k] = [s[k]]
            sts.append(json.dumps(s, sort_keys=True))
        return {"Version": p.get("Version"), "Statement": sorted(sts)}
    return norm(a) == norm(b)


def mainbus_aws_bucket_changes(state, desired):
    """The parts of desired the bucket lacks, in the order they are
    written; every part for a bucket that does not exist yet. A part
    desired holds as None is not MainBus's to keep (Object Lock on stage
    lab, versioning of Loki's bucket)."""
    if not state.get("exists"):
        return [p for p in PARTS if desired.get(p) is not None]
    out = []
    for part in PARTS:
        want = desired.get(part)
        if want is None:
            continue
        have = state.get(part)
        same = _policy_equal(have, want) if part == "policy" else have == want
        if part == "tags":
            same = all((have or {}).get(k) == v for k, v in want.items())
        if not same:
            out.append(part)
    return out


def mainbus_aws_bucket_problems(state, reads, what, bucket, env, region, lock_required, kind):
    """What stops mainbus up for a bucket (and the preflight), each with
    its fix. reads: the module's answers by action (their errors)."""
    head = _result(reads, "HeadBucket")
    code = _code(head)
    user = f"mainbus-{env}-{kind.replace('_', '-')}"
    if code in ("Forbidden", "AccessDenied", "403"):
        return [f"The {what} bucket {bucket} answers HeadBucket with 403 to the {kind} key: S3's names are global,"
                f" and a bucket of that name in another account is never touched (x-amz-expected-bucket-owner), or"
                f" the IAM user {user} lacks s3:ListBucket on it. Choose another name in environment.yml"
                f" (https://docs.hardstaq.com/mainbus/naming.html, at most 8 more letters or digits), or update the stack mainbus-{env}-iam"
                f" (mainbus aws-bootstrap -e {env})."]
    if code in ("PermanentRedirect", "301"):
        return [f"The {what} bucket {bucket} is in another region than aws.backup_region {region} (S3 answered"
                f" {code}). Both buckets live in aws.backup_region (ADR-0046, \"The buckets\"): set it to the"
                " bucket's region, or choose another bucket name."]
    if code and code not in ("NotFound", "NoSuchBucket"):
        return [f"S3 did not answer HeadBucket for the {what} bucket {bucket} with the {kind} key: {code}."]
    errors = [f"{a}: {_code(r)}" for a, r in (reads or {}).items()
              if a != "HeadBucket" and _code(r) and _code(r) not in NOT_SET]
    if errors:
        return [f"S3 refused reading the {what} bucket {bucket} with the {kind} key ({'; '.join(errors)}): the"
                f" IAM user {user}'s policy lacks a read (mainbus aws-bootstrap -e {env}, then update the stack"
                f" mainbus-{env}-iam)."]
    if not state.get("exists"):
        return []
    out = []
    if state.get("region") != region:
        out.append(f"The {what} bucket {bucket} is in {state.get('region')}, not aws.backup_region {region}. Both"
                   " buckets live there (ADR-0046, \"The buckets\"): set aws.backup_region and backup_store.region"
                   " to the bucket's region, or choose another bucket name.")
    if what == "backup" and lock_required and (state.get("lock") or {}).get("enabled") != "Enabled":
        out.append(f"The backup bucket {bucket} has no Object Lock, which stage pre and prod require (ADR-0031,"
                   " ADR-0046): mainbus up creates the bucket with it, and does not turn it on for a bucket made"
                   " without. Turn it on in the S3 console (Properties, Object Lock) with versioning on, and check there"
                   " that it is on, or delete the empty"
                   " bucket and run mainbus up again.")
    return out


def mainbus_aws_sts_answer(text):
    """{status, account, arn, code} of files/sts-identity.sh's output."""
    text = str(text or "")
    status = re.findall(r"(?m)^HTTP ([0-9]{3})", text)

    def tag(name):
        m = re.search(rf"<{name}>([^<]*)</{name}>", text)
        return m.group(1).strip() if m else ""
    return {"status": int(status[-1]) if status else 0, "account": tag("Account"), "arn": tag("Arn"),
            "code": tag("Code")}


def mainbus_aws_typed_identity_problem(text, name, env, account):
    """What is wrong with the identity a typed key (backup-store,
    logs-store) answers, or ''."""
    a = mainbus_aws_sts_answer(text)
    user = f"mainbus-{env}-{name}"
    want = f"arn:aws:iam::{account}:user/{user}"
    fix = (f"Make an access key for the IAM user {user} in the IAM console and type it with mainbus secret-set -e"
           f" {env} --file {'backup/backup-store' if name == 'backup-store' else 'monitoring/logs-store'}"
           ".sops.yaml --force (https://docs.hardstaq.com/mainbus/aws.html#the-buckets).")
    if a["status"] != 200:
        return (f"AWS refused the typed key {name} (sts:GetCallerIdentity: HTTP {a['status']}"
                f"{' ' + a['code'] if a['code'] else ''}): it is revoked or mistyped. {fix}")
    if a["account"] != str(account):
        return f"The typed key {name} belongs to the account {a['account'] or '?'}, not aws.account_id {account}. {fix}"
    if a["arn"] != want:
        operator = re.search(rf":user/mainbus-{re.escape(str(env))}-(cluster-read|cluster-write|cluster-failover|"
                             r"backup-write)$", a["arn"])
        why = (" an operator's key, which never goes into the cluster (ADR-0046, \"Credentials\")" if operator
               else f" not its own user's ({want})")
        return f"The typed key {name} is {a['arn'] or '?'}'s:{why}. {fix}"
    return ""


def mainbus_aws_typed_identity_pair(pair, env, account):
    """mainbus_aws_typed_identity_problem of (output, name)."""
    text, name = pair
    return mainbus_aws_typed_identity_problem(text, name, env, account)


def mainbus_aws_caller_problem(result, kind, env, account):
    """What is wrong with sts:GetCallerIdentity's answer for an operator
    kind, or '' (the same judgement as roles/aws_nodes')."""
    r = (result or {}).get("result") or {}
    err = (result or {}).get("error") or {}
    user = f"mainbus-{env}-{kind.replace('_', '-')}"
    want = f"arn:aws:iam::{account}:user/{user}"
    fix = f"mainbus aws-key-set -e {env} --kind {kind} --force"
    if err or (result or {}).get("failed") or not r:
        return (f"AWS refused the {kind} key (sts:GetCallerIdentity: {err.get('code') or 'no answer'}): make a new"
                f" access key for the IAM user {user}, then {fix}.")
    if str(r.get("Account", "")) != str(account) or str(r.get("Arn", "")) != want:
        return (f"The {kind} key is {r.get('Arn') or '?'}'s, not the IAM user {user}'s of account {account}"
                f" ({want}). Make a key for {user}, then {fix}.")
    return ""


def mainbus_aws_caller_problems(results, env, account):
    """mainbus_aws_caller_problem of each loop result (its item the kind)."""
    out = [mainbus_aws_caller_problem(r, str(r.get("item")), env, account) for r in results or []
           if isinstance(r, dict) and not r.get("skipped")]
    return [p for p in out if p]


def mainbus_aws_buckets_missing_kinds(kinds):
    """The kinds whose two variables (MAINBUS_AWS_<KIND>_ACCESS_KEY_ID and
    ..._SECRET_ACCESS_KEY) bin/mainbus did not set for this
    ansible-playbook process. Only their presence is read."""
    out = []
    for kind in kinds or []:
        prefix = f"MAINBUS_AWS_{str(kind).upper()}_"
        if not (os.environ.get(prefix + "ACCESS_KEY_ID") and os.environ.get(prefix + "SECRET_ACCESS_KEY")):
            out.append(str(kind))
    return out


def mainbus_aws_bucket_actions(part):
    """{get, put}: the S3 actions that read and write a part."""
    return {"get": GET[part], "put": PUT[part]}


class FilterModule:
    def filters(self):
        return {
            "mainbus_aws_bucket_policy": mainbus_aws_bucket_policy,
            "mainbus_aws_bucket_desired": mainbus_aws_bucket_desired,
            "mainbus_aws_bucket_body": mainbus_aws_bucket_body,
            "mainbus_aws_bucket_state": mainbus_aws_bucket_state,
            "mainbus_aws_bucket_changes": mainbus_aws_bucket_changes,
            "mainbus_aws_bucket_problems": mainbus_aws_bucket_problems,
            "mainbus_aws_sts_answer": mainbus_aws_sts_answer,
            "mainbus_aws_typed_identity_problem": mainbus_aws_typed_identity_problem,
            "mainbus_aws_typed_identity_pair": mainbus_aws_typed_identity_pair,
            "mainbus_aws_caller_problem": mainbus_aws_caller_problem,
            "mainbus_aws_caller_problems": mainbus_aws_caller_problems,
            "mainbus_aws_buckets_missing_kinds": mainbus_aws_buckets_missing_kinds,
            "mainbus_aws_bucket_actions": mainbus_aws_bucket_actions,
        }
