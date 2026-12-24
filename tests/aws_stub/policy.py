"""Least privilege in the tests: whether a kind's policy
(ansible/roles/aws_bootstrap/vars/policies.yml) allows an API call.

moto enforces no IAM, so the harness logs (kind, service, action) of every
call and each suite asserts here that its policy allows it: allowed(kind,
service, action, bucket=None) is True when an Allow statement names the
IAM action (wildcards as IAM reads them) and no Deny statement without a
condition does. Conditions (region, tags) are not evaluated: they narrow
what an Allow gives and are for the IAM Policy Simulator and mainbus
aws-smoke to check on an AWS account. Resources are compared for
S3 only, by bucket, so the backup bucket's denies hold.

The API action is mapped to its IAM action where they differ (S3's bucket
configuration calls, HeadBucket). sts:GetCallerIdentity needs no
permission.

    python tests/aws_stub/policy.py <kind> <service> <action> [bucket]
"""

import fnmatch
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
POLICIES = ROOT / "ansible/roles/aws_bootstrap/vars/policies.yml"

# The IAM action of an API action, where the two differ.
IAM_ACTION = {
    ("s3", "HeadBucket"): "ListBucket",
    ("s3", "GetObjectLockConfiguration"): "GetBucketObjectLockConfiguration",
    ("s3", "PutObjectLockConfiguration"): "PutBucketObjectLockConfiguration",
    ("s3", "GetBucketLifecycleConfiguration"): "GetLifecycleConfiguration",
    ("s3", "PutBucketLifecycleConfiguration"): "PutLifecycleConfiguration",
    ("s3", "GetPublicAccessBlock"): "GetBucketPublicAccessBlock",
    ("s3", "PutPublicAccessBlock"): "PutBucketPublicAccessBlock",
    ("s3", "GetBucketEncryption"): "GetEncryptionConfiguration",
    ("s3", "PutBucketEncryption"): "PutEncryptionConfiguration",
    ("s3", "ListObjectsV2"): "ListBucket",
    ("s3", "HeadObject"): "GetObject",
}
# Calls every identity may make.
FREE = {("sts", "GetCallerIdentity")}


def values(env="aws-sample", account="123456789012", region="eu-central-1", backup_region="eu-west-1"):
    """The placeholders of policies.yml for an environment (its buckets by
    the naming rule)."""
    bucket = "mainbus" + env.replace("-", "")
    return {"account": account, "region": region, "backup_region": backup_region, "env": env,
            "backup_bucket": bucket, "logs_bucket": bucket + "logs"}


def _fill(node, vals):
    if isinstance(node, str):
        for k, v in vals.items():
            node = node.replace("{" + k + "}", v)
        return node
    if isinstance(node, list):
        return [_fill(n, vals) for n in node]
    if isinstance(node, dict):
        return {k: _fill(v, vals) for k, v in node.items()}
    return node


def load(**kw):
    """Every kind's statements with the placeholders filled."""
    doc = yaml.safe_load(POLICIES.read_text())["aws_bootstrap_policies"]
    return _fill(doc, values(**kw))


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _resource_matches(resources, bucket):
    """Whether a statement's resources reach bucket (S3), any when no bucket
    is given or a resource is not S3."""
    if bucket is None:
        return True
    for r in _as_list(resources):
        if r == "*":
            return True
        if r.startswith("arn:aws:s3:::") and fnmatch.fnmatchcase(bucket, r[len("arn:aws:s3:::"):].split("/")[0]):
            return True
    return False


class Policies:
    def __init__(self, **kw):
        self.doc = load(**kw)

    def iam_action(self, service, action):
        return f"{service}:{IAM_ACTION.get((service, action), action)}"

    def allowed(self, kind, service, action, bucket=None):
        if (service, action) in FREE:
            return True
        name = self.iam_action(service, action)
        statements = self.doc.get(kind) or []
        allow = deny = False
        for st in statements:
            if not any(fnmatch.fnmatchcase(name.lower(), a.lower()) for a in _as_list(st["Action"])):
                continue
            if not _resource_matches(st.get("Resource", "*"), bucket if service == "s3" else None):
                continue
            if st["Effect"] == "Allow":
                allow = True
            elif st["Effect"] == "Deny" and not st.get("Condition"):
                deny = True
        return allow and not deny

    def refused(self, log):
        """The entries of a harness log (GET /log) whose kind's policy does
        not allow them: what a suite fails on."""
        return [e for e in log if e.get("kind") and not self.allowed(e["kind"], e["service"], e["action"],
                                                                     e.get("bucket"))]


_DEFAULT = None


def allowed(kind, service, action, bucket=None, **kw):
    """allowed() of the aws-sample environment's policies (or **kw's)."""
    global _DEFAULT
    if kw:
        return Policies(**kw).allowed(kind, service, action, bucket)
    if _DEFAULT is None:
        _DEFAULT = Policies()
    return _DEFAULT.allowed(kind, service, action, bucket)


if __name__ == "__main__":
    print("allowed" if allowed(*sys.argv[1:5]) else "refused")
