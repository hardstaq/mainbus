"""The AWS module (ansible/library/mainbus_aws.py) against the tests' local
AWS (harness.py: moto behind a proxy that verifies every signature), and the
harness itself. Part of mainbus test (suite aws_stub); needs the aws-test
dependency group (uv run --group aws-test). Never reaches AWS: every
request goes to 127.0.0.1, signed with the fixed fake keys of keys.py.

1. The signer: AWS's own SigV4 test vectors, and botocore's SigV4Auth on
   fixed dates for each protocol (EC2 query, query, JSON 1.1, S3 REST XML,
   EBS direct with a binary body).
2. Through the proxy, which verifies the signature: every service round
   trips (EC2, ELBv2, CloudFormation, STS per kind, S3's bucket operations,
   CloudTrail, Service Quotas, EBS direct); a wrong secret and an unknown
   key are refused; the node role's temporary key from the IMDS stub works
   with its session token only.
3. UploadFile and UploadImage: every non-zero block written with its
   checksum and read back; the image's sha256 checked before any call (a
   wrong one starts no snapshot); a redirect to an http mirror followed;
   StartSnapshot's ClientToken idempotent.
4. Pagination (EC2 nextToken, ELBv2 NextMarker, JSON NextToken), retries
   (503 and throttling on reads; a write without an idempotency token only
   on throttling; with one on 5xx too), no redirect followed, check mode,
   allow_errors.
5. Credentials: only MAINBUS_AWS_<KIND>_*; AWS_ACCESS_KEY_ID, AWS_PROFILE,
   AWS_ENDPOINT_URL and friends ignored; ASIA and malformed keys refused;
   endpoint_override refused unless http loopback.
6. Least privilege: policy.py holds every logged call to its kind's
   policy; enforce on refuses one the policy does not allow.
7. The module through ansible-playbook -vvv (check mode too): no key in any
   output.
8. serve.py as a process: state.json, the control API, /quit.
"""

import base64
import hashlib
import importlib.util
import json
import lzma
import os
import resource
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import keys  # noqa: E402
from harness import Harness  # noqa: E402

spec = importlib.util.spec_from_file_location("mainbus_aws", ROOT / "ansible/library/mainbus_aws.py")
aws = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aws)

failures = []
OWNER = keys.ACCOUNT
BUCKET = "mainbusawssample"
FIXED_DATE = "20261209T101500Z"


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def params(**p):
    out = {k: v.get("default") for k, v in aws.ARGUMENT_SPEC.items()}
    out.update(kind="cluster_write", service="ec2", region="eu-central-1", retries=3, retry_delay=0.01)
    out.update(p)
    return out


def control(h, path, body=None):
    if path == "/fail":
        h.fail(**body)
    elif path == "/override":
        h.override(**body)


# >>> 1. The signer >>>
def signer():
    empty = hashlib.sha256(b"").hexdigest()
    vectors = [
        ([], "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),
        ([("Param2", "value2"), ("Param1", "value1")], "b97d918cfa904a5beff61c982a1b6f458b799221646efd99d3219ec94cdf2500"),
    ]
    for query, want in vectors:
        auth = aws.sign("GET", "example.amazonaws.com", "/", query, {"X-Amz-Date": "20150830T123600Z"}, empty,
                        "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "us-east-1", "service",
                        "20150830T123600Z")
        check(auth.endswith("Signature=" + want), f"AWS's SigV4 test vector {query or 'get-vanilla'}")

    from botocore.auth import S3SigV4Auth, SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    creds = aws.Credentials("cluster_write", keys.env("cluster_write"))
    client = aws.Client(creds, "eu-central-1")
    s3_client = aws.Client(creds, "eu-west-1")
    block = os.urandom(aws.EBS_BLOCK)
    cases = [
        ("ec2 query", client, aws.Call(client, "ec2", "DescribeInstances",
                                       {"Filter": [{"Name": "tag:mainbus/env", "Value": ["a b", "c/d"]}],
                                        "DryRun": True})),
        ("query", client, aws.Call(client, "cloudformation", "CreateStack",
                                   {"StackName": "mainbus-x", "Tags": [{"Key": "mainbus/env", "Value": "x"}],
                                    "TemplateBody": "{\"Resources\": {}}", "ClientRequestToken": "t-1"})),
        ("json 1.1", client, aws.Call(client, "cloudtrail", "LookupEvents",
                                      {"LookupAttributes": [{"AttributeKey": "ResourceName", "AttributeValue": "x"}]})),
        ("s3 rest-xml", s3_client, aws.Call(s3_client, "s3", "PutBucketVersioning", {}, BUCKET, {"Status": "Enabled"},
                                            OWNER)),
        ("ebs rest-json", client, aws.Call(client, "ebs", "ListSnapshotBlocks",
                                           {"SnapshotId": "snap-0123456789abcdef0", "pageToken": "a+b/c=="})),
    ]
    for name, cl, call in cases:
        method, path, query, headers, body = call.build(call.params)
        bucket = call.bucket
        cases_body = [(method, path, query, headers, body, call.service, bucket)]
        if name == "ebs rest-json":
            checksum = base64.b64encode(hashlib.sha256(block).digest()).decode()
            cases_body.append(("PUT", "/snapshots/snap-0123456789abcdef0/blocks/7", (),
                               {"content-type": "application/octet-stream", "x-amz-data-length": str(len(block)),
                                "x-amz-checksum": checksum, "x-amz-checksum-algorithm": "SHA256"}, block, "ebs", None))
        for method, path, query, headers, body, service, bucket in cases_body:
            url, sent = cl.prepare(service, method, path, query, headers, body, bucket, FIXED_DATE)
            ours = sent["Authorization"]
            req = AWSRequest(method=method, url=url, headers={k: v for k, v in sent.items() if k != "Authorization"},
                             data=body)
            req.context["timestamp"] = FIXED_DATE
            auth = (S3SigV4Auth if service == "s3" else SigV4Auth)(Credentials(*keys.KEYS["cluster_write"]), service,
                                                                     cl.region)
            theirs = auth.signature(auth.string_to_sign(req, auth.canonical_request(req)), req)
            signed = auth.signed_headers(auth.headers_to_sign(req))
            check(ours.endswith(f"SignedHeaders={signed}, Signature={theirs}"),
                  f"our signature is botocore's: {name} {method} {path}")
# <<< 1 <<<


def roundtrips(h):
    env = keys.every_env()
    run = lambda **p: aws.run(params(endpoint_override=h.url, **p), environ=env)  # noqa: E731

    for kind in keys.OPERATOR_KINDS:
        r = run(kind=kind, service="sts", action="GetCallerIdentity")
        check(not r.get("failed") and r["result"]["Arn"] == f"arn:aws:iam::{OWNER}:user/mainbus-aws-sample-"
              f"{kind.replace('_', '-')}" and r["result"]["Account"] == OWNER and r["changed"] is False,
              f"sts identity of {kind}")

    tag_spec = [{"ResourceType": "vpc", "Tag": [{"Key": "mainbus/env", "Value": "aws-sample"},
                                                {"Key": "Name", "Value": "mainbus-aws-sample"}]}]
    r = run(action="CreateVpc", params={"CidrBlock": "10.0.0.0/16", "TagSpecification": tag_spec})
    vpc = r["result"].get("vpc", {}).get("vpcId", "")
    check(not r.get("failed") and vpc.startswith("vpc-") and r["changed"], "ec2 CreateVpc with tags")
    r = run(kind="cluster_read", action="DescribeVpcs",
            params={"Filter": [{"Name": "tag:mainbus/env", "Value": ["aws-sample"]}]})
    found = r["result"].get("vpcSet", [])
    check([v["vpcId"] for v in found] == [vpc] and r["changed"] is False
          and {t["key"]: t["value"] for t in found[0]["tagSet"]}["mainbus/env"] == "aws-sample",
          "ec2 DescribeVpcs by tag, lists as lists")
    r = run(kind="cluster_read", action="DescribeInstances")
    check(r["result"].get("reservationSet") == [], "an empty EC2 set is an empty list")
    r = run(action="CreateSubnet", params={"VpcId": vpc, "CidrBlock": "10.0.1.0/24", "AvailabilityZoneId": "euc1-az2"})
    subnet = r["result"].get("subnet", {}).get("subnetId", "")
    check(subnet.startswith("subnet-") and r["result"]["subnet"]["availabilityZoneId"] == "euc1-az2",
          "ec2 CreateSubnet by AZ ID")

    r = run(service="elasticloadbalancing", action="CreateTargetGroup",
            params={"Name": "mainbus-aws-sample-https", "Protocol": "TCP", "Port": 443, "VpcId": vpc,
                    "TargetType": "ip", "Tags": [{"Key": "mainbus/env", "Value": "aws-sample"}]})
    groups = r["result"].get("TargetGroups", [])
    check(not r.get("failed") and groups and groups[0]["TargetGroupName"] == "mainbus-aws-sample-https",
          f"elbv2 CreateTargetGroup with member lists {r.get('msg', '')}")
    r = run(kind="cluster_read", service="elasticloadbalancing", action="DescribeLoadBalancers")
    check(r["result"].get("LoadBalancers") == [], "an empty query plural is an empty list")

    template = {"Resources": {"Vpc": {"Type": "AWS::EC2::VPC", "Properties": {"CidrBlock": "10.9.0.0/16"}}},
                "Outputs": {"VpcId": {"Value": {"Ref": "Vpc"}}}}
    r = run(service="cloudformation", action="CreateStack",
            params={"StackName": "mainbus-aws-sample", "TemplateBody": json.dumps(template),
                    "ClientRequestToken": "mainbus-aws-sample-1", "EnableTerminationProtection": True,
                    "Tags": [{"Key": "mainbus/env", "Value": "aws-sample"}]})
    check(not r.get("failed") and r["result"].get("StackId", "").startswith("arn:aws:cloudformation:"),
          f"cloudformation CreateStack {r.get('msg', '')}")
    r = run(kind="cluster_read", service="cloudformation", action="DescribeStacks",
            params={"StackName": "mainbus-aws-sample"})
    stacks = r["result"].get("Stacks", [])
    outputs = {o["OutputKey"]: o["OutputValue"] for o in (stacks[0].get("Outputs") or [])} if stacks else {}
    check(stacks and stacks[0]["StackStatus"] == "CREATE_COMPLETE" and outputs.get("VpcId", "").startswith("vpc-"),
          "cloudformation DescribeStacks with Outputs")

    r = run(kind="cluster_read", service="cloudtrail", action="LookupEvents",
            params={"LookupAttributes": [{"AttributeKey": "ResourceName", "AttributeValue": vpc}]})
    check(r["result"] == {"Events": []}, "cloudtrail LookupEvents")
    r = run(kind="cluster_read", service="servicequotas", action="GetServiceQuota",
            params={"ServiceCode": "ec2", "QuotaCode": "L-1216C47A"})
    check(r["result"].get("Quota", {}).get("Value") == 32.0, "servicequotas GetServiceQuota")

    s3 = dict(kind="backup_write", service="s3", region="eu-west-1", bucket=BUCKET)
    owned = dict(expected_bucket_owner=OWNER, **s3)
    r = run(action="HeadBucket", allow_errors=["NotFound"], **owned)
    check(r["status"] == 404 and r["error"]["code"] == "NotFound" and not r.get("failed"), "s3 HeadBucket of none")
    r = run(action="CreateBucket", params={"ObjectLockEnabledForBucket": True, "ObjectOwnership": "BucketOwnerEnforced"},
            **s3)
    check(not r.get("failed") and r["changed"], f"s3 CreateBucket with Object Lock {r.get('msg', '')}")
    lifecycle = {"Rule": [{"ID": "noncurrent", "Status": "Enabled", "Filter": {"Prefix": ""},
                           "NoncurrentVersionExpiration": {"NoncurrentDays": 15},
                           "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 2}}]}
    puts = [("PutBucketVersioning", {"Status": "Enabled"}),
            ("PutObjectLockConfiguration", {"ObjectLockEnabled": "Enabled",
                                            "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 14}}}),
            ("PutBucketLifecycleConfiguration", lifecycle),
            ("PutPublicAccessBlock", {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True,
                                      "RestrictPublicBuckets": True}),
            ("PutBucketEncryption", {"Rule": {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}}),
            ("PutBucketOwnershipControls", {"Rule": {"ObjectOwnership": "BucketOwnerEnforced"}}),
            ("PutBucketPolicy", {"Version": "2012-10-17", "Statement": [
                {"Sid": "NoDelete", "Effect": "Deny", "Principal": "*", "Action": "s3:DeleteBucket",
                 "Resource": f"arn:aws:s3:::{BUCKET}"}]}),
            ("PutBucketTagging", {"TagSet": {"Tag": [{"Key": "mainbus/env", "Value": "aws-sample"}]}})]
    for action, body in puts:
        r = run(action=action, body=body, **owned)
        check(not r.get("failed") and r["changed"], f"s3 {action} {r.get('msg', '')}")
    gets = {
        "GetBucketLocation": lambda x: x == {"LocationConstraint": "eu-west-1"},
        "GetBucketVersioning": lambda x: x == {"Status": "Enabled"},
        "GetObjectLockConfiguration": lambda x: x["Rule"][0]["DefaultRetention"]["Mode"] == "COMPLIANCE"
        and x["Rule"][0]["DefaultRetention"]["Days"] == "14",
        "GetBucketLifecycleConfiguration": lambda x: x["Rule"][0]["NoncurrentVersionExpiration"]["NoncurrentDays"] == "15",
        "GetPublicAccessBlock": lambda x: x["BlockPublicAcls"] == "true",
        "GetBucketEncryption": lambda x: x["Rule"][0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256",
        "GetBucketOwnershipControls": lambda x: x["Rule"][0]["ObjectOwnership"] == "BucketOwnerEnforced",
        "GetBucketPolicy": lambda x: x["Policy"]["Statement"][0]["Sid"] == "NoDelete",
        "GetBucketTagging": lambda x: x["TagSet"]["Tag"][0]["Value"] == "aws-sample",
        "HeadBucket": lambda x: x == {"BucketRegion": "eu-west-1"},
    }
    for action, ok in gets.items():
        r = run(action=action, **owned)
        try:
            good = not r.get("failed") and ok(r["result"]) and r["changed"] is False
        except (KeyError, IndexError, TypeError):
            good = False
        check(good, f"s3 {action}: {r['result']}")

    r = run(action="GetBucketVersioning", **s3)
    check(r.get("failed") and "expected_bucket_owner" in r["msg"], "s3 without the expected owner is refused")
    r = run(action="GetBucketVersioning", **{**owned, "bucket": "mainbus.aws"})
    check(r.get("failed") and "no dots" in r["msg"], "a bucket name with dots is refused")
    r = run(action="ListObjectsV2", **owned)
    check(r.get("failed") and "not one MainBus sends" in r["msg"], "an object operation is refused")
    check(h.refused() == [], f"every call allowed by its kind's policy: {h.refused()}")
    return vpc


def failures_and_identities(h):
    env = keys.every_env()
    wrong = dict(env, MAINBUS_AWS_CLUSTER_READ_SECRET_ACCESS_KEY="x" * 40)
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url), environ=wrong)
    check(r.get("failed") and r["error"]["code"] == "SignatureDoesNotMatch" and "x" * 40 not in json.dumps(r),
          "a wrong secret is refused by the proxy")
    unknown = dict(env, MAINBUS_AWS_CLUSTER_READ_ACCESS_KEY_ID="AKIA" + "Z" * 16)
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url), environ=unknown)
    check(r.get("failed") and r["error"]["code"] == "AuthFailure", "an unknown key is refused")
    r = aws.run(params(kind="cluster_read", service="s3", action="GetBucketVersioning", bucket=BUCKET,
                       expected_bucket_owner=OWNER, region="eu-west-1", endpoint_override=h.url), environ=wrong)
    check(r.get("failed") and r["error"]["code"] == "SignatureDoesNotMatch", "a wrong secret is refused on S3 too")

    # The node role: the IMDS stub's temporary key, with its session token.
    req = urllib.request.Request(h.imds_url + "/latest/api/token", method="PUT",
                                 headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"})
    token = urllib.request.urlopen(req, timeout=5).read().decode()
    get = lambda p, t=token: urllib.request.urlopen(urllib.request.Request(  # noqa: E731
        h.imds_url + "/latest/meta-data/" + p, headers={"X-aws-ec2-metadata-token": t} if t else {}), timeout=5).read()
    try:
        get("mac", t=None)
        unauth = False
    except urllib.error.HTTPError as e:
        unauth = e.code == 401
    check(unauth, "IMDSv2 refuses a request without its token")
    mac = get("mac").decode()
    role = get("iam/security-credentials/").decode()
    creds = json.loads(get(f"iam/security-credentials/{role}"))
    check(get(f"network/interfaces/macs/{mac}/interface-id").decode().startswith("eni-")
          and role == "mainbus-aws-sample-node" and creds["AccessKeyId"].startswith("ASIA"),
          "IMDS: mac, interface, role and its temporary credentials")
    import botocore.session

    def node_call(with_token):
        session = botocore.session.get_session()
        session.set_credentials(creds["AccessKeyId"], creds["SecretAccessKey"],
                                creds["Token"] if with_token else None)
        client = session.create_client("ec2", region_name="eu-central-1", endpoint_url=h.url)
        try:
            client.describe_addresses()
            return "ok"
        except client.exceptions.ClientError as e:
            return e.response["Error"]["Code"]

    check(node_call(True) == "ok" and h.log[-1]["kind"] == "node", "the node role's key with its token is kind node")
    check(node_call(False) == "InvalidToken", "the node role's key without its token is refused")
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url),
                environ={"MAINBUS_AWS_CLUSTER_READ_ACCESS_KEY_ID": creds["AccessKeyId"],
                         "MAINBUS_AWS_CLUSTER_READ_SECRET_ACCESS_KEY": creds["SecretAccessKey"]})
    check(r.get("failed") and "temporary keys (ASIA)" in r["msg"] and creds["SecretAccessKey"] not in r["msg"],
          "the module refuses a temporary key")


def decoys(h):
    decoy = {"AWS_ACCESS_KEY_ID": keys.KEYS["cluster_write"][0], "AWS_SECRET_ACCESS_KEY": keys.KEYS["cluster_write"][1],
             "AWS_SESSION_TOKEN": "decoy", "AWS_PROFILE": "decoy", "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
             "AWS_ENDPOINT_URL_EC2": "http://127.0.0.1:9", "AWS_CONFIG_FILE": "/nonexistent",
             "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent", "AWS_REGION": "us-east-1",
             "http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url),
                environ={**decoy, **keys.env("cluster_read")})
    check(not r.get("failed") and h.log[-1]["kind"] == "cluster_read",
          "AWS_* and proxy variables are ignored, the kind's key used")
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url), environ=decoy)
    check(r.get("failed") and "No AWS key of kind cluster_read" in r["msg"]
          and "mainbus aws-key-set -e <env> --kind cluster_read" in r["msg"], "AWS_ACCESS_KEY_ID is never a fallback")
    bad = {"MAINBUS_AWS_CLUSTER_READ_ACCESS_KEY_ID": "AKIA123", "MAINBUS_AWS_CLUSTER_READ_SECRET_ACCESS_KEY": "s" * 40}
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url), environ=bad)
    check(r.get("failed") and "AKIA123" not in r["msg"] and "s" * 40 not in r["msg"], "a malformed key, never echoed")
    for override in ("http://10.0.0.1:8080", "https://127.0.0.1:443", "http://localhost:80", "http://127.0.0.1.nip.io:1",
                     "http://127.0.0.1:1/path"):
        r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=override),
                    environ=keys.every_env())
        check(r.get("failed") and "endpoint_override" in r["msg"], f"endpoint_override {override} refused")
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", region="eu-central-1.evil.com"),
                environ=keys.every_env())
    check(r.get("failed") and "no AWS region name" in r["msg"], "a region that would change the host is refused")
    client = aws.Client(aws.Credentials("cluster_read", keys.every_env()), "eu-central-1")
    check(client.endpoint("ec2")[0] == "https://ec2.eu-central-1.amazonaws.com"
          and aws.Client(client.creds, "eu-west-1").endpoint("s3", BUCKET)[0]
          == f"https://{BUCKET}.s3.eu-west-1.amazonaws.com"
          and client.endpoint("sts")[0] == "https://sts.eu-central-1.amazonaws.com", "the regional endpoints")


def pages_retries_modes(h):
    env = keys.every_env()
    run = lambda **p: aws.run(params(endpoint_override=h.url, **p), environ=env)  # noqa: E731

    page1 = ("<DescribeVpcsResponse xmlns=\"http://ec2.amazonaws.com/doc/2016-11-15/\"><requestId>r1</requestId>"
             "<vpcSet><item><vpcId>vpc-00000000000page1</vpcId></item></vpcSet><nextToken>t1</nextToken>"
             "</DescribeVpcsResponse>")
    h.override("ec2", "DescribeVpcs", 200, page1, times=1)
    r = run(kind="cluster_read", action="DescribeVpcs", paginate=True)
    ids = [v["vpcId"] for v in r["result"]["vpcSet"]]
    check(r.get("pages") == 2 and ids[0] == "vpc-00000000000page1" and len(ids) >= 2 and "nextToken" not in r["result"],
          f"ec2 pages joined {ids}")
    page1 = ("<DescribeTargetGroupsResponse><DescribeTargetGroupsResult><TargetGroups><member><TargetGroupName>page1"
             "</TargetGroupName></member></TargetGroups><NextMarker>m1</NextMarker></DescribeTargetGroupsResult>"
             "<ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></DescribeTargetGroupsResponse>")
    h.override("elasticloadbalancing", "DescribeTargetGroups", 200, page1, times=1)
    r = run(kind="cluster_read", service="elasticloadbalancing", action="DescribeTargetGroups", paginate=True)
    names = [g["TargetGroupName"] for g in r["result"]["TargetGroups"]]
    check(r.get("pages") == 2 and names == ["page1", "mainbus-aws-sample-https"], f"elbv2 NextMarker pages {names}")
    h.override("cloudtrail", "LookupEvents", 200, json.dumps({"Events": [{"EventName": "RunInstances"}],
                                                               "NextToken": "n1"}), times=1)
    r = run(kind="cluster_read", service="cloudtrail", action="LookupEvents", paginate=True)
    check(r.get("pages") == 2 and r["result"] == {"Events": [{"EventName": "RunInstances"}]}, "json NextToken pages")

    h.fail("ec2", "DescribeVpcs", 503, "ServiceUnavailable", 2)
    r = run(kind="cluster_read", action="DescribeVpcs")
    check(not r.get("failed") and r["attempts"] == 3, "a read retried on 503")
    h.fail("ec2", "CreateVpc", 400, "RequestLimitExceeded", 2)
    r = run(action="CreateVpc", params={"CidrBlock": "10.1.0.0/16"})
    check(not r.get("failed") and r["attempts"] == 3, "a write retried on throttling")
    h.fail("ec2", "CreateVpc", 503, "ServiceUnavailable", 1)
    r = run(action="CreateVpc", params={"CidrBlock": "10.2.0.0/16"})
    check(r.get("failed") and r["attempts"] == 1 and r["error"]["code"] == "ServiceUnavailable",
          "a write without an idempotency token is not retried on 503")
    h.fail("cloudformation", "CreateStack", 500, "InternalFailure", 1)
    r = run(service="cloudformation", action="CreateStack",
            params={"StackName": "mainbus-retried", "TemplateBody": json.dumps(
                {"Resources": {"Vpc": {"Type": "AWS::EC2::VPC", "Properties": {"CidrBlock": "10.8.0.0/16"}}}}),
                "ClientRequestToken": "retried-1"})
    check(not r.get("failed") and r["attempts"] == 2, "a write with its token retried on 500")
    h.fail("ec2", "DescribeVpcs", 503, "ServiceUnavailable", 10)
    r = run(kind="cluster_read", action="DescribeVpcs", retries=2)
    check(r.get("failed") and r["attempts"] == 3, "retries end")
    h.fail("ec2", "DescribeVpcs", 503, "ServiceUnavailable", 0)

    redirect = (f"<Error><Code>PermanentRedirect</Code><Message>Elsewhere</Message><Endpoint>{BUCKET}.s3.amazonaws.com"
                "</Endpoint></Error>")
    h.override("s3", "GetBucketVersioning", 301, redirect, times=1, headers={"Location": h.url + "/elsewhere"})
    count = len(h.log)
    r = run(kind="backup_write", service="s3", action="GetBucketVersioning", bucket=BUCKET, region="eu-west-1",
            expected_bucket_owner=OWNER)
    check(r.get("failed") and r["error"]["code"] == "PermanentRedirect" and len(h.log) == count + 1,
          "a redirect is an error, never followed")

    count = len(h.log)
    r = aws.run(params(action="CreateVpc", params={"CidrBlock": "10.3.0.0/16"}, endpoint_override=h.url),
                check_mode=True, environ=env)
    check(r["changed"] and not r.get("failed") and len(h.log) == count, "check mode sends no write")
    r = aws.run(params(kind="cluster_read", action="DescribeVpcs", endpoint_override=h.url), check_mode=True,
                environ=env)
    check(not r["changed"] and len(h.log) == count + 1, "check mode still reads")
    r = run(kind="cluster_read", service="cloudformation", action="CreateChangeSet", mutates=False,
            params={"StackName": "mainbus-aws-sample", "ChangeSetName": "plan-1", "UsePreviousTemplate": True})
    check(not r.get("failed") and not r["changed"], f"mutates false: a plan's change set is no change {r.get('msg')}")

    r = run(action="RunInstances", params={"DryRun": True, "ImageId": "ami-12345678", "MinCount": 1, "MaxCount": 1},
            allow_errors=["DryRunOperation"])
    check(r["error"]["code"] == "DryRunOperation" and not r.get("failed") and not r["changed"],
          "DryRun allowed answers DryRunOperation")
    r = run(kind="cluster_read", action="RunInstances",
            params={"DryRun": True, "ImageId": "ami-12345678", "MinCount": 1, "MaxCount": 1},
            allow_errors=["UnauthorizedOperation"])
    check(r["error"]["code"] == "UnauthorizedOperation" and not r.get("failed"),
          "DryRun of what the policy refuses answers UnauthorizedOperation")
    r = run(kind="cluster_read", action="RunInstances",
            params={"DryRun": True, "ImageId": "ami-12345678", "MinCount": 1, "MaxCount": 1})
    check(r.get("failed") and "UnauthorizedOperation" in r["msg"], "an error not allowed fails the task")

    h.enforce = True
    r = run(kind="cluster_read", action="CreateVpc", params={"CidrBlock": "10.4.0.0/16"})
    check(r.get("failed") and r["error"]["code"] == "AccessDenied", "enforce refuses what the policy does not allow")
    r = run(kind="backup_write", service="s3", action="CreateBucket", bucket=BUCKET + "logs", region="eu-west-1")
    check(r.get("failed") and r["error"]["code"] == "AccessDenied", "backup_write may not make the logs bucket")
    h.enforce = False


class Files(BaseHTTPRequestHandler):
    """The image mirror: /image.raw.xz, and /redirect to it over http."""
    files = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/image.raw.xz")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = self.files.get(self.path)
        if data is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def snapshot_blocks(h, snapshot):
    import boto3

    ebs = boto3.client("ebs", region_name="eu-central-1", endpoint_url=h.url,
                       aws_access_key_id=keys.KEYS["cluster_write"][0],
                       aws_secret_access_key=keys.KEYS["cluster_write"][1])
    listed = ebs.list_snapshot_blocks(SnapshotId=snapshot)
    out = {}
    for b in listed["Blocks"]:
        got = ebs.get_snapshot_block(SnapshotId=snapshot, BlockIndex=b["BlockIndex"], BlockToken=b["BlockToken"])
        out[b["BlockIndex"]] = got["BlockData"].read()
    return out


def uploads(h):
    env = keys.every_env()
    run = lambda **p: aws.run(params(endpoint_override=h.url, service="ebs", **p), environ=env)  # noqa: E731
    size = aws.EBS_BLOCK
    raw = bytearray(6 * size + 1000)
    raw[0:4] = b"MBR!"
    raw[3 * size + 7] = 1
    raw[6 * size + 999] = 2
    with tempfile.TemporaryDirectory(prefix="mainbus-aws-stub-test-") as tmp:
        seed = Path(tmp) / "seed.img"
        seed.write_bytes(bytes(raw))
        h.reset_log()
        r = run(action="UploadFile", path=str(seed), volume_size_gib=1, client_token="seed-1",
                tags={"mainbus/env": "aws-sample", "mainbus/role": "seed"}, description="seed")
        check(not r.get("failed") and r["blocks_written"] == 3 and r["volume_size_gib"] == 1
              and r["snapshot_id"].startswith("snap-") and r["sha256"] == hashlib.sha256(raw).hexdigest(),
              f"UploadFile writes the 3 non-zero blocks of 7 {r.get('msg', '')}")
        actions = [e["action"] for e in h.log]
        check(actions.count("PutSnapshotBlock") == 3 and actions[0] == "StartSnapshot"
              and actions[-1] == "CompleteSnapshot", f"StartSnapshot, the blocks, CompleteSnapshot {actions}")
        blocks = snapshot_blocks(h, r["snapshot_id"])
        padded = bytes(raw) + bytes(7 * size - len(raw))
        check(sorted(blocks) == [0, 3, 6] and all(blocks[i] == padded[i * size:(i + 1) * size] for i in blocks),
              "the blocks read back, the last padded")
        r2 = aws.Call(aws.Client(aws.Credentials("cluster_write", env), "eu-central-1", h.url), "ebs",
                      "StartSnapshot", {"VolumeSize": 1, "ClientToken": "seed-1"}, mutating=True).run()
        check(r2["result"].get("SnapshotId") == r["snapshot_id"], "StartSnapshot's ClientToken is idempotent")
        r3 = aws.run(params(endpoint_override=h.url, kind="cluster_read", action="DescribeSnapshots",
                            params={"SnapshotId": [r["snapshot_id"]]}), environ=env)
        tags = {t["key"]: t["value"] for t in r3["result"]["snapshotSet"][0]["tagSet"]}
        check(tags.get("mainbus/role") == "seed", "the snapshot carries its tags in EC2")
        big = run(action="UploadFile", path=str(seed), volume_size_gib=0)
        check(big.get("failed") and "volume_size_gib" in big["msg"], "UploadFile needs a size")

        image = Path(tmp) / "image.raw"
        image.write_bytes(bytes(raw))
        xz = lzma.compress(bytes(raw), preset=1)
        sha = hashlib.sha256(xz).hexdigest()
        Files.files = {"/image.raw.xz": xz}
        server = ThreadingHTTPServer(("127.0.0.1", 0), Files)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            h.reset_log()
            r = run(action="UploadImage", url=base + "/redirect", sha256=sha, client_token="image-1",
                    tags={"mainbus/env": "aws-sample", "mainbus/sha256": sha})
            check(not r.get("failed") and r["blocks_written"] == 3 and r["volume_size_gib"] == 1
                  and r["uncompressed_bytes"] == len(raw), f"UploadImage through an http mirror {r.get('msg', '')}")
            check(snapshot_blocks(h, r["snapshot_id"]) == blocks, "the image's blocks are the file's")
            h.reset_log()
            r = run(action="UploadImage", url=base + "/image.raw.xz", sha256="0" * 64)
            check(r.get("failed") and "not the release's pinned" in r["msg"] and h.log == [],
                  "a wrong sha256 starts no snapshot")
            r = run(action="UploadImage", url=base + "/missing", sha256=sha)
            check(r.get("failed") and "could not be downloaded" in r["msg"] and h.log == [], "a missing image fails")
            r = run(action="UploadImage", url="file:///etc/passwd", sha256=sha)
            check(r.get("failed") and "http or https only" in r["msg"], "a file URL is refused")
            h.fail("ebs", "PutSnapshotBlock", 503, "InternalServerException", 2)
            r = run(action="UploadImage", url=base + "/image.raw.xz", sha256=sha)
            check(not r.get("failed") and r["blocks_written"] == 3, "a block retried on 503")
            h.fail("ebs", "PutSnapshotBlock", 503, "InternalServerException", 99)
            r = run(action="UploadImage", url=base + "/image.raw.xz", sha256=sha)
            check(r.get("failed") and "PutSnapshotBlock snap-" in r["msg"], "a block failing 4 times fails the upload")
            h.fail("ebs", "PutSnapshotBlock", 503, "InternalServerException", 0)
            r = aws.run(params(endpoint_override=h.url, service="ebs", action="UploadImage", url=base + "/image.raw.xz",
                               sha256=sha), check_mode=True, environ=env)
            check(r["changed"] and not r.get("snapshot_id"), "check mode uploads nothing")
        finally:
            server.shutdown()
        # The checksum the proxy checks: a block whose data does not match it.
        client = aws.Client(aws.Credentials("cluster_write", env), "eu-central-1", h.url, retries=0)
        started = aws.Call(client, "ebs", "StartSnapshot", {"VolumeSize": 1}, mutating=True).run()
        block = bytes(range(256)) * 2048
        wrong = base64.b64encode(hashlib.sha256(block + b"x").digest()).decode()
        status, _, body = client.request("ebs", "PUT", f"/snapshots/{started['result']['SnapshotId']}/blocks/0", (),
                                         {"content-type": "application/octet-stream",
                                          "x-amz-data-length": str(len(block)), "x-amz-checksum": wrong,
                                          "x-amz-checksum-algorithm": "SHA256"}, block)
        check(status == 400 and b"ValidationException" in body, "the harness checks each block's checksum")


def playbook(h):
    """The module as Ansible runs it, -vvv, with every key in the
    environment: no key in any output."""
    tasks = [
        {"name": "identity", "mainbus_aws": {"kind": "cluster_read", "service": "sts", "region": "eu-central-1",
                                             "action": "GetCallerIdentity", "endpoint_override": h.url}},
        {"name": "write in check mode", "mainbus_aws": {"kind": "cluster_write", "service": "ec2",
                                                        "region": "eu-central-1", "action": "CreateVpc",
                                                        "params": {"CidrBlock": "10.5.0.0/16"},
                                                        "endpoint_override": h.url}, "check_mode": True},
        {"name": "refused", "mainbus_aws": {"kind": "cluster_failover", "service": "ec2", "region": "eu-central-1",
                                            "action": "RunInstances", "endpoint_override": h.url,
                                            "params": {"DryRun": True, "ImageId": "ami-12345678", "MinCount": 1,
                                                       "MaxCount": 1}},
         "ignore_errors": True},
        {"name": "dry run", "mainbus_aws": {"kind": "cluster_write", "service": "ec2", "region": "eu-central-1",
                                            "action": "RunInstances", "endpoint_override": h.url,
                                            "allow_errors": ["DryRunOperation"],
                                            "params": {"DryRun": True, "ImageId": "ami-12345678", "MinCount": 1,
                                                       "MaxCount": 1}}, "register": "dry"},
        {"name": "dry run result", "ansible.builtin.assert": {"that": ["dry.error.code == 'DryRunOperation'"]}},
        {"name": "s3", "mainbus_aws": {"kind": "backup_write", "service": "s3", "region": "eu-west-1",
                                       "action": "GetBucketVersioning", "bucket": BUCKET,
                                       "expected_bucket_owner": OWNER, "endpoint_override": h.url}},
    ]
    play = [{"name": "mainbus_aws -vvv", "hosts": "localhost", "connection": "local", "gather_facts": False,
             "vars": {"ansible_python_interpreter": "{{ ansible_playbook_python }}", "ansible_pipelining": True},
             "tasks": tasks}]
    with tempfile.TemporaryDirectory(prefix="mainbus-aws-stub-play-") as tmp:
        path = Path(tmp) / "play.yml"
        path.write_text(yaml.safe_dump(play, sort_keys=False))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANSIBLE_", "AWS_", "MAINBUS_AWS_"))}
        env.update(keys.every_env())
        env.update(ANSIBLE_LIBRARY=str(ROOT / "ansible/library"), ANSIBLE_NO_TARGET_SYSLOG="True",
                   ANSIBLE_LOCALHOST_WARNING="False", ANSIBLE_INVENTORY_UNPARSED_WARNING="False")
        p = subprocess.run([str(Path(sys.executable).parent / "ansible-playbook"), "-vvv", "-i", "localhost,", str(path)],
                           cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=300)
    out = p.stdout + p.stderr
    check(p.returncode == 0 and "ok=6" in out and "ignored=1" in out, "the module through ansible-playbook -vvv")
    if p.returncode != 0:
        print(out[-4000:])
    leaked = [k for kind in keys.KEYS.values() for k in kind if k in out]
    check(leaked == [], "no key id or secret in any -vvv output")
    log = json.dumps(h.log)
    check(not any(k in log for kind in keys.KEYS.values() for k in kind), "no key in the harness log")


def serve():
    """serve.py as the playbook suites start it."""
    with tempfile.TemporaryDirectory(prefix="mainbus-aws-serve-") as tmp:
        state = Path(tmp) / "state.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "MAINBUS_AWS_"))}
        env.update(STUB_ACCOUNT=OWNER, STUB_ENV="asample", STUB_LIFETIME="60")
        proc = subprocess.Popen([sys.executable, str(HERE / "serve.py"), str(state)], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(300):
            if state.exists():
                break
            time.sleep(0.05)
        doc = json.loads(state.read_text())
        check(sorted(doc) == ["control", "imds", "pid", "url"] and doc["pid"] == proc.pid, f"state.json {doc}")
        r = aws.run(params(kind="cluster_read", service="sts", action="GetCallerIdentity",
                           endpoint_override=doc["url"]), environ=keys.every_env())
        check(r["result"].get("Arn", "").endswith("user/mainbus-asample-cluster-read"), "STUB_ENV names the users")

        def post(path, body):
            req = urllib.request.Request(doc["control"] + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req, timeout=5).read())

        post("/fail", {"service": "sts", "action": "GetCallerIdentity", "status": 503, "code": "Boom", "times": 1})
        r = aws.run(params(kind="cluster_read", service="sts", action="GetCallerIdentity", retries=0,
                           endpoint_override=doc["url"]), environ=keys.every_env())
        check(r.get("failed") and r["error"]["code"] == "Boom", "control: /fail")
        log = json.loads(urllib.request.urlopen(doc["control"] + "/log", timeout=5).read())
        check([e["status"] for e in log] == [200, 503] and log[0]["kind"] == "cluster_read", "control: /log")
        check(json.loads(urllib.request.urlopen(doc["control"] + "/refused", timeout=5).read()) == [],
              "control: /refused")
        post("/reset-log", {})
        check(json.loads(urllib.request.urlopen(doc["control"] + "/log", timeout=5).read()) == [], "control: /reset-log")
        post("/quit", {})
        proc.wait(timeout=30)
        check(proc.returncode == 0, "control: /quit ends the process")


def main():
    signer()
    t = time.time()
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    h = Harness().start()
    started = time.time() - t
    try:
        roundtrips(h)
        failures_and_identities(h)
        decoys(h)
        pages_retries_modes(h)
        uploads(h)
        playbook(h)
    finally:
        h.stop()
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(f"info harness started in {started:.1f} s; peak RSS of this process {rss // 1024} MiB"
          f" ({rss0 // 1024} MiB before moto)")
    serve()
    if failures:
        print(f"\n{len(failures)} failed")
        sys.exit(1)
    print("\nall passed")


if __name__ == "__main__":
    main()
