#!/usr/bin/python
# -*- coding: utf-8 -*-
"""One call to an AWS API, signed with Signature Version 4, with the key of
one credential kind (ADR-0046; https://docs.hardstaq.com/mainbus/aws.html#how-a-run-gets-the-keys).

Python's standard library only: no boto3, no botocore, no aws CLI on the
workstation (ADR-0046, "Light components"); the tests check the signer
against botocore's in the aws-test dependency group (tests/aws_stub).

The key is never a module argument. bin/mainbus decrypts
environments/<env>/secrets/aws.sops.yaml once per run and hands the kinds
the verb needs to the ansible-playbook process as
MAINBUS_AWS_<KIND>_ACCESS_KEY_ID and MAINBUS_AWS_<KIND>_SECRET_ACCESS_KEY;
modules run on the controller (connection local) and inherit them. Nothing
else is read: no AWS_* variable, no ~/.aws file, no instance metadata, so
an operator's own aws CLI profile or AWS_ENDPOINT_URL never reaches a
MainBus call. Only a long-term IAM user key (AKIA...) is accepted; a
temporary one (ASIA...) is refused, the nodes' instance profile is not for
the workstation. Both values are registered as secrets
(ansible.module_utils.secrets), and no message carries either.

Protocols, by service:
  ec2                    EC2 query (Action, Version 2016-11-15; lists Name.1, structures Name.Key)
  elasticloadbalancing   query (2015-12-01; lists Name.member.1)
  cloudformation         query (2010-05-15)
  sts                    query (2011-06-15), the regional endpoint
  cloudtrail             JSON 1.1 (LookupEvents)
  servicequotas          JSON 1.1 (GetServiceQuota)
  s3                     REST XML, virtual-hosted (<bucket>.s3.<region>.amazonaws.com), the bucket
                         operations of S3_OPS only; x-amz-expected-bucket-owner on every one but
                         CreateBucket; Content-MD5 on every PUT with a body
  ebs                    REST JSON and binary (EBS direct APIs): StartSnapshot, CompleteSnapshot,
                         ListSnapshotBlocks, and the composite actions UploadImage and UploadFile

params are given in the protocol's own names (EC2: Filter, InstanceId,
TagSpecification; query: Tags, Parameters), nested as dicts and lists; the
module flattens them (EC2 Filter.1.Name, Filter.1.Value.1; query
Tags.member.1.Key). For S3, body is the content of the operation's root
element as a dict (PutBucketVersioning: {Status: Enabled}) or the raw
document as a string; PutBucketPolicy takes the policy as a dict. A
CreateBucket without body gets the region's LocationConstraint; its params
ObjectLockEnabledForBucket and ObjectOwnership become its headers.

Results: XML becomes a dict (namespaces stripped; the children of item and
member, and an element repeated, become lists; an empty EC2 ...Set and an
empty plural of the query protocol (Stacks, Outputs) an empty list; another
empty element ''), the operation's Result element for the
query protocol; JSON as parsed. An error is {code, message}; it fails the
task unless its code is in allow_errors.

Retries: a throttling code or 429 always; a 5xx or a lost connection only
for a call that may run twice (a read, an S3 bucket configuration PUT, an
EBS block, or a write with its idempotency token ClientToken or
ClientRequestToken in params). Redirects are never followed for an API
call (a 3xx is an error, S3's PermanentRedirect named), nor are proxies of
the environment used. paginate joins the pages (nextToken, NextToken,
NextMarker).

endpoint_override, for the tests only: http://127.0.0.1:<port> or
http://[::1]:<port>; every service then goes there, S3 path style.

UploadImage: downloads url (https, its redirects, http mirrors) to a
private temporary directory, verifies its sha256 BEFORE anything is sent to
AWS, measures the xz stream's uncompressed size, StartSnapshot with
VolumeSize its whole GiB rounded up (ClientToken, Timeout), PutSnapshotBlock
for every 512 KiB block that is not all zeros (its base64 SHA256 checksum,
8 threads, 3 retries a block), CompleteSnapshot with ChangedBlocksCount.
UploadFile: the same for a local file, not compressed (the seed volumes),
VolumeSize volume_size_gib.

Check mode: a call that mutates (mutates, else inferred: an action not
named Describe/Get/List/Head/Lookup/Validate/Detect, and no DryRun) is not
sent and reports changed.
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime
import hashlib
import hmac
import json
import lzma
import math
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

try:  # The tests import the signer without Ansible's module runtime.
    from ansible.module_utils.basic import AnsibleModule
    from ansible.module_utils.secrets import register_secret
except ImportError:  # pragma: no cover
    AnsibleModule = None
    register_secret = None

DOCUMENTATION = r"""
module: mainbus_aws
short_description: One call to an AWS API with one MainBus credential kind
description:
  - Signs one request with SigV4 and the key of kind from MAINBUS_AWS_<KIND>_ACCESS_KEY_ID and
    MAINBUS_AWS_<KIND>_SECRET_ACCESS_KEY, sends it to the service's regional endpoint, retries
    throttling (and 5xx where the call may run twice), never follows a redirect, and returns the
    parsed result. UploadImage and UploadFile write an EBS snapshot through the EBS direct APIs.
options:
  kind: {description: The credential kind., type: str, required: true,
         choices: [cluster_read, cluster_write, cluster_failover, backup_write]}
  service: {description: The service., type: str, required: true,
            choices: [ec2, elasticloadbalancing, cloudformation, sts, s3, ebs, cloudtrail, servicequotas]}
  region: {description: The region, like eu-central-1., type: str, required: true}
  action: {description: The API action, like DescribeInstances, or UploadImage and UploadFile., type: str, required: true}
  params: {description: The action's parameters in the protocol's names., type: dict, default: {}}
  bucket: {description: The bucket (s3)., type: str}
  body: {description: The S3 document, a dict under the operation's root element or a string., type: raw}
  expected_bucket_owner: {description: The account that must own the bucket (s3, all but CreateBucket)., type: str}
  paginate: {description: Follow the pages and join their lists., type: bool, default: false}
  mutates: {description: Whether the call writes; inferred from the action when absent., type: bool}
  allow_errors: {description: Error codes returned as error instead of failing., type: list, elements: str, default: []}
  endpoint_override: {description: Tests only, an http loopback URL for every service., type: str, default: ""}
  retries: {description: Attempts after the first., type: int, default: 6}
  retry_delay: {description: Seconds before the first retry, doubled each time up to 20., type: float, default: 1}
  url: {description: UploadImage, the raw.xz image., type: str}
  sha256: {description: UploadImage, the image file's pinned sha256 (hex)., type: str}
  path: {description: UploadFile, the local file., type: path}
  volume_size_gib: {description: UploadFile, the snapshot's volume size., type: int}
  tags: {description: UploadImage and UploadFile, the snapshot's tags., type: dict, default: {}}
  description: {description: UploadImage and UploadFile, the snapshot's description., type: str, default: ""}
  client_token: {description: UploadImage and UploadFile, StartSnapshot's idempotency token., type: str}
  timeout_minutes: {description: UploadImage and UploadFile, StartSnapshot's Timeout., type: int, default: 60}
"""

KINDS = ("cluster_read", "cluster_write", "cluster_failover", "backup_write")
ACCESS_KEY_ID = re.compile(r"AKIA[A-Z0-9]{16}")
SECRET_ACCESS_KEY = re.compile(r"[A-Za-z0-9/+]{40}")
REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]")
BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
ACCOUNT = re.compile(r"[0-9]{12}")
ACTION = re.compile(r"[A-Za-z][A-Za-z0-9]*")
OVERRIDE = re.compile(r"http://(127\.0\.0\.1|\[::1\]):[0-9]{1,5}")
HEX64 = re.compile(r"[0-9a-f]{64}")

SERVICES = {
    "ec2": {"protocol": "ec2", "version": "2016-11-15"},
    "elasticloadbalancing": {"protocol": "query", "version": "2015-12-01"},
    "cloudformation": {"protocol": "query", "version": "2010-05-15"},
    "sts": {"protocol": "query", "version": "2011-06-15"},
    "cloudtrail": {"protocol": "json", "target": "com.amazonaws.cloudtrail.v20131101.CloudTrail_20131101"},
    "servicequotas": {"protocol": "json", "target": "ServiceQuotasV20190624"},
    "s3": {"protocol": "rest-xml"},
    "ebs": {"protocol": "rest-json"},
}

# The S3 operations MainBus uses (buckets only, never an object): method,
# subresource, and the body's root element ("json" for the policy).
S3_OPS = {
    "HeadBucket": ("HEAD", "", None),
    "GetBucketLocation": ("GET", "location", None),
    "CreateBucket": ("PUT", "", "CreateBucketConfiguration"),
    "GetBucketVersioning": ("GET", "versioning", None),
    "PutBucketVersioning": ("PUT", "versioning", "VersioningConfiguration"),
    "GetObjectLockConfiguration": ("GET", "object-lock", None),
    "PutObjectLockConfiguration": ("PUT", "object-lock", "ObjectLockConfiguration"),
    "GetBucketLifecycleConfiguration": ("GET", "lifecycle", None),
    "PutBucketLifecycleConfiguration": ("PUT", "lifecycle", "LifecycleConfiguration"),
    "GetPublicAccessBlock": ("GET", "publicAccessBlock", None),
    "PutPublicAccessBlock": ("PUT", "publicAccessBlock", "PublicAccessBlockConfiguration"),
    "GetBucketEncryption": ("GET", "encryption", None),
    "PutBucketEncryption": ("PUT", "encryption", "ServerSideEncryptionConfiguration"),
    "GetBucketOwnershipControls": ("GET", "ownershipControls", None),
    "PutBucketOwnershipControls": ("PUT", "ownershipControls", "OwnershipControls"),
    "GetBucketPolicy": ("GET", "policy", None),
    "PutBucketPolicy": ("PUT", "policy", "json"),
    "GetBucketTagging": ("GET", "tagging", None),
    "PutBucketTagging": ("PUT", "tagging", "Tagging"),
}
S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"
# S3 elements that are lists even with one entry.
S3_LISTS = {"Rule", "Tag", "Transition", "NoncurrentVersionTransition"}

EBS_ACTIONS = ("StartSnapshot", "CompleteSnapshot", "ListSnapshotBlocks", "UploadImage", "UploadFile")
EBS_BLOCK = 524288
ZERO_BLOCK = bytes(EBS_BLOCK)
EBS_THREADS = 8
EBS_BLOCK_RETRIES = 3

READ_PREFIXES = ("Describe", "Get", "List", "Head", "Lookup", "Validate", "Detect")
THROTTLING = {"Throttling", "ThrottlingException", "ThrottledException", "RequestThrottledException",
              "TooManyRequestsException", "RequestLimitExceeded", "SlowDown", "RequestThrottled",
              "EC2ThrottledException", "PriorRequestNotComplete", "BandwidthLimitExceeded",
              "ProvisionedThroughputExceededException"}
MAX_PAGES = 100
MAX_DELAY = 20.0
TIMEOUT = 60


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """An API call's 3xx comes back as its status: a redirect would carry
    the signed request somewhere else."""

    def redirect_request(self, *args, **kwargs):
        return None


class WebRedirect(urllib.request.HTTPRedirectHandler):
    """The image download follows redirects to http and https only (the
    mirrors of download.opensuse.org); its sha256 is checked anyway."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme not in ("http", "https"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# No proxy of the environment: the request goes to the endpoint named.
API_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
WEB_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), WebRedirect)


class Refused(Exception):
    """A problem with the call itself, before anything is sent."""


# >>> SigV4 >>>
def _uri(value, safe="-_.~"):
    return urllib.parse.quote(str(value), safe=safe)


def canonical_query(pairs):
    """The canonical query string of (name, value) pairs: each encoded per
    RFC 3986, sorted by name then value, a bare name as name=."""
    return "&".join(f"{k}={v}" for k, v in sorted((_uri(k), _uri(v)) for k, v in pairs))


def sign(method, host, path, query, headers, payload_hash, key_id, secret, region, service, amz_date):
    """The Authorization header of a SigV4 request.

    path: as sent on the wire (already percent-encoded once); every service
    but S3 encodes it a second time in the canonical request. query: (name,
    value) pairs, not encoded. headers: every header to sign but host (name:
    value); host is the Host header. amz_date: YYYYmmddTHHMMSSZ, also in
    headers as x-amz-date."""
    signed = {"host": host}
    for k, v in headers.items():
        signed[k.lower()] = " ".join(str(v).split())
    names = sorted(signed)
    canonical_path = path if service == "s3" else _uri(path, safe="/~")
    canonical = "\n".join([
        method.upper(), canonical_path, canonical_query(query),
        "".join(f"{n}:{signed[n]}\n" for n in names), ";".join(names), payload_hash])
    day = amz_date[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = hmac.new(("AWS4" + secret).encode(), day.encode(), hashlib.sha256).digest()
    for part in (region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}"
# <<< SigV4 <<<


# >>> Serialising >>>
def _scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def flatten(params, member):
    """(name, value) pairs of a query or EC2 query request. member: lists
    as Name.member.N (query) or Name.N (EC2)."""
    out = []

    def walk(name, value):
        if value is None:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{name}.{k}", v)
        elif isinstance(value, (list, tuple)):
            if not value and member:
                out.append((name, ""))
            for i, item in enumerate(value, 1):
                walk(f"{name}.member.{i}" if member else f"{name}.{i}", item)
        else:
            out.append((name, _scalar(value)))

    for k, v in (params or {}).items():
        walk(str(k), v)
    return out


def to_xml(root, value, namespace=None):
    """An XML document of value (a dict) under root: a list repeats its
    element, a bool is true or false."""
    el = ET.Element(root, {"xmlns": namespace} if namespace else {})

    def fill(node, v):
        if isinstance(v, dict):
            for k, child in v.items():
                for item in (child if isinstance(child, (list, tuple)) else [child]):
                    fill(ET.SubElement(node, str(k)), item)
        elif v is not None:
            node.text = _scalar(v)

    fill(el, value)
    return b'<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(el, encoding="utf-8")
# <<< Serialising <<<


# >>> Parsing >>>
def _tag(el):
    return el.tag.rsplit("}", 1)[-1]


def _empty_list(tag, protocol):
    """Whether an empty element is an empty list: an EC2 ...Set, or a
    query protocol's plural (Stacks, Outputs, LoadBalancers; never Status
    or Address)."""
    if protocol == "ec2":
        return tag.endswith("Set")
    return protocol == "query" and tag.endswith("s") and not tag.endswith(("ss", "us"))


def from_xml(el, lists=(), protocol=""):
    """The dict (or list, or text) of an element: see the module's docstring."""
    children = list(el)
    if not children:
        text = el.text or ""
        if not text.strip() and _empty_list(_tag(el), protocol):
            return []
        return text
    names = [_tag(c) for c in children]
    if all(n in ("item", "member") for n in names):
        return [from_xml(c, lists, protocol) for c in children]
    out = {}
    for c, n in zip(children, names):
        value = from_xml(c, lists, protocol)
        if names.count(n) > 1 or n in lists:
            out.setdefault(n, []).append(value)
        else:
            out[n] = value
    return out


def parse_xml(raw):
    """The root element of an answer, None when it is no XML."""
    try:
        return ET.fromstring(raw) if raw and raw.strip() else None
    except ET.ParseError:
        return None


def parse_error(status, headers, raw):
    """(code, message, request id) of an error answer, whatever the protocol."""
    code = message = request_id = ""
    text = raw.strip() if raw else b""
    if text.startswith(b"<"):
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            root = None
        if root is not None:
            err = root if _tag(root) == "Error" else next((e for e in root.iter() if _tag(e) == "Error"), None)
            if err is not None:
                for c in err:
                    if _tag(c) == "Code":
                        code = (c.text or "").strip()
                    elif _tag(c) == "Message":
                        message = (c.text or "").strip()
            for e in root.iter():
                if _tag(e) in ("RequestId", "RequestID", "requestId"):
                    request_id = (e.text or "").strip()
    elif text.startswith(b"{"):
        try:
            doc = json.loads(text)
        except ValueError:
            doc = {}
        if isinstance(doc, dict):
            code = str(doc.get("__type") or doc.get("code") or doc.get("Code") or "").rsplit("#", 1)[-1]
            message = str(doc.get("message") or doc.get("Message") or "")
    if not code and headers.get("x-amzn-ErrorType"):
        code = headers.get("x-amzn-ErrorType").split(":", 1)[0]
    if not code:
        code = {301: "PermanentRedirect", 307: "TemporaryRedirect", 400: "BadRequest", 403: "Forbidden",
                404: "NotFound", 409: "Conflict", 429: "TooManyRequestsException"}.get(status, f"HTTP{status}")
    request_id = request_id or headers.get("x-amzn-RequestId") or headers.get("x-amz-request-id") or ""
    return code, message, request_id
# <<< Parsing <<<


class Credentials:
    """The key of one kind, from the two variables bin/mainbus sets."""

    def __init__(self, kind, environ=None):
        environ = os.environ if environ is None else environ
        prefix = f"MAINBUS_AWS_{kind.upper()}_"
        self.key_id = environ.get(prefix + "ACCESS_KEY_ID", "")
        self.secret = environ.get(prefix + "SECRET_ACCESS_KEY", "")
        hint = (f"mainbus aws-key-set -e <env> --kind {kind} stores it, and the verb that needs it decrypts it"
                " (https://docs.hardstaq.com/mainbus/aws.html#the-key-ceremony)")
        if not self.key_id or not self.secret:
            raise Refused(f"No AWS key of kind {kind}: {prefix}ACCESS_KEY_ID and {prefix}SECRET_ACCESS_KEY are"
                          f" not both set. {hint}.")
        if not ACCESS_KEY_ID.fullmatch(self.key_id) or not SECRET_ACCESS_KEY.fullmatch(self.secret):
            raise Refused(f"The AWS key of kind {kind} has not the shape of an IAM user's access key (an id of"
                          " AKIA and 16 capital letters or digits, a secret of 40 letters, digits, / or +):"
                          " temporary keys (ASIA) and anything else are refused. Store it again: " + hint + ".")


class Client:
    """Signs and sends requests of one kind to one region."""

    def __init__(self, creds, region, override="", retries=6, retry_delay=1.0, now=None):
        if not REGION.fullmatch(region or ""):
            raise Refused(f"region {region!r} is no AWS region name, like eu-central-1")
        if override and not OVERRIDE.fullmatch(override):
            raise Refused(f"endpoint_override {override!r} refused: only http://127.0.0.1:<port> or"
                          " http://[::1]:<port>, the tests' local harness")
        self.creds = creds
        self.region = region
        self.override = override
        self.retries = max(0, int(retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self.attempts = 0
        self.lock = threading.Lock()

    def endpoint(self, service, bucket=None):
        """(scheme://host, path prefix) of a service's endpoint."""
        if self.override:
            return self.override, (f"/{bucket}" if bucket else "")
        if service == "s3":
            return f"https://{bucket}.s3.{self.region}.amazonaws.com", ""
        return f"https://{service}.{self.region}.amazonaws.com", ""

    def prepare(self, service, method, path, query=(), headers=None, body=b"", bucket=None, amz_date=None):
        """(url, every header to send, the Authorization one included) of
        one request, signed at amz_date (now when None)."""
        base, prefix = self.endpoint(service, bucket)
        wire_path = _uri(prefix + path, safe="/~") or "/"
        host = urllib.parse.urlsplit(base).netloc
        url = base + wire_path + ("?" + canonical_query(query) if query else "")
        amz_date = amz_date or self.now().strftime("%Y%m%dT%H%M%SZ")
        payload_hash = hashlib.sha256(body or b"").hexdigest()
        send = dict(headers or {})
        send["x-amz-date"] = amz_date
        if service in ("s3", "ebs"):
            send["x-amz-content-sha256"] = payload_hash
        auth = sign(method, host, wire_path, query, send, payload_hash, self.creds.key_id, self.creds.secret,
                    self.region, service, amz_date)
        return url, {"Host": host, **send, "Authorization": auth}

    def request(self, service, method, path, query=(), headers=None, body=b"", idempotent=True, bucket=None):
        """(status, headers, body bytes) of one signed request, retried."""
        base = self.endpoint(service, bucket)[0]
        attempt = 0
        while True:
            attempt += 1
            with self.lock:
                self.attempts += 1
            url, send = self.prepare(service, method, path, query, headers, body, bucket)
            req = urllib.request.Request(url, data=body if method in ("PUT", "POST") else None, method=method)
            for k, v in send.items():
                req.add_unredirected_header(k, v)
            status, rheaders, raw, transport = self._send(req)
            retry = False
            if status == -1:
                retry = idempotent
            elif status == 429:
                retry = True
            elif status >= 400:
                code = parse_error(status, rheaders, raw)[0]
                retry = code in THROTTLING or (status >= 500 and idempotent)
            if not retry or attempt > self.retries:
                if status == -1:
                    raise Refused(f"{service} {method} {path}: no answer from {base} ({transport})")
                return status, rheaders, raw
            time.sleep(min(MAX_DELAY, self.retry_delay * 2 ** (attempt - 1)))

    @staticmethod
    def _send(req):
        try:
            with API_OPENER.open(req, timeout=TIMEOUT) as r:
                return r.status, r.headers, r.read(), ""
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read(), ""
        except (urllib.error.URLError, OSError) as e:
            return -1, {}, b"", str(getattr(e, "reason", e))
        except ValueError:
            # http.client quotes a refused header value in its message: fixed text only.
            return -1, {}, b"", "the request could not be sent (a header value with a control character?)"


def is_mutating(action, params, mutates):
    if mutates is not None:
        return bool(mutates)
    if (params or {}).get("DryRun") in (True, "true"):
        return False
    return not action.startswith(READ_PREFIXES)


def _idempotent(service, action, params, mutating):
    if not mutating:
        return True
    if service == "s3":
        return action != "CreateBucket"
    return any(k in (params or {}) for k in ("ClientToken", "ClientRequestToken"))


class Call:
    """One action: builds the request, sends it, parses the answer."""

    def __init__(self, client, service, action, params=None, bucket=None, body=None, owner=None, mutating=False):
        self.client = client
        self.service = service
        self.action = action
        self.params = dict(params or {})
        self.bucket = bucket
        self.body = body
        self.owner = owner
        self.idempotent = _idempotent(service, action, self.params, mutating)
        self.protocol = SERVICES[service]["protocol"]
        if self.protocol == "rest-xml":
            if action not in S3_OPS:
                raise Refused(f"s3 action {action} is not one MainBus sends: {', '.join(S3_OPS)}")
            if not BUCKET.fullmatch(bucket or ""):
                raise Refused(f"bucket {bucket!r} is no bucket name MainBus uses (lowercase letters, digits and"
                              " hyphens, 3 to 63, no dots)")
            if action != "CreateBucket" and not ACCOUNT.fullmatch(self.owner or ""):
                raise Refused(f"s3 {action} needs expected_bucket_owner, the account id of 12 digits: a bucket of"
                              " the same name in another account is never read or written")
        if self.protocol == "rest-json" and action not in EBS_ACTIONS:
            raise Refused(f"ebs action {action} is not one MainBus sends: {', '.join(EBS_ACTIONS)}")

    def build(self, params):
        """(method, path, query pairs, headers, body bytes)."""
        svc = SERVICES[self.service]
        if self.protocol in ("ec2", "query"):
            pairs = [("Action", self.action), ("Version", svc["version"])]
            pairs += flatten(params, member=self.protocol == "query")
            body = canonical_query(pairs).encode()
            return "POST", "/", (), {"content-type": "application/x-www-form-urlencoded; charset=utf-8"}, body
        if self.protocol == "json":
            return "POST", "/", (), {"content-type": "application/x-amz-json-1.1",
                                     "x-amz-target": f"{svc['target']}.{self.action}"}, json.dumps(params).encode()
        if self.protocol == "rest-xml":
            return self._build_s3(params)
        return self._build_ebs(params)

    def _build_s3(self, params):
        method, sub, root = S3_OPS[self.action]
        headers = {}
        if self.action != "CreateBucket":
            headers["x-amz-expected-bucket-owner"] = self.owner
        body = self.body
        if self.action == "CreateBucket":
            if params.get("ObjectLockEnabledForBucket") in (True, "true"):
                headers["x-amz-bucket-object-lock-enabled"] = "true"
            if params.get("ObjectOwnership"):
                headers["x-amz-object-ownership"] = str(params["ObjectOwnership"])
            if body is None:
                body = {"LocationConstraint": self.client.region}
        if root is None or body is None:
            raw = b""
        elif isinstance(body, (bytes, str)):
            raw = body.encode() if isinstance(body, str) else body
        elif root == "json":
            raw = json.dumps(body, separators=(",", ":")).encode()
        else:
            raw = to_xml(root, body, S3_NS)
        if method == "PUT" and raw:
            headers["content-md5"] = base64.b64encode(hashlib.md5(raw, usedforsecurity=False).digest()).decode()
            headers["content-type"] = "application/json" if root == "json" else "application/xml"
        return method, "/", ([(sub, "")] if sub else []), headers, raw

    def _build_ebs(self, params):
        if self.action == "StartSnapshot":
            return "POST", "/snapshots", (), {"content-type": "application/json"}, json.dumps(params).encode()
        snapshot = str(params.get("SnapshotId", ""))
        if not re.fullmatch(r"snap-[0-9a-f]+", snapshot):
            raise Refused(f"ebs {self.action} needs SnapshotId, like snap-0123456789abcdef0. Found: {snapshot!r}")
        if self.action == "CompleteSnapshot":
            headers = {"content-type": "application/json",
                       "x-amz-changedblockscount": str(int(params.get("ChangedBlocksCount", 0)))}
            return "POST", f"/snapshots/completion/{snapshot}", (), headers, b""
        query = [(k, str(params[k])) for k in ("maxResults", "pageToken", "startingBlockIndex") if k in params]
        return "GET", f"/snapshots/{snapshot}/blocks", query, {}, b""

    def once(self, params):
        """{status, result, request_id, error}."""
        method, path, query, headers, body = self.build(params)
        status, rheaders, raw = self.client.request(self.service, method, path, query, headers, body,
                                                    idempotent=self.idempotent, bucket=self.bucket)
        rheaders = rheaders or {}
        if status >= 300:
            code, message, request_id = parse_error(status, rheaders, raw)
            return {"status": status, "result": {}, "request_id": request_id,
                    "error": {"code": code, "message": message}}
        return {"status": status, "error": None, **self.parse(rheaders, raw)}

    def parse(self, headers, raw):
        """{result, request_id} of a success."""
        request_id = headers.get("x-amzn-RequestId") or headers.get("x-amz-request-id") or ""
        if self.protocol in ("json", "rest-json"):
            try:
                doc = json.loads(raw) if raw and raw.strip() else {}
            except ValueError:
                doc = {}
            return {"result": doc if isinstance(doc, dict) else {"value": doc}, "request_id": request_id}
        if self.protocol == "rest-xml":
            if self.action == "HeadBucket":
                return {"result": {"BucketRegion": headers.get("x-amz-bucket-region", "")}, "request_id": request_id}
            if self.action == "GetBucketPolicy":
                try:
                    return {"result": {"Policy": json.loads(raw)}, "request_id": request_id}
                except ValueError:
                    return {"result": {"Policy": raw.decode(errors="replace")}, "request_id": request_id}
            root = parse_xml(raw)
            if root is None:
                return {"result": {}, "request_id": request_id}
            value = from_xml(root, S3_LISTS)
            return {"result": value if isinstance(value, dict) else {_tag(root): value}, "request_id": request_id}
        root = parse_xml(raw)
        value = from_xml(root, protocol=self.protocol) if root is not None else {}
        value = value if isinstance(value, dict) else {}
        if self.protocol == "ec2":
            request_id = value.pop("requestId", "") or request_id
            return {"result": value, "request_id": request_id}
        meta = value.pop("ResponseMetadata", {}) or {}
        result = value.get(f"{self.action}Result", value)
        return {"result": result if isinstance(result, dict) else {}, "request_id": meta.get("RequestId", request_id)
                if isinstance(meta, dict) else request_id}

    def run(self, paginate=False):
        out = self.once(self.params)
        if not paginate or out["error"]:
            return out
        token_out, token_in = {"ec2": ("nextToken", "NextToken"), "json": ("NextToken", "NextToken")}.get(
            self.protocol, ("NextMarker", "Marker") if self.service == "elasticloadbalancing" else ("NextToken", "NextToken"))
        result = out["result"]
        pages = 1
        while result.get(token_out) and pages < MAX_PAGES:
            page = self.once({**self.params, token_in: result[token_out]})
            pages += 1
            if page["error"]:
                return page
            for k, v in page["result"].items():
                if isinstance(v, list) and isinstance(result.get(k), list):
                    result[k] = result[k] + v
                elif k not in result or k == token_out:
                    result[k] = v
            if not page["result"].get(token_out):
                result.pop(token_out, None)
        result.pop(token_out, None)
        out["pages"] = pages
        return out


# >>> EBS direct: UploadImage and UploadFile >>>
def download(url, sha256, directory):
    """The file at url in directory, its sha256 checked: (path, size). A
    mismatch raises before anything else happens."""
    scheme = urllib.parse.urlsplit(url).scheme
    if scheme not in ("http", "https"):
        raise Refused(f"url {url!r} refused: http or https only (the release's raw image)")
    path = os.path.join(directory, "image.raw.xz")
    last = ""
    for _ in range(3):
        digest = hashlib.sha256()
        size = 0
        try:
            with WEB_OPENER.open(urllib.request.Request(url), timeout=TIMEOUT) as r, open(path, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    f.write(chunk)
        except (urllib.error.URLError, OSError) as e:
            last = str(getattr(e, "reason", e))
            continue
        if digest.hexdigest() != sha256:
            raise Refused(f"The image downloaded from {url} has sha256 {digest.hexdigest()}, not the release's"
                          f" pinned {sha256}: nothing was sent to AWS. Check the release file (nodes.os.raw) and"
                          " the mirror.")
        return path, size
    raise Refused(f"The image could not be downloaded from {url}: {last}")


def xz_size(path):
    """The uncompressed size of an xz file, by decompressing it."""
    size = 0
    with lzma.open(path, "rb") as f:
        while True:
            chunk = f.read(8 << 20)
            if not chunk:
                return size
            size += len(chunk)


def blocks(stream):
    """(index, block) of every 512 KiB block that is not all zeros, the
    last padded with zeros."""
    index = 0
    while True:
        block = bytearray()
        while len(block) < EBS_BLOCK:
            chunk = stream.read(EBS_BLOCK - len(block))
            if not chunk:
                break
            block += chunk
        if not block:
            return
        if len(block) < EBS_BLOCK:
            block += bytes(EBS_BLOCK - len(block))
        if block != ZERO_BLOCK:
            yield index, bytes(block)
        index += 1
        if len(block) < EBS_BLOCK:
            return


def upload(client, open_stream, size, volume_size_gib, tags, description, client_token, timeout_minutes):
    """StartSnapshot, the blocks, CompleteSnapshot: {snapshot_id, blocks_written, volume_size_gib}."""
    if size > volume_size_gib * (1 << 30):
        raise Refused(f"{size} bytes do not fit a volume of {volume_size_gib} GiB")
    params = {"VolumeSize": int(volume_size_gib), "Timeout": int(timeout_minutes),
              "Tags": [{"Key": str(k), "Value": str(v)} for k, v in (tags or {}).items()]}
    if description:
        params["Description"] = description
    if client_token:
        params["ClientToken"] = client_token
    started = Call(client, "ebs", "StartSnapshot", params, mutating=True).run()
    if started["error"]:
        return {"failed_call": "StartSnapshot", **started}
    snapshot = started["result"].get("SnapshotId", "")
    if not re.fullmatch(r"snap-[0-9a-f]+", snapshot):
        raise Refused(f"StartSnapshot answered no snapshot id: {started['result']}")

    # Each block retried EBS_BLOCK_RETRIES times by a client of its own.
    block_client = Client(client.creds, client.region, client.override, EBS_BLOCK_RETRIES, client.retry_delay,
                          client.now)
    written = 0
    with open_stream() as stream, concurrent.futures.ThreadPoolExecutor(EBS_THREADS) as pool:
        pending = set()

        def drain(until):
            nonlocal pending, written
            while len(pending) > until:
                done, pending = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
                for f in done:
                    f.result()
                    written += 1

        try:
            for index, block in blocks(stream):
                pending.add(pool.submit(_put_block, block_client, snapshot, index, block))
                # At most this many blocks (16 MiB) held in memory.
                drain(EBS_THREADS * 4)
            drain(0)
        except Refused:
            for f in pending:
                f.cancel()
            raise
        finally:
            client.attempts += block_client.attempts
    done = Call(client, "ebs", "CompleteSnapshot", {"SnapshotId": snapshot, "ChangedBlocksCount": written},
                mutating=True)
    done.idempotent = True
    completed = done.run()
    if completed["error"]:
        return {"failed_call": "CompleteSnapshot", "snapshot_id": snapshot, "blocks_written": written, **completed}
    return {"status": completed["status"], "error": None, "request_id": completed["request_id"],
            "result": {"StartSnapshot": started["result"], "CompleteSnapshot": completed["result"]},
            "snapshot_id": snapshot, "blocks_written": written, "volume_size_gib": int(volume_size_gib)}


def _put_block(client, snapshot, index, block):
    """PutSnapshotBlock of one block, with its checksum, retried by client."""
    checksum = base64.b64encode(hashlib.sha256(block).digest()).decode()
    headers = {"content-type": "application/octet-stream", "x-amz-data-length": str(len(block)),
               "x-amz-checksum": checksum, "x-amz-checksum-algorithm": "SHA256"}
    status, rheaders, raw = client.request("ebs", "PUT", f"/snapshots/{snapshot}/blocks/{index}", (), headers,
                                           block, idempotent=True)
    if status >= 300:
        code, message, _ = parse_error(status, rheaders or {}, raw)
        raise Refused(f"PutSnapshotBlock {snapshot} block {index}: HTTP {status}, {code}: {message}")
    return index
# <<< EBS direct <<<


def run(p, check_mode=False, environ=None):
    """The module's work on its parameters: the result dict (with failed
    and msg on a failure). Separate from main for the tests."""
    action, service = p["action"], p["service"]
    if not ACTION.fullmatch(action or ""):
        return {"failed": True, "msg": f"action {action!r} is no API action name"}
    params = p.get("params") or {}
    composite = action in ("UploadImage", "UploadFile")
    if composite and service != "ebs":
        return {"failed": True, "msg": f"{action} is an ebs action"}
    mutating = True if composite else is_mutating(action, params, p.get("mutates"))
    try:
        creds = Credentials(p["kind"], environ)
    except Refused as e:
        return {"failed": True, "msg": str(e)}
    if register_secret is not None:
        register_secret(creds.secret)
        register_secret(creds.key_id)
    try:
        client = Client(creds, p["region"], p.get("endpoint_override") or "", p.get("retries", 6),
                        p.get("retry_delay", 1.0))
        if composite:
            return _composite(client, p, check_mode)
        call = Call(client, service, action, params, p.get("bucket"), p.get("body"), p.get("expected_bucket_owner"),
                    mutating)
        if check_mode and mutating:
            return {"changed": True, "status": 0, "result": {}, "request_id": "", "error": None,
                    "msg": f"check mode: {service} {action} not sent"}
        out = call.run(p.get("paginate", False))
    except Refused as e:
        return {"failed": True, "msg": str(e)}
    out["attempts"] = client.attempts
    out["changed"] = mutating and out["error"] is None
    if out["error"] and out["error"]["code"] not in (p.get("allow_errors") or []):
        out["failed"] = True
        out["msg"] = (f"{service} {action}: HTTP {out['status']}, {out['error']['code']}: {out['error']['message']}"
                      + (f" (request {out['request_id']})" if out["request_id"] else ""))
    return out


def _composite(client, p, check_mode):
    action = p["action"]
    if check_mode:
        return {"changed": True, "status": 0, "result": {}, "error": None, "request_id": "",
                "msg": f"check mode: ebs {action} not sent"}
    if action == "UploadImage":
        sha = str(p.get("sha256") or "").lower()
        if not HEX64.fullmatch(sha):
            raise Refused("UploadImage needs sha256, the release's pinned sha256 of the raw.xz file (64 hex digits)")
        if not p.get("url"):
            raise Refused("UploadImage needs url, the release's raw.xz image")
        directory = tempfile.mkdtemp(prefix="mainbus-aws-image-")
        os.chmod(directory, 0o700)
        try:
            path, _ = download(p["url"], sha, directory)
            raw_size = xz_size(path)
            gib = max(1, math.ceil(raw_size / (1 << 30)))
            out = upload(client, lambda: lzma.open(path, "rb"), raw_size, gib, p.get("tags"), p.get("description"),
                         p.get("client_token"), p.get("timeout_minutes") or 60)
        finally:
            shutil.rmtree(directory, ignore_errors=True)
        out.update(sha256=sha, uncompressed_bytes=raw_size)
    else:
        path, gib = p.get("path"), p.get("volume_size_gib")
        if not path or not os.path.isfile(path):
            raise Refused(f"UploadFile needs path, an existing file. Found: {path!r}")
        if not isinstance(gib, int) or gib < 1:
            raise Refused(f"UploadFile needs volume_size_gib, a whole number of GiB of at least 1. Found: {gib!r}")
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        out = upload(client, lambda: open(path, "rb"), os.path.getsize(path), gib, p.get("tags"),
                     p.get("description"), p.get("client_token"), p.get("timeout_minutes") or 60)
        out["sha256"] = digest.hexdigest()
    out["attempts"] = client.attempts
    if out.get("error"):
        out.update(failed=True, changed=True,
                   msg=f"ebs {out.get('failed_call')}: HTTP {out['status']}, {out['error']['code']}:"
                       f" {out['error']['message']}")
    else:
        out["changed"] = True
    return out


ARGUMENT_SPEC = {
    "kind": {"type": "str", "required": True, "choices": list(KINDS)},
    "service": {"type": "str", "required": True, "choices": list(SERVICES)},
    "region": {"type": "str", "required": True},
    "action": {"type": "str", "required": True},
    "params": {"type": "dict", "default": {}},
    "bucket": {"type": "str"},
    "body": {"type": "raw"},
    "expected_bucket_owner": {"type": "str"},
    "paginate": {"type": "bool", "default": False},
    "mutates": {"type": "bool"},
    "allow_errors": {"type": "list", "elements": "str", "default": []},
    "endpoint_override": {"type": "str", "default": ""},
    "retries": {"type": "int", "default": 6},
    "retry_delay": {"type": "float", "default": 1.0},
    "url": {"type": "str"},
    "sha256": {"type": "str"},
    "path": {"type": "path"},
    "volume_size_gib": {"type": "int"},
    "tags": {"type": "dict", "default": {}},
    "description": {"type": "str", "default": ""},
    "client_token": {"type": "str"},
    "timeout_minutes": {"type": "int", "default": 60},
}


def main():
    module = AnsibleModule(argument_spec=ARGUMENT_SPEC, supports_check_mode=True)
    out = run(module.params, module.check_mode)
    if out.pop("failed", False):
        module.fail_json(**out)
    module.exit_json(**out)


if __name__ == "__main__":
    main()
