#!/usr/bin/env python3
"""The logs bucket's facts, and its delete (mainbus purge --logs-bucket;
https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets). Standard library only: every request goes
through s3-request.sh, which signs it with curl.

  logs_bucket.py facts|delete ENDPOINT BUCKET BACKUP_BUCKET REGION ENV WAIT INTERVAL

The logs-store key on stdin, two lines (the access key id, the secret), as
s3-request.sh takes it: read into memory and handed to each request on
that request's stdin, never an argument, a file or the output. Prints one
JSON line and exits 0 once an answer was judged (state present, absent,
deleted, refused or failed, with problems, the counts and how many entries
were deleted); exits 2 on wrong arguments or no key.

Only the logs bucket, with the logs key. Refused before any other request
when BUCKET is BACKUP_BUCKET, and after the first one (ListBuckets with the
logs key) when the key is refused or lists the backup bucket: the
judgements are the preflight's own (filter_plugins/object_store.py). A
bucket the key does not list is absent only when HEAD says 404: any other
answer means it belongs to another project or key.

delete empties the bucket and deletes it, as a store without a client
library needs it: unfinished multipart uploads aborted; then every version
and delete marker removed, 250 at a time, from the first page of ?versions
again and again (a bucket with versioning needs nothing more); then the
bucket itself, back to the uploads when it still answers BucketNotEmpty.
An object's key travels in DeleteObjects' body, an upload's in the request's
path, where curl would collapse a dot segment before signing (--path-as-is
is refused with --aws-sigv4): an upload with such a key is reported, never
aborted at another path. Object Lock is never bypassed: a locked entry answers AccessDenied, which
is reported and stops the run. Last, the delete is verified, never
inferred from the 204: ListBuckets (200) does not list the bucket and HEAD
answers 404, three times in a row, one INTERVAL apart, for at most WAIT
seconds (a store lists a deleted bucket for some seconds more). Every
request here is idempotent, so a run interrupted anywhere is simply run
again, and an absent bucket is success.
"""

import json
import math
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "filter_plugins"))
import object_store as fl  # noqa: E402

REQUEST = HERE / "s3-request.sh"
PAGE = 250
RETRY = (0, 429, 500, 502, 503, 504)
BUCKET_SHAPE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
ROUNDS = 5
PASSES = 3


class Stop(Exception):
    """The run ends with this state and these problems."""

    def __init__(self, state, *problems):
        super().__init__(problems[0] if problems else state)
        self.state = state
        self.problems = list(problems)
        # True once the store answered the bucket's own delete: whatever stops
        # the run after that is about the listing, not about a half-emptied bucket.
        self.bucket_deleted = False


def enc(value):
    return urllib.parse.quote(value, safe="-_.~")


def query(params):
    """The query as curl signs it: parameters in alphabetical order, each
    with its =, values percent-encoded."""
    return "&".join(f"{k}={enc(v)}" for k, v in sorted(params.items()))


class Store:
    def __init__(self, endpoint, region, bucket, key, interval):
        self.endpoint, self.region, self.bucket = endpoint.rstrip("/"), region, bucket
        self.key = key
        # 1, 2, 4, 8 seconds in a store's own time; a test's short interval
        # shortens them.
        self.base = min(1.0, interval)

    def once(self, method, target, body=None):
        args = [str(REQUEST), method, self.endpoint + target, self.region] + ([body] if body else [])
        p = subprocess.run(args, input=self.key, capture_output=True, text=True)
        if p.returncode != 0:
            raise Stop("failed", f"s3-request.sh failed (exit {p.returncode}): {p.stderr.strip()[-200:]}")
        return p.stdout

    def request(self, method, target, body=None):
        """s3-request.sh's output; a status that is worth another try (no
        answer, 429, 5xx) is tried up to five times, 1, 2, 4, 8 s apart."""
        for attempt in range(5):
            out = self.once(method, target, body)
            if fl.s3_response(out)["status"] not in RETRY or attempt == 4:
                return out
            time.sleep(self.base * 2 ** attempt)
        return out

    def path(self, key=""):
        return f"/{self.bucket}" + (f"/{urllib.parse.quote(key, safe='-_.~/')}" if key else "")

    def list_buckets(self):
        return self.request("GET", "/")

    def head(self):
        return fl.s3_response(self.request("HEAD", self.path()))["status"]

    def versions(self, key_marker="", version_marker=""):
        params = {"max-keys": str(PAGE), "versions": ""}
        if key_marker or version_marker:
            params.update({"key-marker": key_marker, "version-id-marker": version_marker})
        v = fl.object_store_versions(self.request("GET", f"{self.path()}?{query(params)}"))
        if v["error"]:
            raise Stop("failed", v["error"])
        return v

    def uploads(self, key_marker="", upload_marker=""):
        params = {"max-uploads": str(PAGE), "uploads": ""}
        if key_marker or upload_marker:
            params.update({"key-marker": key_marker, "upload-id-marker": upload_marker})
        u = fl.object_store_uploads(self.request("GET", f"{self.path()}?{query(params)}"))
        if u["error"]:
            raise Stop("failed", u["error"])
        return u


def start(store, bucket, backup, endpoint, env):
    """Both modes, before anything else: the names, the logs key, the
    bucket. True when the bucket is the logs key's, False when it is
    absent."""
    names = fl.object_store_logs_delete_problems("hcloud", "lab", True, bucket, backup, env)
    if names:
        raise Stop("refused", *names)
    listing = store.list_buckets()
    problems = fl.object_store_logs_key_problems(listing, endpoint, backup, env)
    if problems:
        raise Stop("refused", *problems)
    # The preflight's judgement above takes a 200 that is no bucket listing
    # for "sees no bucket": here that would pass the backup guard and read
    # the bucket as absent on no evidence.
    buckets = fl.object_store_buckets(listing)
    if buckets["error"]:
        raise Stop("failed", f"{endpoint} did not list logs-store's buckets ({buckets['error']}): a wrong"
                             " backup_store.endpoint, a proxy or a portal? The bucket cannot be judged present or"
                             " absent, and the backup guard has nothing to look at. Nothing was deleted.")
    if bucket in buckets["names"]:
        return True
    status = store.head()
    if status == 404:
        return False
    if status in (403, 301):
        raise Stop("refused", f"The logs bucket {bucket} exists at {endpoint} but is not logs-store's (HTTP {status}):"
                              " it is in another project, or logs-store is the key of another one. Nothing was"
                              ' deleted (https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets).')
    raise Stop("failed", f"{endpoint} answered HTTP {status} to HEAD {bucket}, which logs-store does not list:"
                         " nothing was deleted. Run the command again when the store answers.")


def facts(store):
    out = {"objects": 0, "older": 0, "markers": 0, "uploads": 0, "bytes": 0}
    markers, seen = ("", ""), None
    while True:
        page = store.versions(*markers)
        for e in page["entries"]:
            out["bytes"] += e["size"]
            if e["marker"]:
                out["markers"] += 1
            elif e["latest"]:
                out["objects"] += 1
            else:
                out["older"] += 1
        if not page["truncated"]:
            break
        last = (page["entries"][-1]["key"], page["entries"][-1]["version"]) if page["entries"] else ("", "")
        nxt = (page["key_marker"], page["version_marker"]) if page["key_marker"] else last
        if nxt == markers or not nxt[0] or nxt == seen:
            raise Stop("failed", "the versions listing is truncated but does not advance.")
        seen, markers = markers, nxt
    markers, seen = ("", ""), None
    while True:
        page = store.uploads(*markers)
        out["uploads"] += len(page["uploads"])
        if not page["truncated"]:
            break
        last = (page["uploads"][-1]["key"], page["uploads"][-1]["upload"]) if page["uploads"] else ("", "")
        nxt = (page["key_marker"], page["upload_marker"]) if page["key_marker"] else last
        if nxt == markers or not nxt[0] or nxt == seen:
            raise Stop("failed", "the uploads listing is truncated but does not advance.")
        seen, markers = markers, nxt
    return out


class Stall:
    """The same first page twice in a row: the store has not caught up (or a
    delete did nothing). Waits INTERVAL, and gives up after WAIT seconds
    without a change."""

    def __init__(self, wait, interval):
        self.wait, self.interval = wait, interval
        self.prev, self.since = None, None

    def stuck(self, ident):
        now = time.monotonic()
        if ident != self.prev:
            self.prev, self.since = ident, now
            return False
        if now - self.since >= self.wait:
            return True
        time.sleep(self.interval)
        return False


def abort_uploads(store, wait, interval, endpoint):
    stall, n = Stall(wait, interval), 0
    while True:
        page = store.uploads()
        if not page["uploads"]:
            return n
        if stall.stuck({(u["key"], u["upload"]) for u in page["uploads"]}):
            raise Stop("failed", f"{endpoint} still lists {len(page['uploads'])} unfinished uploads of the logs bucket"
                                 f" {store.bucket} after aborting them, first {page['uploads'][0]['key']}. The bucket is"
                                 " still there; nothing else of the environment was changed. Run the command again.")
        for u in page["uploads"]:
            # An upload's key is part of the request's path, where curl removes
            # dot segments before it signs (--path-as-is is refused with
            # --aws-sigv4): such a key would be aborted at another path.
            if {"." , ".."} & set(u["key"].split("/")):
                raise Stop("failed", f"The logs bucket {store.bucket} at {endpoint} holds an unfinished upload whose key"
                                     f" has a dot segment ({u['key']}), which this command cannot abort: abort it in"
                                     " the Hetzner console, then run the command again. Earlier uploads, and objects of an earlier round,"
                                     " may already be gone: the bucket may be partly emptied.")
            r = fl.s3_response(store.request("DELETE", f"{store.path(u['key'])}?{query({'uploadId': u['upload']})}"))
            if r["status"] == 204 or (r["status"] == 404 and r["code"] == "NoSuchUpload"):
                n += 1
                continue
            raise Stop("failed", f"{endpoint} did not abort the upload of {u['key']} in the logs bucket {store.bucket}:"
                                 f" HTTP {r['status']} {r['code']} {r['message']}. The bucket is still there; nothing"
                                 " else of the environment was changed. Run the command again.")


def delete_objects(store, wait, interval, endpoint):
    stall, n = Stall(wait, interval), 0
    while True:
        page = store.versions()
        if not page["entries"]:
            return n
        if stall.stuck({(e["key"], e["version"]) for e in page["entries"]}):
            raise Stop("failed", f"{endpoint} still lists {len(page['entries'])} objects of the logs bucket {store.bucket}"
                                 f" after deleting them, first {page['entries'][0]['key']}. The bucket is still"
                                 " there; nothing else of the environment was changed. Run the command again.")
        for chunk in fl.object_store_delete_chunks(page["entries"]):
            errors = fl.object_store_delete_errors(
                store.request("POST", f"{store.path()}?{query({'delete': ''})}", fl.object_store_delete_body(chunk)))
            if errors:
                first = errors[0]
                raise Stop("failed", f"{endpoint} did not delete {len(errors)} objects of the logs bucket {store.bucket},"
                                     f" first {first['key'] or '(the request)'}: {first['code']} {first['message']}."
                                     " The bucket is still there; nothing else of the environment was changed."
                                     " Run the command again.")
            n += len(chunk)


def verify(store, wait, interval, endpoint):
    """Deleted only when three passes in a row say so."""
    deadline, passes = time.monotonic() + wait, 0
    while True:
        buckets = fl.object_store_buckets(store.list_buckets())
        listed = store.bucket in buckets["names"]
        status = store.head()
        if not buckets["error"] and not listed and status == 404:
            passes += 1
            if passes >= PASSES:
                return
        else:
            passes = 0
        if time.monotonic() >= deadline:
            stop = Stop("failed", f"{endpoint} answered the delete of the logs bucket {store.bucket}, but after"
                                 f" {wait:g} s it is still there (listed: {'yes' if listed else 'no'}"
                                 f"{', ListBuckets: ' + buckets['error'] if buckets['error'] else ''}, HEAD: HTTP"
                                 f" {status}). Nothing else of the environment was changed. Run the command again in"
                                 " some minutes.")
            stop.bucket_deleted = True
            raise stop
        time.sleep(interval)


def delete(store, wait, interval, endpoint):
    deleted = 0
    for _ in range(ROUNDS):
        abort_uploads(store, wait, interval, endpoint)
        deleted += delete_objects(store, wait, interval, endpoint)
        r = fl.s3_response(store.request("DELETE", store.path()))
        if r["status"] == 204 or (r["status"] == 404 and r["code"] == "NoSuchBucket"):
            verify(store, wait, interval, endpoint)
            return deleted
        if not (r["status"] == 409 and r["code"] == "BucketNotEmpty"):
            raise Stop("failed", f"{endpoint} refused to delete the logs bucket {store.bucket}: HTTP {r['status']}"
                                 f" {r['code']} {r['message']}. The bucket is still there; nothing else of the"
                                 " environment was changed. Run the command again.")
    raise Stop("failed", f"{endpoint} still answers BucketNotEmpty for the logs bucket {store.bucket} after {ROUNDS}"
                         " rounds of emptying it: something keeps writing to it. Nothing else of the environment was"
                         " changed. Run the command again.")


def main(argv, stdin):
    if len(argv) != 8 or argv[0] not in ("facts", "delete"):
        print("usage: logs_bucket.py facts|delete ENDPOINT BUCKET BACKUP_BUCKET REGION ENV WAIT INTERVAL,"
              " the key on stdin", file=sys.stderr)
        return 2
    mode, endpoint, bucket, backup, region, env = argv[:6]
    try:
        wait, interval = float(argv[6]), float(argv[7])
    except ValueError:
        wait = interval = -1
    if not (math.isfinite(wait) and math.isfinite(interval) and wait >= 0 and interval >= 0) \
            or not BUCKET_SHAPE.fullmatch(bucket) or not endpoint.startswith(("https://", "http://")):
        print("logs_bucket.py: wrong arguments (a bucket name, an http(s) endpoint, WAIT and INTERVAL in seconds)",
              file=sys.stderr)
        return 2
    lines = stdin.read().split("\n")
    if len(lines) < 2 or not lines[0] or not lines[1]:
        print("logs_bucket.py: no key on stdin (two lines: access key id, secret)", file=sys.stderr)
        return 2
    store = Store(endpoint, region, bucket, f"{lines[0]}\n{lines[1]}\n", interval)
    out = {"state": "failed", "problems": [], "objects": 0, "older": 0, "markers": 0, "uploads": 0, "bytes": 0,
           "deleted": 0}
    emptying = False
    emptied_part = True
    try:
        present = start(store, bucket, backup, endpoint, env)
        if not present:
            out["state"] = "absent"
        elif mode == "facts":
            out.update(facts(store))
            out["state"] = "present"
        else:
            emptying = True
            out["deleted"] = delete(store, wait, interval, endpoint)
            out["state"] = "deleted"
    except Stop as stop:
        out["state"], out["problems"] = stop.state, stop.problems
        emptied_part = not stop.bucket_deleted
    except Exception as exc:  # noqa: BLE001 - reported, never a traceback with request details
        out["state"], out["problems"] = "failed", [f"logs_bucket.py: {type(exc).__name__}: {exc}"]
    if emptying and emptied_part and out["state"] == "failed" and not any("partly emptied" in x for x in out["problems"]):
        # A delete (a listing, a request, a crash) that stops here may already
        # have sent its first write: never "nothing was deleted".
        out["problems"].append("The bucket may be partly emptied; nothing else of the environment was changed."
                               " Run the command again.")
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
