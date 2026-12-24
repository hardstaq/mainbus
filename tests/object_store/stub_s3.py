"""A stub of Hetzner Object Storage for tests/object_store and
tests/fresh_clone: the S3 requests roles/object_store and the CronJob
backup-object-lock (platform/backup/object-lock/check.sh) make, with keys
per project as Hetzner issues them, and AWS Signature Version 4 checked
for real, so a request signed with the wrong secret or region is refused.

State, one dict (JSON when run as a process):
  keys      {access key id: {"secret": ..., "project": ...}}
  buckets   {name: {"project": ..., "lock": null | {"mode", "days"},
             "lock_enabled": bool, "objects": {key: {"modified", "mode",
             "size"}}, "versions": [{"key", "id", "size", "latest",
             "marker", "mode"}], "versioned": bool, "uploads": {id: key}}}
            An object is the version "null" (size 1 unless it says), "versions"
            holds more versions and delete markers; "mode": "COMPLIANCE" on an
            object or a version makes its delete an AccessDenied.
  linger    N: after a bucket delete the next N ListBuckets of its project
            still list it, as an eventually consistent store does (HEAD
            answers 404 at once); linger_head N: HEAD answers 200 N more times.
  appear    {"bucket", "id", "key"}: an unfinished upload that shows up at the
            first DeleteBucket of that bucket, which then answers 409
            BucketNotEmpty.
  faults    [[method, substring of path?query, status, count, skip?]]: the
            next count such requests (after skip of them, 0 when absent)
            answer status (503), or, with "lie", a 204 that removes nothing,
            with "html" a 200 with a web page (a proxy's or a portal's), with
            "empty" a 200 with no body.
Every request is appended to log as {method, path, query, key, status}.

Served requests:
  GET /                         ListBuckets: the key's project's buckets
  PUT /<bucket>                 CreateBucket in the key's project
  HEAD /<bucket>                HeadBucket: 200, 403 another project, 404
  DELETE /<bucket>              DeleteBucket: 409 BucketNotEmpty while it holds
                                objects, versions, markers or uploads
  GET /<bucket>?object-lock     GetObjectLockConfiguration
  PUT /<bucket>?object-lock     PutObjectLockConfiguration (Content-MD5
                                required, as AWS does)
  GET /<bucket>?list-type=2     ListObjectsV2, one page
  GET /<bucket>?versions        ListObjectVersions, paged by max-keys,
                                key-marker and version-id-marker
  GET /<bucket>?uploads         ListMultipartUploads, paged likewise
  DELETE /<bucket>/<key>?uploadId=  AbortMultipartUpload
  POST /<bucket>?delete         DeleteObjects: Content-MD5 required, at most
                                1000 entries, refused with any
                                x-amz-checksum-* or x-amz-sdk-checksum-algorithm
                                header (Hetzner rejects the newer SDKs'
                                checksums), a locked entry answers an <Error>
                                AccessDenied, a delete without VersionId on a
                                versioned bucket only adds a marker
  HEAD /<bucket>/<key>          HeadObject, with x-amz-object-lock-mode
A bucket of another project answers 403 AccessDenied.

As a process: serve.py-like, `python stub_s3.py STATE_FILE`, prints its
URL on the first line, saves the state to STATE_FILE after every change.
"""

import base64
import hashlib
import hmac
import json
import re
import sys
import threading
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

XMLNS = "http://s3.amazonaws.com/doc/2006-03-01/"
AUTH = re.compile(r"AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/([^/]+)/s3/aws4_request, *"
                  r"SignedHeaders=([^,]+), *Signature=([0-9a-f]{64})")


def _sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _uri_encode(s, slash=True):
    return urllib.parse.quote(s, safe="-_.~" + ("/" if slash else ""))


class Stub:
    def __init__(self, state, save=None):
        self.state = state
        self.state.setdefault("keys", {})
        self.state.setdefault("buckets", {})
        self.state.setdefault("log", [])
        self.save = save
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                stub.handle(self, "GET")

            def do_PUT(self):
                stub.handle(self, "PUT")

            def do_HEAD(self):
                stub.handle(self, "HEAD")

            def do_DELETE(self):
                stub.handle(self, "DELETE")

            def do_POST(self):
                stub.handle(self, "POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # >>> Signature Version 4 >>>
    def _verify(self, h, method, raw_path, query, body):
        """The access key id when the request is signed with its secret,
        else (None, code)."""
        m = AUTH.fullmatch(h.headers.get("Authorization", "").strip())
        if not m:
            return None, "AccessDenied"
        key_id, day, region, signed, signature = m.groups()
        key = self.state["keys"].get(key_id)
        if key is None:
            return None, "InvalidAccessKeyId"
        payload = h.headers.get("x-amz-content-sha256") or hashlib.sha256(body).hexdigest()
        if payload != "UNSIGNED-PAYLOAD" and payload != hashlib.sha256(body).hexdigest():
            return None, "XAmzContentSHA256Mismatch"
        pairs = sorted((_uri_encode(urllib.parse.unquote(k), False), _uri_encode(urllib.parse.unquote(v), False))
                       for k, _, v in (p.partition("=") for p in query.split("&") if p))
        cquery = "&".join(f"{k}={v}" for k, v in pairs)
        names = signed.split(";")
        cheaders = "".join(f"{n}:{' '.join((h.headers.get(n) or '').split())}\n" for n in names)
        creq = "\n".join([method, raw_path or "/", cquery, cheaders, signed, payload])
        amz_date = h.headers.get("x-amz-date", "")
        sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, f"{day}/{region}/s3/aws4_request",
                         hashlib.sha256(creq.encode()).hexdigest()])
        k = _sign(("AWS4" + key["secret"]).encode(), day)
        k = _sign(k, region)
        k = _sign(k, "s3")
        k = _sign(k, "aws4_request")
        if not hmac.compare_digest(hmac.new(k, sts.encode(), hashlib.sha256).hexdigest(), signature):
            return None, "SignatureDoesNotMatch"
        if region != self.state.get("region", region):
            return None, "AuthorizationHeaderMalformed"
        return key_id, None
    # <<< Signature Version 4 <<<

    def _send(self, h, status, body="", headers=None):
        data = body.encode() if isinstance(body, str) else body
        h.send_response(status)
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.send_header("Content-Type", "application/xml")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if h.command != "HEAD":
            h.wfile.write(data)
        return status

    def _error(self, h, status, code, message=""):
        return self._send(h, status, f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code>'
                                     f"<Message>{message or code}</Message></Error>")

    def handle(self, h, method):
        raw_path, _, query = h.path.partition("?")
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        with self.lock:
            key_id, err = self._verify(h, method, raw_path, query, body)
            entry = {"method": method, "path": raw_path, "query": query, "key": key_id}
            fault = None if err else self._fault(method, f"{raw_path}?{query}")
            if err:
                status = self._error(h, 403, err)
            elif fault == "lie":
                status = self._send(h, 204)
            elif fault == "html":
                status = self._send(h, 200, "<html><body>Welcome to the portal</body></html>")
            elif fault == "empty":
                status = self._send(h, 200, "")
            elif fault:
                status = self._error(h, int(fault), "ServiceUnavailable")
            else:
                status = self._route(h, method, raw_path, query, body, key_id)
            entry["status"] = status
            self.state["log"].append(entry)
            if self.save:
                self.save(self.state)

    def _fault(self, method, target):
        """The injected fault for this request (state["faults"]): a status,
        "lie", or None; each fault is used count times."""
        for f in self.state.get("faults", []):
            if f[0] == method and f[1] in target and f[3] > 0:
                if len(f) > 4 and f[4] > 0:
                    f[4] -= 1
                    continue
                f[3] -= 1
                return f[2]
        return None

    def _entries(self, b):
        """Every version of every key, as ListObjectVersions orders them."""
        out = [{"key": k, "id": "null", "size": o.get("size", 1), "latest": True, "marker": False,
                "mode": o.get("mode")} for k, o in b["objects"].items()]
        out += [{"key": v["key"], "id": v["id"], "size": v.get("size", 1), "latest": v.get("latest", False),
                 "marker": v.get("marker", False), "mode": v.get("mode")} for v in b.get("versions", [])]
        return sorted(out, key=lambda e: e["key"].encode())

    @staticmethod
    def _page(items, ident, key_marker, id_marker, limit):
        """items after the marker, at most limit: (page, truncated)."""
        if key_marker:
            pos = next((i for i, e in enumerate(items) if e["key"] == key_marker and e[ident] == id_marker), None)
            if pos is not None:
                items = items[pos + 1:]
            else:
                items = [e for e in items if e["key"].encode() > key_marker.encode()]
        return items[:limit], len(items) > limit

    def _list_versions(self, h, bucket, b, params):
        page, more = self._page(self._entries(b), "id", params.get("key-marker", ""),
                                params.get("version-id-marker", ""), int(params.get("max-keys", 1000)))
        items = "".join(
            f"<{'DeleteMarker' if e['marker'] else 'Version'}><Key>{escape(e['key'])}</Key><VersionId>{e['id']}"
            f"</VersionId><IsLatest>{'true' if e['latest'] else 'false'}</IsLatest>"
            + ("" if e["marker"] else f"<Size>{e['size']}</Size>")
            + f"</{'DeleteMarker' if e['marker'] else 'Version'}>" for e in page)
        nxt = (f"<NextKeyMarker>{escape(page[-1]['key'])}</NextKeyMarker><NextVersionIdMarker>{page[-1]['id']}"
               "</NextVersionIdMarker>") if more and page else ""
        return self._send(h, 200, f'<?xml version="1.0" encoding="UTF-8"?><ListVersionsResult xmlns="{XMLNS}">'
                                  f"<Name>{bucket}</Name><IsTruncated>{'true' if more else 'false'}</IsTruncated>"
                                  f"{nxt}{items}</ListVersionsResult>")

    def _list_uploads(self, h, bucket, b, params):
        ups = sorted(({"key": k, "id": i} for i, k in b.get("uploads", {}).items()),
                     key=lambda e: (e["key"].encode(), e["id"]))
        page, more = self._page(ups, "id", params.get("key-marker", ""), params.get("upload-id-marker", ""),
                                int(params.get("max-uploads", 1000)))
        items = "".join(f"<Upload><Key>{escape(e['key'])}</Key><UploadId>{e['id']}</UploadId></Upload>"
                        for e in page)
        nxt = (f"<NextKeyMarker>{escape(page[-1]['key'])}</NextKeyMarker><NextUploadIdMarker>{page[-1]['id']}"
               "</NextUploadIdMarker>") if more and page else ""
        return self._send(h, 200, f'<?xml version="1.0" encoding="UTF-8"?><ListMultipartUploadsResult '
                                  f'xmlns="{XMLNS}"><Bucket>{bucket}</Bucket><IsTruncated>'
                                  f"{'true' if more else 'false'}</IsTruncated>{nxt}{items}"
                                  "</ListMultipartUploadsResult>")

    def _delete_objects(self, h, b, body):
        """DeleteObjects as Hetzner serves it."""
        md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
        if h.headers.get("Content-MD5") != md5:
            return self._error(h, 400, "InvalidRequest", "Content-MD5 missing or wrong")
        if any(n.lower().startswith("x-amz-checksum-") or n.lower() == "x-amz-sdk-checksum-algorithm"
               for n in h.headers.keys()):
            return self._error(h, 400, "InvalidRequest", "checksum headers are not accepted")
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return self._error(h, 400, "MalformedXML")
        objects = [o for o in root if o.tag.rsplit("}", 1)[-1] == "Object"]
        if len(objects) > 1000:
            return self._error(h, 400, "MalformedXML", "more than 1000 keys")
        errors = ""
        for o in objects:
            key = next((e.text or "" for e in o if e.tag.rsplit("}", 1)[-1] == "Key"), "")
            vid = next((e.text or "" for e in o if e.tag.rsplit("}", 1)[-1] == "VersionId"), "")
            found = [v for v in b.get("versions", []) if v["key"] == key and v["id"] == vid] if vid else []
            if vid in ("", "null") and key in b["objects"] or found:
                locked = (found[0] if found else b["objects"][key]).get("mode") == "COMPLIANCE"
                if locked:
                    errors += (f"<Error><Key>{escape(key)}</Key><VersionId>{vid}</VersionId><Code>AccessDenied"
                               "</Code><Message>Access Denied because object protected by object lock."
                               "</Message></Error>")
                elif found:
                    b["versions"].remove(found[0])
                elif vid == "" and b.get("versioned"):
                    b.setdefault("versions", []).append({"key": key, "id": f"dm{len(b.get('versions', []))}",
                                                         "size": 0, "latest": True, "marker": True})
                else:
                    del b["objects"][key]
        return self._send(h, 200, f'<?xml version="1.0" encoding="UTF-8"?><DeleteResult xmlns="{XMLNS}">'
                                  f"{errors}</DeleteResult>")

    def _route(self, h, method, raw_path, query, body, key_id):
        project = self.state["keys"][key_id]["project"]
        params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
        parts = urllib.parse.unquote(raw_path).lstrip("/").split("/", 1)
        bucket, obj = parts[0], (parts[1] if len(parts) > 1 else "")
        buckets = self.state["buckets"]
        lingering = self.state.setdefault("lingering", {})
        if not bucket:
            if method != "GET":
                return self._error(h, 405, "MethodNotAllowed")
            names = {n for n, b in buckets.items() if b["project"] == project}
            for n, lg in list(lingering.items()):
                if lg["project"] == project and lg["list"] > 0 and n not in buckets:
                    names.add(n)
                    lg["list"] -= 1
            names = sorted(names)
            items = "".join(f"<Bucket><Name>{n}</Name><CreationDate>2026-11-25T00:00:00.000Z</CreationDate></Bucket>"
                            for n in names)
            return self._send(h, 200, f'<?xml version="1.0" encoding="UTF-8"?><ListAllMyBucketsResult xmlns="{XMLNS}">'
                                      f"<Owner><ID>{project}</ID></Owner><Buckets>{items}</Buckets>"
                                      "</ListAllMyBucketsResult>")
        b = buckets.get(bucket)
        if method == "HEAD" and not obj:
            lg = lingering.get(bucket)
            if b is None:
                if lg and lg["project"] == project and lg.get("head", 0) > 0:
                    lg["head"] -= 1
                    return self._send(h, 200)
                return self._send(h, 404)
            return self._send(h, 200 if b["project"] == project else 403)
        if method == "DELETE" and not obj and b is not None and b["project"] == project:
            late = self.state.get("appear")
            if late and late["bucket"] == bucket:
                b.setdefault("uploads", {})[late["id"]] = late["key"]
                del self.state["appear"]
            if b["objects"] or b.get("versions") or b.get("uploads"):
                return self._error(h, 409, "BucketNotEmpty")
            del buckets[bucket]
            lingering[bucket] = {"project": project, "list": int(self.state.get("linger", 0)),
                                 "head": int(self.state.get("linger_head", 0))}
            return self._send(h, 204)
        if method == "PUT" and not obj and "object-lock" not in params:
            if b is None:
                buckets[bucket] = {"project": project, "lock_enabled": False, "lock": None, "objects": {}}
                return self._send(h, 200)
            if b["project"] == project:
                return self._error(h, 409, "BucketAlreadyOwnedByYou")
            return self._error(h, 409, "BucketAlreadyExists")
        if b is None:
            return self._error(h, 404, "NoSuchBucket")
        if b["project"] != project:
            return self._error(h, 403, "AccessDenied")
        if "object-lock" in params and not obj:
            if method == "GET":
                if not b["lock_enabled"]:
                    return self._error(h, 404, "ObjectLockConfigurationNotFoundError")
                rule = (f"<Rule><DefaultRetention><Mode>{b['lock']['mode']}</Mode><Days>{b['lock']['days']}</Days>"
                        "</DefaultRetention></Rule>") if b.get("lock") else ""
                return self._send(h, 200, f'<?xml version="1.0" encoding="UTF-8"?><ObjectLockConfiguration '
                                          f'xmlns="{XMLNS}"><ObjectLockEnabled>Enabled</ObjectLockEnabled>{rule}'
                                          "</ObjectLockConfiguration>")
            if method == "PUT":
                md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
                if h.headers.get("Content-MD5") != md5:
                    return self._error(h, 400, "InvalidRequest", "Content-MD5 missing or wrong")
                if not b["lock_enabled"]:
                    return self._error(h, 409, "InvalidBucketState")
                text = body.decode()
                mode = re.search(r"<Mode>([^<]*)</Mode>", text)
                days = re.search(r"<Days>(\d+)</Days>", text)
                b["lock"] = {"mode": mode.group(1), "days": int(days.group(1))} if mode and days else None
                return self._send(h, 200)
        if method == "GET" and "versions" in params and not obj:
            return self._list_versions(h, bucket, b, params)
        if method == "GET" and "uploads" in params and not obj:
            return self._list_uploads(h, bucket, b, params)
        if method == "DELETE" and obj and "uploadId" in params:
            if b.get("uploads", {}).get(params["uploadId"]) != obj:
                return self._error(h, 404, "NoSuchUpload")
            del b["uploads"][params["uploadId"]]
            return self._send(h, 204)
        if method == "POST" and "delete" in params and not obj:
            return self._delete_objects(h, b, body)
        if method == "GET" and params.get("list-type") == "2" and not obj:
            items = "".join(f"<Contents><Key>{k}</Key><LastModified>{o['modified']}</LastModified><Size>1</Size>"
                            "</Contents>" for k, o in sorted(b["objects"].items()))
            return self._send(h, 200, f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="{XMLNS}">'
                                      f"<Name>{bucket}</Name>{items}</ListBucketResult>")
        if method == "HEAD" and obj:
            o = b["objects"].get(obj)
            if o is None:
                return self._send(h, 404)
            headers = {"Last-Modified": o["modified"]}
            if o.get("mode"):
                headers["x-amz-object-lock-mode"] = o["mode"]
                headers["x-amz-object-lock-retain-until-date"] = "2026-12-31T00:00:00.000Z"
            return self._send(h, 200, b"", headers)
        return self._error(h, 501, "NotImplemented")


def now_iso(hours_ago=0):
    t = datetime.now(timezone.utc).timestamp() - hours_ago * 3600
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


if __name__ == "__main__":
    path = sys.argv[1]
    with open(path, encoding="utf-8") as fh:
        initial = json.load(fh)

    def save(state):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    s = Stub(initial, save)
    print(s.url, flush=True)
    s.server.serve_forever()
