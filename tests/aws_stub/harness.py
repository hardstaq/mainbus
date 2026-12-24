"""The local AWS of the tests (README.md): moto in server mode behind a
front proxy that checks what moto does not, plus an IMDSv2 stub and a
control API. Everything on 127.0.0.1, ports the kernel picks; nothing ever
reaches AWS.

The proxy, for every request:
  - verifies its SigV4 signature with botocore's own signer and the fixed
    keys of keys.py (403 SignatureDoesNotMatch otherwise), its
    x-amz-content-sha256 against the body, and its date (15 minutes);
  - maps the access key id to its kind ('node' for the IMDS role's
    temporary key, which must carry its session token);
  - logs {kind, service, action, status, method, path, bucket, dry_run,
    allowed} (allowed: policy.py's judgement of the kind's policy);
  - answers itself: sts:GetCallerIdentity per kind (the IAM user of
    ADR-0046's names, or the node role's assumed role), an EC2 DryRun from
    the kind's policy (412 DryRunOperation, 403 UnauthorizedOperation),
    cloudtrail:LookupEvents (moto has none: no events),
    servicequotas:GetServiceQuota (moto has none in the EU: EC2's vCPU
    quota L-1216C47A 32 and Elastic IP quota L-0263D0A3 5), the faults and
    overrides the control API set, and with enforce on a call the policy
    does not allow (403 AccessDenied);
  - checks each EBS direct block (its length and base64 SHA256 checksum,
    400 ValidationException otherwise), keeps StartSnapshot's ClientToken
    idempotent and answers BlockSize 524288 (moto: none and 512);
  - forwards the rest to moto (path-style S3, the service from the
    signature's credential scope, as moto reads it).
"""

import base64
import datetime
import hashlib
import http.client
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import keys  # noqa: E402
import policy  # noqa: E402

AUTH = re.compile(r"AWS4-HMAC-SHA256 Credential=([^/]+)/([0-9]{8})/([^/]+)/([^/]+)/aws4_request,\s*"
                  r"SignedHeaders=([^,]+),\s*Signature=([0-9a-f]{64})")
QUERY_SERVICES = ("ec2", "elasticloadbalancing", "cloudformation", "sts")
EBS_BLOCK = 524288
MAX_SKEW = datetime.timedelta(minutes=15)

S3_SUBRESOURCES = {
    ("GET", "location"): "GetBucketLocation",
    ("GET", "versioning"): "GetBucketVersioning", ("PUT", "versioning"): "PutBucketVersioning",
    ("GET", "object-lock"): "GetObjectLockConfiguration", ("PUT", "object-lock"): "PutObjectLockConfiguration",
    ("GET", "lifecycle"): "GetBucketLifecycleConfiguration", ("PUT", "lifecycle"): "PutBucketLifecycleConfiguration",
    ("GET", "publicAccessBlock"): "GetPublicAccessBlock", ("PUT", "publicAccessBlock"): "PutPublicAccessBlock",
    ("GET", "encryption"): "GetBucketEncryption", ("PUT", "encryption"): "PutBucketEncryption",
    ("GET", "ownershipControls"): "GetBucketOwnershipControls",
    ("PUT", "ownershipControls"): "PutBucketOwnershipControls",
    ("GET", "policy"): "GetBucketPolicy", ("PUT", "policy"): "PutBucketPolicy", ("DELETE", "policy"): "DeleteBucketPolicy",
    ("GET", "tagging"): "GetBucketTagging", ("PUT", "tagging"): "PutBucketTagging",
    ("GET", "versions"): "ListObjectVersions", ("GET", "uploads"): "ListMultipartUploads",
}


def s3_action(method, path, query):
    """(action, bucket, key) of a path-style S3 request."""
    parts = path.lstrip("/").split("/", 1)
    bucket = parts[0] or None
    key = parts[1] if len(parts) > 1 and parts[1] else None
    names = [k for k, _ in query]
    if bucket is None:
        return "ListBuckets", None, None
    if key is None:
        for name in names:
            if (method, name) in S3_SUBRESOURCES:
                return S3_SUBRESOURCES[(method, name)], bucket, None
        return {"HEAD": "HeadBucket", "PUT": "CreateBucket", "DELETE": "DeleteBucket",
                "GET": "ListObjectsV2" if "list-type" in names else "ListObjects"}.get(method, method), bucket, None
    if "retention" in names:
        return ("GetObjectRetention" if method == "GET" else "PutObjectRetention"), bucket, key
    if method == "DELETE":
        return ("DeleteObjectVersion" if "versionId" in names else "DeleteObject"), bucket, key
    return {"HEAD": "HeadObject", "GET": "GetObject", "PUT": "PutObject"}.get(method, method), bucket, key


def ebs_action(method, path):
    if method == "POST" and path == "/snapshots":
        return "StartSnapshot"
    if method == "POST" and path.startswith("/snapshots/completion/"):
        return "CompleteSnapshot"
    if re.fullmatch(r"/snapshots/[^/]+/blocks/[0-9]+", path):
        return "PutSnapshotBlock" if method == "PUT" else "GetSnapshotBlock"
    if re.fullmatch(r"/snapshots/[^/]+/blocks", path):
        return "ListSnapshotBlocks"
    if re.fullmatch(r"/snapshots/[^/]+/changedblocks", path):
        return "ListChangedBlocks"
    return f"{method} {path}"


def error_answer(service, status, code, message):
    """(status, headers, body) of an error in the service's own format."""
    rid = str(uuid.uuid4())
    if service == "ec2":
        body = (f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Errors><Error><Code>{code}</Code>"
                f"<Message>{message}</Message></Error></Errors><RequestID>{rid}</RequestID></Response>")
        return status, {"Content-Type": "text/xml"}, body.encode()
    if service in QUERY_SERVICES:
        body = (f"<ErrorResponse><Error><Type>Sender</Type><Code>{code}</Code><Message>{message}</Message></Error>"
                f"<RequestId>{rid}</RequestId></ErrorResponse>")
        return status, {"Content-Type": "text/xml"}, body.encode()
    if service == "s3":
        body = f"<Error><Code>{code}</Code><Message>{message}</Message><RequestId>{rid}</RequestId></Error>"
        return status, {"Content-Type": "application/xml", "x-amz-request-id": rid}, body.encode()
    return status, {"Content-Type": "application/x-amz-json-1.1", "x-amzn-RequestId": rid,
                    "x-amzn-ErrorType": code}, json.dumps({"__type": code, "message": message}).encode()


class Harness:
    def __init__(self, env="aws-sample", account=keys.ACCOUNT, enforce=False):
        import logging

        from moto.server import ThreadedMotoServer

        # moto's werkzeug logs every request on stderr: only its errors.
        logging.getLogger("werkzeug").setLevel(logging.ERROR)

        self.env = env
        self.account = account
        self.enforce = enforce
        self.policies = policy.Policies(env=env, account=account)
        self.moto = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        self.lock = threading.Lock()
        self.log = []
        self.faults = {}
        self.overrides = {}
        self.tokens = {}
        # Service Quotas (moto answers none in eu-central-1): EC2's On-Demand
        # Standard vCPUs and EC2-VPC Elastic IPs; POST /override answers
        # others, or other values.
        self.quotas = {("ec2", "L-1216C47A"): 32.0, ("ec2", "L-0263D0A3"): 5.0}
        self.imds_tokens = set()
        self.imds_identity = {"mac": "0e:00:00:00:00:11", "interface_id": "eni-0000000000000aa11",
                              "instance_id": "i-0000000000000aa11", "region": "eu-central-1",
                              "role": keys.user_name(env, "node"), "zone_id": "euc1-az2"}
        self.servers = []

    # >>> lifecycle >>>
    def start(self):
        self.moto.start()
        self.moto_port = self.moto.get_host_and_port()[1]
        self.proxy = self._serve(self._proxy_handler())
        self.imds = self._serve(self._imds_handler())
        self.url = f"http://127.0.0.1:{self.proxy.server_address[1]}"
        self.imds_url = f"http://127.0.0.1:{self.imds.server_address[1]}"
        return self

    def _serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return server

    def stop(self):
        for s in self.servers:
            s.shutdown()
        self.moto.stop()
    # <<< lifecycle <<<

    # >>> the control API's operations >>>
    def reset_log(self):
        with self.lock:
            self.log.clear()

    def fail(self, service, action, status=503, code="ServiceUnavailable", times=1):
        with self.lock:
            self.faults[(service, action)] = {"status": int(status), "code": code, "times": int(times)}

    def override(self, service, action, status=200, body="", times=None, headers=None):
        with self.lock:
            if body is None:
                self.overrides.pop((service, action), None)
            else:
                self.overrides[(service, action)] = {"status": int(status), "body": body, "times": times,
                                                     "headers": headers or {}}

    def refused(self):
        """The logged calls their kind's policy does not allow (DryRun
        probes and unsigned refusals aside)."""
        with self.lock:
            return [e for e in self.log if e.get("kind") and not e.get("dry_run") and not e.get("allowed")]
    # <<< control <<<

    def _verify(self, method, path, query_string, headers, body):
        """(kind, service, region, error) of a request's signature."""
        m = AUTH.fullmatch(" ".join((headers.get("Authorization") or "").split()))
        if not m:
            return None, None, None, (403, "MissingAuthenticationToken", "Request is missing a SigV4 signature.")
        key_id, day, region, service, signed, signature = m.groups()
        kind = keys.kind_of(key_id)
        if kind is None:
            code = {"ec2": "AuthFailure", "s3": "InvalidAccessKeyId"}.get(service, "InvalidClientTokenId")
            return None, service, region, (403, code, "The security token included in the request is invalid.")
        token = None
        if kind == "node":
            token = headers.get("x-amz-security-token")
            if token != keys.NODE_ROLE_TOKEN or "x-amz-security-token" not in signed.split(";"):
                return kind, service, region, (403, "InvalidToken", "The session token is missing or invalid.")
        amz_date = headers.get("x-amz-date") or ""
        try:
            when = datetime.datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            return kind, service, region, (403, "IncompleteSignature", "x-amz-date is missing or malformed.")
        if abs(datetime.datetime.now(datetime.timezone.utc) - when) > MAX_SKEW or amz_date[:8] != day:
            return kind, service, region, (403, "RequestTimeTooSkewed", "The request time is too skewed.")
        content_sha = headers.get("x-amz-content-sha256")
        if content_sha and content_sha != "UNSIGNED-PAYLOAD" and content_sha != hashlib.sha256(body).hexdigest():
            return kind, service, region, (400, "XAmzContentSHA256Mismatch", "The payload hash does not match.")
        from botocore.auth import S3SigV4Auth, SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials

        names = signed.split(";")
        if "host" not in names:
            return kind, service, region, (403, "SignatureDoesNotMatch", "host is not signed.")
        req = AWSRequest(method=method, url=f"http://{headers.get('Host')}{path}"
                         + (f"?{query_string}" if query_string else ""),
                         headers={n: headers.get(n, "") for n in names}, data=body)
        req.context["timestamp"] = amz_date
        auth = (S3SigV4Auth if service == "s3" else SigV4Auth)(
            Credentials(key_id, keys.secret_of(kind), token), service, region)
        expected = auth.signature(auth.string_to_sign(req, auth.canonical_request(req)), req)
        if expected != signature:
            return kind, service, region, (403, "SignatureDoesNotMatch", "The request signature we calculated does"
                                           " not match the signature you provided.")
        return kind, service, region, None

    def _identity(self, kind):
        if kind == "node":
            arn = f"arn:aws:sts::{self.account}:assumed-role/{keys.user_name(self.env, 'node')}/" \
                  f"{self.imds_identity['instance_id']}"
            user_id = "AROAMBNODEROLEEXAMPLE:" + self.imds_identity["instance_id"]
        else:
            arn = f"arn:aws:iam::{self.account}:user/{keys.user_name(self.env, kind)}"
            user_id = "AIDA" + keys.KEYS[kind][0][4:]
        body = ("<GetCallerIdentityResponse xmlns=\"https://sts.amazonaws.com/doc/2011-06-15/\">"
                f"<GetCallerIdentityResult><Arn>{arn}</Arn><UserId>{user_id}</UserId><Account>{self.account}"
                f"</Account></GetCallerIdentityResult><ResponseMetadata><RequestId>{uuid.uuid4()}</RequestId>"
                "</ResponseMetadata></GetCallerIdentityResponse>")
        return 200, {"Content-Type": "text/xml"}, body.encode()

    def _ebs_check(self, action, headers, body):
        if action != "PutSnapshotBlock":
            return None
        checksum = base64.b64encode(hashlib.sha256(body).digest()).decode()
        if headers.get("x-amz-checksum-algorithm") != "SHA256" or headers.get("x-amz-checksum") != checksum:
            return error_answer("ebs", 400, "ValidationException", "The block's checksum does not match its data.")
        if str(len(body)) != headers.get("x-amz-data-length") or len(body) != EBS_BLOCK:
            return error_answer("ebs", 400, "ValidationException", "A block is 524288 bytes, its data length too.")
        return None

    def _forward(self, method, path, query_string, headers, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.moto_port, timeout=60)
        target = path + (f"?{query_string}" if query_string else "")
        send = {k: v for k, v in headers.items() if k.lower() not in ("connection", "content-length")}
        conn.request(method, target, body=body if method in ("PUT", "POST") else None, headers=send)
        r = conn.getresponse()
        raw = r.read()
        out = {k: v for k, v in r.getheaders() if k.lower() not in ("connection", "transfer-encoding",
                                                                     "content-length", "server", "date")}
        conn.close()
        return r.status, out, raw

    def handle(self, method, raw_path, headers, body):
        """(status, headers, body) of one proxied request, and its log entry."""
        split = urlsplit(raw_path)
        path, query_string = split.path, split.query
        query = parse_qsl(query_string, keep_blank_values=True)
        kind, service, region, problem = self._verify(method, path, query_string, headers, body)
        entry = {"kind": kind, "service": service, "action": None, "status": None, "method": method,
                 "path": path, "bucket": None, "dry_run": False, "allowed": False}
        params = {}
        if service in QUERY_SERVICES and body:
            params = dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))
            entry["action"] = params.get("Action")
        elif headers.get("x-amz-target"):
            entry["action"] = headers["x-amz-target"].rsplit(".", 1)[-1]
        elif service == "s3":
            entry["action"], entry["bucket"], _ = s3_action(method, path, query)
        elif service == "ebs":
            entry["action"] = ebs_action(method, path)
        entry["dry_run"] = service == "ec2" and params.get("DryRun") == "true"
        if kind:
            entry["allowed"] = self.policies.allowed(kind, service, entry["action"] or "", entry["bucket"])
        answer = self._answer(entry, problem, method, path, query_string, headers, body, params)
        entry["status"] = answer[0]
        with self.lock:
            self.log.append(entry)
        return answer

    def _answer(self, entry, problem, method, path, query_string, headers, body, params):
        service, action, kind = entry["service"], entry["action"], entry["kind"]
        if problem:
            return error_answer(service or "sts", *problem)
        with self.lock:
            fault = self.faults.get((service, action))
            if fault and fault["times"] > 0:
                fault["times"] -= 1
                return error_answer(service, fault["status"], fault["code"], "Injected by the harness.")
            canned = self.overrides.get((service, action))
            if canned is not None:
                if canned["times"] is not None:
                    canned["times"] -= 1
                    if canned["times"] <= 0:
                        self.overrides.pop((service, action), None)
                raw = canned["body"] if isinstance(canned["body"], str) else json.dumps(canned["body"])
                return canned["status"], {"Content-Type": "text/xml" if raw.startswith("<") else "application/json",
                                          **canned["headers"]}, raw.encode()
        if (service, action) == ("sts", "GetCallerIdentity"):
            return self._identity(kind)
        if entry["dry_run"]:
            if entry["allowed"]:
                return error_answer("ec2", 412, "DryRunOperation",
                                    "Request would have succeeded, but DryRun flag is set.")
            return error_answer("ec2", 403, "UnauthorizedOperation", "You are not authorized to perform this operation.")
        if self.enforce and not entry["allowed"]:
            return error_answer(service, 403, "AccessDenied", f"{kind} is not authorized to perform {service}:{action}"
                                f" (policies.yml).")
        if (service, action) == ("cloudtrail", "LookupEvents"):
            return 200, {"Content-Type": "application/x-amz-json-1.1"}, json.dumps({"Events": []}).encode()
        if (service, action) == ("servicequotas", "GetServiceQuota"):
            asked = json.loads(body or b"{}")
            with self.lock:
                value = self.quotas.get((asked.get("ServiceCode"), asked.get("QuotaCode")))
            if value is None:
                return error_answer(service, 400, "NoSuchResourceException", "No such quota in the harness.")
            quota = {"ServiceCode": asked["ServiceCode"], "QuotaCode": asked["QuotaCode"], "Value": value,
                     "Unit": "None", "Adjustable": True, "GlobalQuota": False}
            return 200, {"Content-Type": "application/x-amz-json-1.1"}, json.dumps({"Quota": quota}).encode()
        if service == "ebs":
            bad = self._ebs_check(action, headers, body)
            if bad:
                return bad
            if action == "StartSnapshot":
                token = (json.loads(body or b"{}") or {}).get("ClientToken")
                with self.lock:
                    if token and token in self.tokens:
                        return self.tokens[token]
                status, out, raw = self._forward(method, path, query_string, headers, body)
                if status in (200, 201):
                    doc = json.loads(raw)
                    doc["BlockSize"] = EBS_BLOCK
                    raw = json.dumps(doc).encode()
                    if token:
                        with self.lock:
                            self.tokens[token] = (status, out, raw)
                return status, out, raw
        return self._forward(method, path, query_string, headers, body)

    def _proxy_handler(self):
        harness = self

        class Proxy(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                try:
                    status, out, raw = harness.handle(self.command, self.path, _Headers(headers), body)
                except Exception as e:  # noqa: BLE001 (a harness bug is a 500, never a hang)
                    status, out, raw = error_answer("s3", 500, "HarnessError", type(e).__name__ + ": " + str(e))
                self.send_response(status)
                for k, v in out.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _any

        return Proxy

    def _imds_handler(self):
        harness = self

        class Imds(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, status, text, ctype="text/plain"):
                raw = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_PUT(self):
                if self.path != "/latest/api/token" or not self.headers.get("X-aws-ec2-metadata-token-ttl-seconds"):
                    return self._send(400, "")
                token = uuid.uuid4().hex
                with harness.lock:
                    harness.imds_tokens.add(token)
                self._send(200, token)

            def do_GET(self):
                with harness.lock:
                    ok = self.headers.get("X-aws-ec2-metadata-token") in harness.imds_tokens
                    ident = dict(harness.imds_identity)
                if not ok:
                    return self._send(401, "")
                base = "/latest/meta-data/"
                role = ident["role"]
                now = datetime.datetime.now(datetime.timezone.utc)
                creds = {"Code": "Success", "Type": "AWS-HMAC", "AccessKeyId": keys.NODE_ROLE_KEY[0],
                         "SecretAccessKey": keys.NODE_ROLE_KEY[1], "Token": keys.NODE_ROLE_TOKEN,
                         "LastUpdated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "Expiration": (now + datetime.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")}
                answers = {
                    base + "mac": ident["mac"],
                    base + "instance-id": ident["instance_id"],
                    base + "placement/region": ident["region"],
                    base + "placement/availability-zone-id": ident["zone_id"],
                    base + f"network/interfaces/macs/{ident['mac']}/interface-id": ident["interface_id"],
                    base + "iam/security-credentials/": role,
                    base + f"iam/security-credentials/{role}": json.dumps(creds),
                }
                if self.path not in answers:
                    return self._send(404, "")
                self._send(200, answers[self.path])

        return Imds


class _Headers(dict):
    """Headers by name, any case."""

    def get(self, name, default=None):
        for k, v in self.items():
            if k.lower() == name.lower():
                return v
        return default

    def __contains__(self, name):
        return any(k.lower() == str(name).lower() for k in self.keys())

    def __getitem__(self, name):
        v = self.get(name)
        if v is None:
            raise KeyError(name)
        return v
