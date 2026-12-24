# The tests' local AWS

What every aws suite runs against instead of AWS (ADR-0046, "Tests"):
[moto](https://github.com/getmoto/moto) in server mode behind a front proxy
of our own, an IMDSv2 stub and a control API, all on 127.0.0.1 on ports the
kernel picks. Nothing here ever reaches AWS, and nothing here is used by
an operator's run: moto, boto3, botocore, flask and cfn-lint live only in
the uv dependency group `aws-test`, which only the tests install
(`uv run --group aws-test ...`). The runtime code, the module
`ansible/library/mainbus_aws.py`, is Python's standard library.

| File | What |
|---|---|
| `harness.py` | moto, the proxy, the IMDS stub (class `Harness`) |
| `serve.py` | the same as a process, for the playbook suites: writes `state.json` |
| `keys.py` | the fixed fake keys, one per kind, and the node role's temporary key |
| `policy.py` | `allowed(kind, service, action, bucket=None)` from `ansible/roles/aws_bootstrap/vars/policies.yml` |
| `test_stub.py` | the module against the harness, and the harness itself (suite `aws_stub`) |

## Starting it from a playbook suite

```yaml
- name: Start the local AWS
  ansible.builtin.command:
    argv: ["{{ ansible_playbook_python }}", "{{ repo }}/tests/aws_stub/serve.py", "{{ tmp }}/aws.json"]
  environment:
    STUB_ACCOUNT: "123456789012"
    STUB_ENV: asample
  async: 600
  poll: 0
  changed_when: false

- name: Wait for it
  ansible.builtin.wait_for:
    path: "{{ tmp }}/aws.json"
    timeout: 30
```

`state.json` is `{"url", "control", "imds", "pid"}`. Pass `url` as
`mainbus_aws_endpoint_override` (every service then goes there, S3 path
style; the module refuses any other http URL) and `imds` as
`mainbus_aws_imds_endpoint`. The keys go into the playbook's environment
as bin/mainbus would put them: `keys.env(kind)` gives the two
`MAINBUS_AWS_<KIND>_ACCESS_KEY_ID` and `..._SECRET_ACCESS_KEY` variables.
`POST /quit` ends it; so does `STUB_LIFETIME` (600 s by default).

## The proxy

For every request it:

- verifies the SigV4 signature with botocore's own signer and the key's
  known secret (403 `SignatureDoesNotMatch`), `x-amz-content-sha256`
  against the body, and the date (15 minutes), so the module's signer is
  proven on every protocol and every call of every suite;
- maps the access key to its kind (`node` for the IMDS role's temporary
  key, refused without its session token);
- answers `sts:GetCallerIdentity` per kind (`arn:aws:iam::<account>:user/
  mainbus-<env>-<kind>`, or the node role's assumed role), an EC2 call with
  `DryRun` from the kind's policy (412 `DryRunOperation` or 403
  `UnauthorizedOperation`, what AWS answers), `cloudtrail:LookupEvents`
  (no events) and `servicequotas:GetServiceQuota` (EC2's vCPUs
  `L-1216C47A` 32, Elastic IPs `L-0263D0A3` 5), which moto lacks;
- checks each EBS direct block's length and base64 SHA256 checksum (400
  `ValidationException`), keeps `StartSnapshot`'s `ClientToken`
  idempotent and answers `BlockSize` 524288;
- logs `{kind, service, action, status, method, path, bucket, dry_run,
  allowed}`, `allowed` being `policy.py`'s judgement;
- with `STUB_ENFORCE=1` (or `POST /enforce {"on": true}`) refuses with 403
  `AccessDenied` what the kind's policy does not allow; by default it only
  logs it, and each suite asserts `GET /refused` is empty;
- forwards the rest to moto.

## The control API

| Call | What |
|---|---|
| `GET /log` | every request seen |
| `GET /refused` | the logged calls their kind's policy does not allow (DryRun probes aside) |
| `POST /reset-log` | empties the log |
| `POST /fail {service, action, status, code, times}` | the next `times` calls answer that error |
| `POST /override {service, action, status, body, times, headers}` | a canned answer (`body: null` removes it) |
| `POST /enforce {on}` | refuse what the policy does not allow |
| `POST /imds {mac, interface_id, instance_id, region, role, zone_id}` | who the IMDS stub says it is |
| `POST /quit` | ends the process |

Seeding from a test (an AMI, a foreign instance) uses boto3 against `url`
with a kind's keys from `keys.py`; only tests may import boto3.

## The IMDS stub

IMDSv2 only: `PUT /latest/api/token` with
`X-aws-ec2-metadata-token-ttl-seconds` gives a token, and every `GET`
without it is 401. It answers `meta-data/mac`, `instance-id`,
`placement/region`, `placement/availability-zone-id`,
`network/interfaces/macs/<mac>/interface-id`,
`iam/security-credentials/` (the role) and
`iam/security-credentials/<role>` (`keys.NODE_ROLE_KEY` and its token).

## What moto does not do

Check these on an AWS account
([the new account checklist](https://docs.hardstaq.com/mainbus/aws.html#new-account-checklist)):

- IAM is not enforced: `policy.py` stands in, without conditions (region,
  tags), which the IAM Policy Simulator and `mainbus aws-smoke` check.
- EBS direct: no `ClientToken`, no checksum check, `BlockSize` 512 (the
  proxy adds the first two and answers 524288); `CompleteSnapshot` needs a
  `Content-Type` (the module sends `application/json`, which AWS accepts).
- No CloudTrail `LookupEvents`, no Service Quotas in the EU (the proxy
  answers both).
- S3 `HEAD` errors and `x-amz-expected-bucket-owner` are not checked by
  moto against another account (tests/aws_nodes/runner.py's recorder
  checks that the header is sent).
- CloudFormation (moto 5.2.7) lacks or misbuilds several resource types
  the stack uses (EIP associations, placement groups, security group
  egress, the NLB's subnet mappings and security groups, target group
  targets and attributes, tags), and has no termination protection or
  drift detection: `tests/aws_reserve/moto_cfn.py` patches moto in its
  own process, and the suites built on it start that instead of
  `serve.py`.
- EC2: no placement groups outside the stack (a canned answer); an AMI's
  root device comes back as `/dev/sda1`, not `/dev/xvda`;
  `AssociateAddress` ignores `PrivateIpAddress` and `DescribeAddresses`
  names the interface's primary address
  (`tests/node_base/test_vpn_address_aws.py` amends the answer on the test
  side).

## Footprint

The `aws-test` group adds 148 MB to the virtual environment (56 MB
without it, 204 MB with it: botocore 27 MB, moto 26 MB, cfn-lint 33 MB,
sympy 29 MB, networkx 8 MB, the rest small). The harness process starts
in 0.2 s at 55 MiB and grows to about 225 MiB once EC2, CloudFormation,
ELBv2 and S3 have answered (moto loads each backend on first use).
`test_stub.py` runs in about 7 s.
