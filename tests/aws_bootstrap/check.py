"""The structure of a rendered bootstrap stack (tests/aws_bootstrap/run.yml):
what least privilege means here, checked on the template itself, and the
same policies as the tests' harness reads them (tests/aws_stub/policy.py).

    python tests/aws_bootstrap/check.py <bootstrap.yaml> <env> <account> <region> <backup_region>

Checks: the six users and the node role with its instance profile, each
user with customer managed policies within IAM's 6,144 characters and 10
per user, no access key and no secret anywhere; no iam: action but
cluster_write's iam:PassRole, scoped to the node role and to EC2; no
identity allowed to delete the backup bucket or a version in it, nor any
s3 action on it but backup_write's and backup_store's; the deny statements
present, (d) to (f) as written; nothing granted that no role calls;
Elastic Load Balancing's service-linked role; every Allow on all
resources bound to a region; no placeholder left; the template under
CloudFormation's 51,200 bytes; the budget. Then policy.py's judgement of
typical calls per kind.
"""

import fnmatch
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/aws_stub"))
import policy  # noqa: E402

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def as_list(v):
    return v if isinstance(v, list) else [v]


def statements_of(doc):
    return [st for st in doc["Statement"]]


def main():
    path, env, account, region, backup_region = sys.argv[1:6]
    raw = Path(path).read_text()
    tpl = yaml.safe_load(raw)
    resources = tpl["Resources"]
    bucket = "mainbus" + env.replace("-", "")
    logs = bucket + "logs"

    check(len(raw.encode()) < 51200, f"template of {len(raw.encode())} bytes, under 51,200")
    check(not re.search(r"\{(account|region|backup_region|env|backup_bucket|logs_bucket)\}", raw),
          "no placeholder left")
    check("AWS::IAM::AccessKey" not in raw and "SecretAccessKey" not in raw, "no access key, no secret")
    check(not re.search("[\u2013\u2014]", raw), "no en or em dash")

    users = {r["Properties"]["UserName"]: k for k, r in resources.items() if r["Type"] == "AWS::IAM::User"}
    kinds = ["cluster_read", "cluster_write", "cluster_failover", "backup_write", "backup_store", "logs_store"]
    check(sorted(users) == sorted(f"mainbus-{env}-{k.replace('_', '-')}" for k in kinds), f"the six users {users}")
    for user, logical in users.items():
        tags = resources[logical]["Properties"].get("Tags")
        check(tags == [{"Key": "mainbus/env", "Value": env}], f"{user} tagged mainbus/env")

    managed = {k: r for k, r in resources.items() if r["Type"] == "AWS::IAM::ManagedPolicy"}
    per_user = {}
    by_kind = {}
    for logical, r in managed.items():
        props = r["Properties"]
        (ref,) = [u["Ref"] for u in props["Users"]]
        per_user.setdefault(ref, []).append(logical)
        size = len(re.sub(r"\s", "", json.dumps(props["PolicyDocument"], separators=(",", ":"))))
        check(size <= 6144, f"{props['ManagedPolicyName']}: {size} characters, within 6,144")
        check(props["PolicyDocument"]["Version"] == "2012-10-17", f"{props['ManagedPolicyName']} version")
        kind = next(k for k in kinds if logical.startswith("".join(p.title() for p in k.split("_")) + "Policy"))
        by_kind.setdefault(kind, []).extend(statements_of(props["PolicyDocument"]))
    check(sorted(per_user) == sorted(users.values()), "every user has its policies")
    check(all(len(v) <= 10 for v in per_user.values()), f"at most 10 managed policies a user {per_user}")

    role = resources["NodeRole"]["Properties"]
    check(role["RoleName"] == f"mainbus-{env}-node", "the node role's name")
    trust = role["AssumeRolePolicyDocument"]["Statement"]
    check(trust == [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}],
          "the node role is EC2's only")
    profile = resources["NodeInstanceProfile"]["Properties"]
    check(profile["InstanceProfileName"] == f"mainbus-{env}-node" and profile["Roles"] == [{"Ref": "NodeRole"}],
          "the instance profile holds the node role")
    by_kind["node"] = [st for p in role["Policies"] for st in statements_of(p["PolicyDocument"])]

    every = [(k, st) for k, sts in by_kind.items() for st in sts]
    allows = [(k, st) for k, st in every if st["Effect"] == "Allow"]
    iam = [(k, a) for k, st in allows for a in as_list(st["Action"]) if a.lower().startswith("iam:")]
    check(iam == [("cluster_write", "iam:PassRole")], f"no iam action but cluster_write's PassRole: {iam}")
    (pass_role,) = [st for k, st in allows if "iam:PassRole" in as_list(st["Action"])]
    check(pass_role["Resource"] == f"arn:aws:iam::{account}:role/mainbus-{env}-node"
          and pass_role["Condition"] == {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}},
          "PassRole scoped to the node role and to EC2")
    check(not any(a == "*" or a.endswith(":*") for _, st in allows for a in as_list(st["Action"])),
          "no Allow of a whole service")

    def reaches(st, bucket_name):
        return any(r in (f"arn:aws:s3:::{bucket_name}", f"arn:aws:s3:::{bucket_name}/*", "*")
                   for r in as_list(st.get("Resource", "*")))

    for action in ("s3:DeleteBucket", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention",
                   "s3:PutObjectRetention", "s3:DeleteBucketPolicy"):
        allowed = [k for k, st in allows if reaches(st, bucket)
                   and any(fnmatch.fnmatchcase(action.lower(), a.lower()) for a in as_list(st["Action"]))]
        check(allowed == [], f"nobody allowed {action} on the backup bucket {allowed}")
    on_backup = sorted({k for k, st in allows if any(a.startswith("s3:") for a in as_list(st["Action"]))
                        and reaches(st, bucket) and k not in ("cluster_read",)})
    check(on_backup == ["backup_store", "backup_write"], f"s3 writes on the backup bucket: {on_backup}")

    sids = {(k, st.get("Sid")) for k, st in every if st["Effect"] == "Deny"}
    for wanted in [("cluster_write", "DenyOtherEnvironmentsResources"), ("cluster_write", "DenyOtherEnvironmentsTags"),
                   ("cluster_write", "DenyDestroyingUntagged"), ("cluster_write", "DenyTheBackupBucket"),
                   ("cluster_write", "DenyTaggingUntagged"), ("cluster_write", "DenyImportingIntoTheStack"),
                   ("cluster_write", "DenyChangingUntaggedSecurityGroups"),
                   ("backup_write", "NeverDeleteTheBackups"), ("backup_store", "NeverAVersionOrTheConfiguration")]:
        check(wanted in sids, f"deny {wanted[1]} of {wanted[0]}")
    deny = {st.get("Sid"): st for k, st in every if k == "cluster_write" and st["Effect"] == "Deny"}
    check(deny["DenyOtherEnvironmentsResources"]["Condition"] == {
              "Null": {"aws:ResourceTag/mainbus/env": "false"},
              "StringNotEquals": {"aws:ResourceTag/mainbus/env": env}},
          "the environment deny compares the tag to this environment")
    check(deny["DenyTheBackupBucket"]["Action"] == "s3:*" and "Condition" not in deny["DenyTheBackupBucket"]
          and sorted(as_list(deny["DenyTheBackupBucket"]["Resource"]))
          == [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
          "deny (d): every s3 action on the backup bucket and its objects, unconditionally")
    # (c): every destroying, stopping or cutting-off action cluster_write
    # is allowed on all resources is denied on a resource without the tag;
    # a security group's rules on an untagged group only (the stack's rules
    # are never tagged).
    destroying = deny["DenyDestroyingUntagged"]
    check(as_list(destroying["Resource"]) == ["*"]
          and destroying["Condition"] == {"Null": {"aws:ResourceTag/mainbus/env": "true"}},
          "deny (c): on any resource without the environment tag")
    groups = deny["DenyChangingUntaggedSecurityGroups"]
    check(sorted(as_list(groups["Action"])) == ["ec2:ModifySecurityGroupRules", "ec2:RevokeSecurityGroupEgress",
                                                 "ec2:RevokeSecurityGroupIngress"]
          and as_list(groups["Resource"]) == [f"arn:aws:ec2:{region}:{account}:security-group/*"]
          and groups["Condition"] == {"Null": {"aws:ResourceTag/mainbus/env": "true"},
                                      "StringNotEquals": {"aws:CalledViaFirst": "cloudformation.amazonaws.com"}},
          "deny (c): no rule revoked or changed on an untagged security group but by CloudFormation for the stack")
    in_c = set(as_list(destroying["Action"])) | set(as_list(groups["Action"]))
    for action in ("ec2:TerminateInstances", "ec2:StopInstances", "ec2:ModifyInstanceAttribute",
                   "ec2:ModifyInstanceMetadataOptions", "ec2:DeleteVolume", "ec2:DetachVolume", "ec2:DeleteSnapshot",
                   "ec2:DeregisterImage", "ec2:ReleaseAddress", "ec2:DisassociateAddress",
                   "ec2:UnassignPrivateIpAddresses", "ec2:DeleteNetworkInterface", "ec2:DeleteSecurityGroup",
                   "ec2:RevokeSecurityGroupIngress", "ec2:RevokeSecurityGroupEgress", "ec2:ModifySecurityGroupRules",
                   "ec2:DeleteSubnet", "ec2:DeleteVpc", "ec2:DeleteInternetGateway", "ec2:DetachInternetGateway",
                   "ec2:DeleteRouteTable", "ec2:DeleteRoute", "ec2:ReplaceRoute", "ec2:DisassociateRouteTable",
                   "ec2:DeletePlacementGroup", "elasticloadbalancing:DeleteLoadBalancer",
                   "elasticloadbalancing:DeleteTargetGroup", "elasticloadbalancing:DeleteListener",
                   "elasticloadbalancing:ModifyListener", "elasticloadbalancing:DeregisterTargets"):
        check(action in in_c, f"deny (c) covers {action} on an untagged resource")
    # And no destroying action is granted on all resources outside (c):
    # what a new allow adds must go into the deny too. DeleteTags and
    # RemoveTags are deny (e)'s.
    granted_all = {a for k, st in allows if k == "cluster_write" and as_list(st.get("Resource")) == ["*"]
                   for a in as_list(st["Action"])}
    destructive = {a for a in granted_all
                   if re.match(r"^(ec2|elasticloadbalancing):(Delete|Detach|Deregister|Disassociate|Unassign|"
                               r"Terminate|Stop|Release|Revoke|Replace)", a)}
    left = sorted(destructive - in_c - {"ec2:DeleteTags"})
    check(left == [], f"every destroying action granted on all resources is in deny (c) {left}")
    tagging = deny["DenyTaggingUntagged"]
    check(sorted(as_list(tagging["Action"])) == ["ec2:CreateTags", "ec2:DeleteTags", "elasticloadbalancing:AddTags",
                                                  "elasticloadbalancing:RemoveTags"]
          and tagging["Condition"] == {"Null": {"aws:ResourceTag/mainbus/env": "true", "ec2:CreateAction": "true"},
                                       "StringNotEquals": {"aws:CalledViaFirst": "cloudformation.amazonaws.com"}}
          and f"arn:aws:ec2:{region}:{account}:*/*" in as_list(tagging["Resource"])
          and f"arn:aws:ec2:{region}::image/*" in as_list(tagging["Resource"])
          and f"arn:aws:ec2:{region}::snapshot/*" in as_list(tagging["Resource"]),
          "deny (e): no tag put on or taken off an untagged resource, snapshots included, but at its creation or "
          "by CloudFormation")
    importing = deny["DenyImportingIntoTheStack"]
    check(importing["Action"] == "cloudformation:CreateChangeSet"
          and importing["Condition"] == {"ForAnyValue:StringLike": {"cloudformation:ImportResourceTypes": "*"}},
          "deny (f): no resource imported into the stack")
    never_called = {"ec2:StopInstances", "ec2:RebootInstances", "ec2:CreateVolume", "ec2:AttachVolume",
                    "ec2:ModifyVolume", "ec2:GetConsoleOutput", "ec2:CreateReplaceRootVolumeTask"}
    granted = {a for k, st in allows if k == "cluster_write" for a in as_list(st["Action"])}
    check(not never_called & granted, f"cluster_write is not granted what no role calls: {never_called & granted}")

    slr = resources.get("ElasticLoadBalancingServiceLinkedRole") or {}
    params = tpl.get("Parameters", {}).get("ElbServiceLinkedRole", {})
    check(slr.get("Type") == "AWS::IAM::ServiceLinkedRole"
          and slr.get("Properties") == {"AWSServiceName": "elasticloadbalancing.amazonaws.com"}
          and slr.get("DeletionPolicy") == "Retain" and slr.get("UpdateReplacePolicy") == "Retain"
          and slr.get("Condition") == "CreateElasticLoadBalancingServiceLinkedRole"
          and params.get("AllowedValues") == ["create", "exists"] and params.get("Default") == "create"
          and tpl["Conditions"]["CreateElasticLoadBalancingServiceLinkedRole"]
          == {"Fn::Equals": [{"Ref": "ElbServiceLinkedRole"}, "create"]},
          "Elastic Load Balancing's service-linked role made by the stack's deploy (create, or exists), retained")

    unbound = [(k, st.get("Sid")) for k, st in allows if as_list(st.get("Resource")) == ["*"]
               and (st.get("Condition") or {}).get("StringEquals", {}).get("aws:RequestedRegion") != region]
    check(unbound == [], f"every Allow on all resources is bound to {region}: {unbound}")
    logs_write = [st for k, st in allows if k == "cluster_write" and reaches(st, logs)
                  and any(a.startswith("s3:") for a in as_list(st["Action"]))]
    check(len(logs_write) == 1 and logs_write[0]["Condition"]["StringEquals"]["aws:RequestedRegion"] == backup_region
          and "s3:CreateBucket" in logs_write[0]["Action"], "cluster_write makes the logs bucket in the backup region")

    budget = [r for r in resources.values() if r["Type"] == "AWS::Budgets::Budget"]
    check(len(budget) == 1 and budget[0]["Properties"]["Budget"]["TimeUnit"] == "MONTHLY"
          and {s["Subscribers"][0]["SubscriptionType"] for s in budget[0]["Properties"]["NotificationsWithSubscribers"]}
          == {"EMAIL"}, "the monthly budget alert")

    # The harness's reading of the same policies.
    p = policy.Policies(env=env, account=account, region=region, backup_region=backup_region)
    expect = [
        ("cluster_read", "ec2", "DescribeInstances", None, True),
        ("cluster_read", "ec2", "RunInstances", None, False),
        ("cluster_read", "cloudformation", "CreateChangeSet", None, True),
        ("cluster_read", "cloudformation", "ExecuteChangeSet", None, False),
        ("cluster_read", "s3", "GetObjectLockConfiguration", bucket, True),
        ("cluster_read", "s3", "PutBucketVersioning", bucket, False),
        ("cluster_write", "ec2", "RunInstances", None, True),
        ("cluster_write", "ebs", "PutSnapshotBlock", None, True),
        ("cluster_write", "cloudformation", "ExecuteChangeSet", None, True),
        ("cluster_write", "s3", "CreateBucket", logs, True),
        ("cluster_write", "s3", "CreateBucket", bucket, False),
        ("cluster_write", "s3", "GetBucketVersioning", bucket, False),
        ("cluster_write", "iam", "CreateUser", None, False),
        ("cluster_failover", "ec2", "AssociateAddress", None, True),
        ("cluster_failover", "ec2", "AssignPrivateIpAddresses", None, True),
        ("cluster_failover", "ec2", "RunInstances", None, False),
        ("cluster_failover", "ec2", "DisassociateAddress", None, False),
        ("backup_write", "s3", "CreateBucket", bucket, True),
        ("backup_write", "s3", "PutObjectLockConfiguration", bucket, True),
        ("backup_write", "s3", "DeleteBucket", bucket, False),
        ("backup_write", "s3", "CreateBucket", logs, False),
        ("backup_write", "ec2", "DescribeInstances", None, False),
        ("backup_store", "s3", "PutObject", bucket, True),
        ("backup_store", "s3", "DeleteObjectVersion", bucket, False),
        ("backup_store", "s3", "PutBucketVersioning", bucket, False),
        ("logs_store", "s3", "PutObject", logs, True),
        ("logs_store", "s3", "PutObject", bucket, False),
        ("node", "ec2", "AssociateAddress", None, True),
        ("node", "ec2", "TerminateInstances", None, False),
        ("cluster_read", "sts", "GetCallerIdentity", None, True),
    ]
    for kind, service, action, b, want in expect:
        check(p.allowed(kind, service, action, b) is want,
              f"policy.py: {kind} {'may' if want else 'may not'} {service}:{action}" + (f" on {b}" if b else ""))

    if failures:
        print(f"\n{len(failures)} failed")
        sys.exit(1)
    print("\nall passed")


if __name__ == "__main__":
    main()
