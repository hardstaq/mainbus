"""The two buckets on Hetzner Object Storage, offline
(https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets). Part of mainbus
test (--suite object_store).

Against tests/object_store/stub_s3.py, a stub of the store that checks
AWS Signature Version 4 for real and keeps buckets per project:

- the judgements of roles/object_store (filter_plugins/object_store.py);
- files/s3-request.sh: signed with the key on stdin, never as an
  argument; a wrong secret or region refused; no key refused;
- the CronJob's platform/backup/object-lock/check.sh: passes on Object
  Lock with Compliance for enough days and a recent locked object, fails
  without the lock, on Governance, on too few days, on a recent object
  without a lock;
- the role itself, with keys encrypted by the pinned sops to a throwaway
  age key (mainbus tools; without them these cases are skipped and said so):
  the preflight's check refuses a logs key that sees the backup bucket, a
  backup key that sees the logs bucket, a missing backup bucket, a wrong
  secret, and on stage pre and prod a backup bucket without Object Lock
  (a lock read refused with 403, a 5xx or no answer is a refused read, not
  a missing lock); the stage decides through group_vars
  (mainbus_backup_object_lock_required) with no override: pre and prod
  read and set the lock, lab never;
  mainbus up's run creates the logs bucket with logs-store only, never the
  backup bucket, sets the default retention once, and a second run sends
  nothing but reads.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(ROOT / "ansible/roles/object_store/filter_plugins"))
import object_store as fl  # noqa: E402
from stub_s3 import Stub, now_iso  # noqa: E402

REQUEST = ROOT / "ansible/roles/object_store/files/s3-request.sh"
CHECK = ROOT / "platform/backup/object-lock/check.sh"
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
SOPS, AGE_KEYGEN = BIN / "sops", BIN / "age-keygen"
PLAYBOOK = Path(sys.executable).parent / "ansible-playbook"
REGION = "hel1"
BACKUP, LOGS = "mainbushcloudsample", "mainbushcloudsamplelogs"
KEYS = {"AKBACKUPPROJECT": {"secret": 'b/ack"up+secret\\x', "project": "backup"},
        "AKCLUSTERPROJECT": {"secret": "cluster-secret", "project": "cluster"}}
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def state(lock_enabled=False, lock=None, objects=None, extra=None):
    buckets = {BACKUP: {"project": "backup", "lock_enabled": lock_enabled, "lock": lock, "objects": objects or {}}}
    buckets.update(extra or {})
    return {"region": REGION, "keys": json.loads(json.dumps(KEYS)), "buckets": buckets, "log": []}


def request(stub, args, key_id, secret=None, stdin=None):
    text = stdin if stdin is not None else f"{key_id}\n{KEYS[key_id]['secret'] if secret is None else secret}\n"
    return subprocess.run([str(REQUEST), *args], input=text, capture_output=True, text=True)


# >>> The judgements >>>
ok_list = ("<ListAllMyBucketsResult><Buckets><Bucket><Name>b</Name></Bucket><Bucket><Name>a</Name></Bucket>"
           "</Buckets></ListAllMyBucketsResult>\nHTTP 200")
check(fl.object_store_bucket_names(ok_list) == ["a", "b"], "ListBuckets: the names, sorted")
check(fl.s3_response("\nHTTP 000 curl exit 7")["status"] == 0, "no answer is status 0")
r = fl.s3_response("<Error><Code>InvalidAccessKeyId</Code><Message>m</Message></Error>\nHTTP 403")
check((r["status"], r["code"], r["message"]) == (403, "InvalidAccessKeyId", "m"), "an S3 error's status, code, message")
lk = fl.object_store_lock('<ObjectLockConfiguration xmlns="x"><ObjectLockEnabled>Enabled</ObjectLockEnabled><Rule>'
                          "<DefaultRetention><Mode>COMPLIANCE</Mode><Days>14</Days></DefaultRetention></Rule>"
                          "</ObjectLockConfiguration>\nHTTP 200")
check(lk["enabled"] and lk["mode"] == "COMPLIANCE" and lk["days"] == 14 and fl.object_store_lock_current(lk, 14)
      and not fl.object_store_lock_current(lk, 30), "Object Lock read; current only for exactly its days")
check(not fl.object_store_lock("<Error><Code>ObjectLockConfigurationNotFoundError</Code></Error>\nHTTP 404")["enabled"],
      "404 ObjectLockConfigurationNotFoundError is no lock")
check(not fl.object_store_lock_current({"enabled": True, "mode": "GOVERNANCE", "days": 14}, 14),
      "Governance is not the default retention mainbus up keeps")


def listing(*names):
    return ("<ListAllMyBucketsResult><Buckets>" + "".join(f"<Bucket><Name>{n}</Name></Bucket>" for n in names)
            + "</Buckets></ListAllMyBucketsResult>\nHTTP 200")


def problems(b, lg, lock=None, required=False):
    return fl.object_store_problems(b, lg, lock or {}, "https://e", BACKUP, LOGS, "hs", required, 14)


check(problems(listing(BACKUP), listing()) == [], "the backup key sees its bucket, the logs key nothing yet: no problem")
check(problems(listing(BACKUP), listing(LOGS)) == [], "the logs key sees its bucket: no problem")
p = problems(listing(BACKUP), listing(BACKUP, LOGS))
check(len(p) == 1 and "logs key logs-store sees the backup bucket" in p[0] and "cluster project" in p[0],
      f"a logs key that sees the backup bucket is refused {p}")
p = problems(listing(BACKUP, LOGS), listing())
check(len(p) == 1 and "backup key backup-store sees the logs bucket" in p[0], f"a logs bucket in the backup project {p}")
p = problems(listing(), listing())
check(len(p) == 1 and "does not see the backup bucket" in p[0] and "Nothing creates the backup bucket" in p[0],
      f"a missing backup bucket is refused, never created {p}")
p = problems("<Error><Code>InvalidAccessKeyId</Code></Error>\nHTTP 403", listing())
check(len(p) == 1 and "HTTP 403 InvalidAccessKeyId" in p[0] and "mainbus secret-set -e hs" in p[0],
      f"a refused key names mainbus secret-set {p}")
p = problems(listing(BACKUP), listing(), {"enabled": False, "status": 404, "code": "ObjectLockConfigurationNotFoundError"},
             required=True)
check(len(p) == 1 and "has no Object Lock" in p[0] and "cannot be added" in p[0],
      f"pre and prod: no Object Lock is refused {p}")
p = problems(listing(BACKUP), listing(), {"enabled": False, "status": 200, "code": ""}, required=True)
check(len(p) == 1 and "has no Object Lock" in p[0] and "ObjectLockEnabled is not Enabled" in p[0],
      f"pre and prod: a 200 without ObjectLockEnabled Enabled is no Object Lock {p}")
for lk, why in (({"enabled": False, "status": 403, "code": "AccessDenied", "message": "denied"}, "HTTP 403 AccessDenied"),
                ({"enabled": False, "status": 503, "code": "ServiceUnavailable"}, "HTTP 503 ServiceUnavailable"),
                ({"enabled": False, "status": 404, "code": "NoSuchBucket"}, "HTTP 404 NoSuchBucket"),
                ({"enabled": False, "status": 0, "code": "", "message": "Connection refused"},
                 "no answer: Connection refused")):
    p = problems(listing(BACKUP), listing(), lk, required=True)
    check(len(p) == 1 and why in p[0] and "refuses reading the backup bucket" in p[0]
          and "has no Object Lock" not in p[0] and "new bucket" not in p[0] and "mainbus secret-set -e hs" in p[0],
          f"pre and prod: a lock read answered {why} is a refused read, never a new bucket {p}")
_lk403 = fl.object_store_lock("<Error><Code>AccessDenied</Code><Message>denied</Message></Error>\nHTTP 403")
p = problems(listing(BACKUP), listing(), _lk403, required=True)
check(len(p) == 1 and "HTTP 403 AccessDenied, denied" in p[0] and "new bucket" not in p[0],
      f"pre and prod: a 403 on ?object-lock, through object_store_lock, is a refused read {p}")
check(problems(listing(BACKUP), listing(), {"enabled": False}, required=False) == [],
      "lab: the lock is not judged")
check(problems(listing(BACKUP), listing(), {"enabled": True, "mode": "GOVERNANCE", "days": 1}, required=True) == [],
      "pre and prod: a lock with another default retention passes the preflight (mainbus up sets it)")
# <<< The judgements <<<

# >>> The logs bucket's delete: the judgements >>>
def logs_key_problems(lg):
    return fl.object_store_logs_key_problems(lg, "https://e", BACKUP, "hs")


check(logs_key_problems(listing()) == [] and logs_key_problems(listing(LOGS)) == [],
      "logs key judgement: logs-store sees its bucket or none: no problem")
p = logs_key_problems(listing(BACKUP, LOGS))
check(len(p) == 1 and p == problems(listing(BACKUP), listing(BACKUP, LOGS)),
      f"logs key judgement: a key that sees the backup bucket is refused with the preflight's own text {p}")
_refused = "<Error><Code>InvalidAccessKeyId</Code></Error>\nHTTP 403"
p = logs_key_problems(_refused)
check(len(p) == 1 and p == problems(listing(BACKUP), _refused) and "mainbus secret-set -e hs" in p[0],
      f"logs key judgement: a refused key, the preflight's own text {p}")
check(len(logs_key_problems("\nHTTP 000 curl exit 7")) == 1, "logs key judgement: no answer is refused")


def delete_problems(provider="hcloud", stage="lab", pre=False, logs=LOGS, backup=BACKUP):
    return fl.object_store_logs_delete_problems(provider, stage, pre, logs, backup, "hs")


check(delete_problems() == [], "delete judgement: hcloud, stage lab: allowed")
p = delete_problems(stage="pre")
check(len(p) == 1 and "--logs-bucket-pre" in p[0] and "Nothing was changed" in p[0],
      f"delete judgement: stage pre needs the extra flag {p}")
check(delete_problems(stage="pre", pre=True) == [], "delete judgement: stage pre with the flag: allowed")
for st in ("prod", "", None, "Lab", "staging", "prod "):
    p = delete_problems(stage=st)
    check(len(p) == 1 and "refused on stage prod" in p[0], f"delete judgement: stage {st!r} counts as prod {p}")
    check(delete_problems(stage=st, pre=True) != [], f"delete judgement: stage {st!r} with the pre flag is still refused")
p = delete_problems(provider="libvirt")
check(len(p) == 1 and "Hetzner Cloud only" in p[0] and "Garage" in p[0], f"delete judgement: libvirt is refused {p}")
p = delete_problems(logs=BACKUP)
check(len(p) == 1 and "is backup_store.bucket" in p[0] and "ADR-0038" in p[0], f"delete judgement: equal names {p}")
check(delete_problems(logs="") != [], "delete judgement: no bucket name is refused")
for bad in ("", None, "None", " name", "name ", "ab", "Upper", "my-bucket", "a" * 64, "x.y.z"):
    p = delete_problems(backup=bad)
    check(len(p) == 1 and "backup_store.bucket" in p[0] and "not a bucket name" in p[0] and "Nothing was deleted" in p[0],
          f"delete judgement: backup bucket {bad!r} is empty or not a name, the guard has nothing to compare with {p}")
    check(delete_problems(logs=bad if bad else "x", backup=bad) != [],
          f"delete judgement: logs bucket equal to the invalid backup name {bad!r} is refused")
check(delete_problems(backup="abc") == [] and delete_problems(backup="a" * 63) == [],
      "delete judgement: a valid backup bucket name (3 to 63 lowercase letters and digits) passes")


def env_problems(env, pre=False):
    return fl.object_store_logs_env_problems(env, pre, "hs")


_ENV = {"stage": "lab", "hcloud": {}, "logs": {"bucket": LOGS}, "backup_store": {"bucket": BACKUP}}
check(env_problems(_ENV) == [], "file judgement: the file's own hcloud lab values: allowed")
check(env_problems(_ENV | {"stage": "pre"}, True) == [] and len(env_problems(_ENV | {"stage": "pre"})) == 1,
      "file judgement: pre needs the flag")
for key, val, want in (("stage", "prod", "stage prod"), ("stage", None, "stage prod")):
    p = env_problems(_ENV | {key: val}, True)
    check(len(p) == 1 and want in p[0], f"file judgement: the file's {key} {val!r} is judged {p}")
check(env_problems({k: v for k, v in _ENV.items() if k != "stage"}) != [], "file judgement: no stage in the file counts as prod")
check(env_problems({k: v for k, v in _ENV.items() if k != "hcloud"}) != [], "file judgement: no hcloud section in the file is refused")
check(env_problems(_ENV | {"libvirt": {}}) != [], "file judgement: both providers in the file is refused")
check(len(env_problems(_ENV | {"backup_store": {"bucket": ""}})) == 1
      and len(env_problems(_ENV | {"logs": {"bucket": BACKUP}, "backup_store": {"bucket": ""}})) >= 1
      and env_problems(_ENV | {"backup_store": {}}) != [] and env_problems({}) != [] and env_problems(None) != [],
      "file judgement: an empty or missing backup bucket in the file is refused, whatever else is there")
check(env_problems(_ENV | {"logs": {"bucket": BACKUP}}) != [], "file judgement: logs.bucket equal to backup_store.bucket in the file")


# The file itself, read at the point of deletion (object_store_logs_file) and the judgement of the run's variables
# against it (object_store_logs_refusals).
def file_tree(base, text=None):
    """An inventory source directory under base (a Path made by the caller), environment.yml as text."""
    d = base / "environments/hs/inventory"
    d.mkdir(parents=True, exist_ok=True)
    (d / "environment.yml").write_text(text if text is not None else yaml_dump(
        {"all": {"vars": {"mainbus_env": _ENV | {"backup_store": {"bucket": BACKUP, "endpoint": "https://e/",
                                                                  "region": "hel1"}}}}}))
    return d


def yaml_dump(doc):
    import yaml
    return yaml.safe_dump(doc)


with tempfile.TemporaryDirectory() as _d:
    _base = Path(_d)
    _inv = file_tree(_base)
    _f = fl.object_store_logs_file([str(_base / "no-such"), str(_inv)])
    check(not _f["error"] and _f["name"] == "hs" and _f["provider"] == "hcloud" and _f["stage"] == "lab"
          and _f["logs_bucket"] == LOGS and _f["backup_bucket"] == BACKUP and _f["endpoint"] == "https://e"
          and _f["region"] == "hel1" and _f["key_file"] == str(_base / "clusters/hs/secrets/monitoring/logs-store.sops.yaml"),
          f"file: read from the inventory sources, endpoint without its slash, key file in the environment repository {_f}")
    check(fl.object_store_logs_file([str(_inv)], "endpoint") == "https://e", "file: one field")
    _eff = {"provider": "hcloud", "stage": "lab", "logs_bucket": LOGS, "backup_bucket": BACKUP,
            "endpoint": "https://e", "region": "hel1", "key_file": _f["key_file"]}
    check(fl.object_store_logs_refusals([str(_inv)], _eff, False) == [], "refusals: every value as the file says: none")
    check(fl.object_store_logs_refusals([str(_inv / "environment.yml")], _eff | {"endpoint": "https://e//"}, False) == [],
          "refusals: the sources may name the file, and a trailing slash is the same endpoint")
    for key, val, word in (("provider", "libvirt", "provider"), ("stage", "prod", "stage"), ("logs_bucket", "victimbucket", "logs.bucket"),
                           ("backup_bucket", "otherbucket", "backup_store.bucket"), ("endpoint", "https://f", "endpoint"),
                           ("endpoint", "", "endpoint"), ("region", "fsn1", "region"),
                           ("key_file", "/elsewhere/backup-store.sops.yaml", "key's file")):
        p = fl.object_store_logs_refusals([str(_inv)], _eff | {key: val}, False)
        check(p and all("Nothing was" in x for x in p) and any(word in x for x in p),
              f"refusals: {key} {val!r} that is not the file's is refused {p}")
    check(fl.object_store_logs_refusals([str(_inv)], _eff | {"stage": None}, False) != [], "refusals: no effective stage is refused")
    check(fl.object_store_logs_refusals([str(_inv)], {}, False) != [], "refusals: no effective values are refused")
    for note, text in (("not YAML", "all: [unclosed"), ("no mainbus_env", "all: {vars: {}}"), ("a list", "- 1"),
                       ("mainbus_env a string", "all: {vars: {mainbus_env: lab}}"), ("an empty file", "")):
        _bad = file_tree(_base / "bad", text)
        p = fl.object_store_logs_refusals([str(_bad)], _eff, False)
        check(len(p) == 1 and "Cannot read" in p[0] or len(p) == 1 and "not a mapping" in p[0],
              f"refusals: an environment.yml that is {note} is refused with one message {p}")
    check(fl.object_store_logs_file([str(_base / "no-such")])["error"] != "" and fl.object_store_logs_file(None)["error"] != ""
          and fl.object_store_logs_file([str(_inv), str(_inv)])["error"] != "",
          "file: no environment.yml, no sources, or two of them is an error")
    _prod = file_tree(_base / "prod", yaml_dump({"all": {"vars": {"mainbus_env": _ENV | {"stage": "prod"}}}}))
    check(len(fl.object_store_logs_refusals([str(_prod)], _eff | {"stage": "prod", "backup_bucket": BACKUP, "endpoint": "",
                                                                 "region": "", "key_file": _f["key_file"]}, True)) >= 1,
          "refusals: the file at stage prod is refused, the flag for pre changes nothing")
    _pre = file_tree(_base / "pre", yaml_dump({"all": {"vars": {"mainbus_env": _ENV | {"stage": "pre", "backup_store": {
        "bucket": BACKUP, "endpoint": "https://e", "region": "hel1"}}}}}))
    _preff = _eff | {"stage": "pre", "key_file": fl.object_store_logs_file([str(_pre)], "key_file")}
    check(len(fl.object_store_logs_refusals([str(_pre)], _preff, False)) == 1 and fl.object_store_logs_refusals([str(_pre)], _preff, True) == []
          and fl.object_store_logs_refusals([str(_pre)], _preff, "yes") != [],
          "refusals: the pre flag is needed, and only the flag itself (True) is one")

check(len(delete_problems(provider="libvirt", stage="prod", logs=BACKUP)) >= 2,
      "delete judgement: every refusal is listed")

b = fl.object_store_buckets(listing(BACKUP, LOGS))
check(b == {"error": "", "names": sorted([BACKUP, LOGS])}, f"buckets: a ListAllMyBucketsResult is read {b}")
b = fl.object_store_buckets(listing())
check(b["error"] == "" and b["names"] == [] or b["names"] == [], f"buckets: a key that sees none lists none {b}")
check(not fl.object_store_buckets("<ListAllMyBucketsResult><Buckets/></ListAllMyBucketsResult>\nHTTP 200")["error"],
      "buckets: a real listing with no bucket is an empty list, no error")
for bad, why in (("<html><body>portal</body></html>\nHTTP 200", "a 200 that is a web page"),
                 ("\nHTTP 200", "a 200 with no body"), ("<ListAllMyBucketsResult>\nHTTP 200", "a 200 that does not parse"),
                 ("<ListVersionsResult/>\nHTTP 200", "a 200 of another document"),
                 ("<Error><Code>AccessDenied</Code></Error>\nHTTP 403", "an S3 error"), ("\nHTTP 000 curl exit 7", "no answer")):
    b = fl.object_store_buckets(bad)
    check(b["error"] and b["names"] == [], f"buckets: {why} is an error, never 'this key sees no bucket' {b}")


def names_problems(logs=LOGS, backup=BACKUP, env_logs=LOGS, env_backup=BACKUP):
    return fl.object_store_logs_names_problems(logs, backup, env_logs, env_backup, "hs", "environment.yml")


check(names_problems() == [], "names judgement: the file's names are the ones used: no problem")
p = names_problems(logs="victimbucket")
check(len(p) == 1 and "is not logs.bucket of environment.yml" in p[0] and "Nothing was deleted" in p[0],
      f"names judgement: another bucket than the file's logs.bucket is refused {p}")
p = names_problems(backup="otherbucket")
check(len(p) == 1 and "is not backup_store.bucket of environment.yml" in p[0], f"names judgement: another backup name {p}")
check(len(names_problems(logs=BACKUP, backup="otherbucket")) == 2, "names judgement: both overridden, both refused")
check(names_problems(logs="", env_logs="") == [], "names judgement: equal empties are the delete judgement's to refuse")

VERSIONS = ('<?xml version="1.0" encoding="UTF-8"?><ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            "<Name>b</Name><KeyMarker></KeyMarker><NextKeyMarker>k2</NextKeyMarker><NextVersionIdMarker>v2"
            "</NextVersionIdMarker><MaxKeys>2</MaxKeys><IsTruncated>true</IsTruncated>"
            "<Version><Key>a &amp; b&lt;c&gt; d</Key><VersionId>null</VersionId><IsLatest>true</IsLatest><Size>7</Size></Version>"
            "<Version><Key>k2</Key><VersionId>v1</VersionId><IsLatest>false</IsLatest><Size>5</Size></Version>"
            "<DeleteMarker><Key>k2</Key><VersionId>v2</VersionId><IsLatest>true</IsLatest></DeleteMarker>"
            "</ListVersionsResult>\nHTTP 200")
v = fl.object_store_versions(VERSIONS)
check(not v["error"] and v["truncated"] and v["key_marker"] == "k2" and v["version_marker"] == "v2"
      and v["entries"] == [{"key": "a & b<c> d", "version": "null", "size": 7, "marker": False, "latest": True},
                           {"key": "k2", "version": "v1", "size": 5, "marker": False, "latest": False},
                           {"key": "k2", "version": "v2", "size": 0, "marker": True, "latest": True}],
      f"versions: entries, delete markers, truncation and markers, with the namespace {v}")
v = fl.object_store_versions("<ListVersionsResult><Name>b</Name><IsTruncated>false</IsTruncated></ListVersionsResult>\nHTTP 200")
check(not v["error"] and v["entries"] == [] and not v["truncated"], f"versions: an empty bucket is empty, no error {v}")
for bad, why in (("<html>proxy</html>\nHTTP 200", "a 200 that is not a ListVersionsResult"),
                 ("<ListVersionsResult><Version>\nHTTP 200", "a 200 that does not parse"),
                 ("\nHTTP 200", "a 200 with no body"),
                 ("<ListBucketResult><Name>b</Name></ListBucketResult>\nHTTP 200", "a 200 of another document"),
                 ("<Error><Code>NoSuchBucket</Code><Message>m</Message></Error>\nHTTP 404", "an S3 error"),
                 ("\nHTTP 000 curl exit 28", "no answer")):
    v = fl.object_store_versions(bad)
    check(v["error"] and v["entries"] == [] and not v["truncated"], f"versions: {why} is an error, never an empty bucket {v}")
check("NoSuchBucket" in fl.object_store_versions("<Error><Code>NoSuchBucket</Code></Error>\nHTTP 404")["error"],
      "versions: the error names the S3 code")
UPLOADS = ('<ListMultipartUploadsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Bucket>b</Bucket>'
           "<NextKeyMarker>k</NextKeyMarker><NextUploadIdMarker>u2</NextUploadIdMarker><IsTruncated>true</IsTruncated>"
           "<Upload><Key>x y</Key><UploadId>u1</UploadId></Upload><Upload><Key>k</Key><UploadId>u2</UploadId></Upload>"
           "</ListMultipartUploadsResult>\nHTTP 200")
u = fl.object_store_uploads(UPLOADS)
check(not u["error"] and u["truncated"] and u["key_marker"] == "k" and u["upload_marker"] == "u2"
      and u["uploads"] == [{"key": "x y", "upload": "u1"}, {"key": "k", "upload": "u2"}], f"uploads parsed {u}")
check(fl.object_store_uploads("<html/>\nHTTP 200")["error"] and fl.object_store_uploads("\nHTTP 503")["error"],
      "uploads: a 200 of another document, or a 503, is an error")
check(not fl.object_store_uploads("<ListMultipartUploadsResult/>\nHTTP 200")["error"],
      "uploads: an empty result is empty")

ENTRIES = [{"key": "a & b<c> \"d\" é", "version": "null"}, {"key": "k", "version": "v1"}, {"key": "z", "version": ""}]
body = fl.object_store_delete_body(ENTRIES)
root = ET.fromstring(body)
objs = [(o.find("{*}Key").text, o.find("{*}VersionId").text if o.find("{*}VersionId") is not None else None)
        for o in root.findall("{*}Object")]
check(root.tag.endswith("Delete") and root.find("{*}Quiet").text == "true"
      and objs == [("a & b<c> \"d\" é", "null"), ("k", "v1"), ("z", None)]
      and "a &amp; b&lt;c&gt;" in body,
      f"delete body: quiet, keys escaped, the VersionId of each version ('null' too) {body}")
chunks = fl.object_store_delete_chunks([{"key": f"k{i}", "version": "v"} for i in range(600)])
check([len(c) for c in chunks] == [250, 250, 100], f"delete chunks: at most 250 entries {[len(c) for c in chunks]}")
big = [{"key": "x" * 900, "version": "v"} for _ in range(300)]
chunks = fl.object_store_delete_chunks(big)
check(all(len(fl.object_store_delete_body(c).encode()) <= 100000 for c in chunks) and sum(map(len, chunks)) == 300
      and len(chunks) > 2, f"delete chunks: at most 100000 bytes of body {[len(c) for c in chunks]}")
check(len(fl.object_store_delete_chunks([{"key": "y" * 120000, "version": ""}])) == 1,
      "delete chunks: one entry too big for a chunk still goes alone")
check(fl.object_store_delete_chunks([]) == [], "delete chunks: none for none")
DR = ('<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Error><Key>l</Key><VersionId>v</VersionId>'
      "<Code>AccessDenied</Code><Message>locked</Message></Error><Error><Key>m</Key><Code>InternalError</Code></Error>"
      "</DeleteResult>\nHTTP 200")
check(fl.object_store_delete_errors(DR) == [{"key": "l", "code": "AccessDenied", "message": "locked"},
                                            {"key": "m", "code": "InternalError", "message": ""}],
      "delete result: each <Error> with its key, code and message")
check(fl.object_store_delete_errors("<DeleteResult/>\nHTTP 200") == []
      and fl.object_store_delete_errors("<DeleteResult><Deleted><Key>a</Key></Deleted></DeleteResult>\nHTTP 200") == [],
      "delete result: a quiet answer, or deleted ones only, has no error")
for bad, why in (("<html/>\nHTTP 200", "a 200 of another document"), ("<DeleteResult>\nHTTP 200", "a 200 that does not parse"),
                 ("\nHTTP 200", "a 200 with no body"), ("<Error><Code>MalformedXML</Code></Error>\nHTTP 400", "an S3 error"),
                 ("\nHTTP 000 curl exit 28", "no answer")):
    e = fl.object_store_delete_errors(bad)
    check(len(e) == 1 and e[0]["code"], f"delete result: {why} is an error, never an empty result {e}")
# <<< The logs bucket's delete: the judgements <<<

# >>> s3-request.sh >>>
stub = Stub(state()).start()
p = request(stub, ["GET", stub.url + "/", REGION], "AKBACKUPPROJECT")
check(p.returncode == 0 and fl.object_store_bucket_names(p.stdout) == [BACKUP],
      f"s3-request.sh: ListBuckets signed with the key on stdin {p.stdout[-80:]} {p.stderr}")
p = request(stub, ["GET", stub.url + "/", REGION], "AKBACKUPPROJECT", secret="wrong")
check(fl.s3_response(p.stdout)["code"] == "SignatureDoesNotMatch", "s3-request.sh: a wrong secret is refused")
p = request(stub, ["GET", stub.url + "/", "fsn1"], "AKBACKUPPROJECT")
check(fl.s3_response(p.stdout)["status"] == 403, "s3-request.sh: another region is refused")
p = request(stub, ["GET", stub.url + "/", REGION], "AKBACKUPPROJECT", stdin="")
check(p.returncode == 2 and "no key on stdin" in p.stderr, "s3-request.sh: no key on stdin, no request")
check(len(stub.state["log"]) == 3, "s3-request.sh: nothing sent without a key")
p = request(stub, ["GET", "http://127.0.0.1:1/", REGION], "AKBACKUPPROJECT")
check(fl.s3_response(p.stdout)["status"] == 0 and p.returncode == 0, "s3-request.sh: no answer is HTTP 000, exit 0")
stub.stop()
# <<< s3-request.sh <<<

# >>> files/logs_bucket.py: the logs bucket's facts and delete, against the stub >>>
LOGS_SCRIPT = ROOT / "ansible/roles/object_store/files/logs_bucket.py"
CLUSTER = KEYS["AKCLUSTERPROJECT"]["secret"]
ODD_KEYS = ["a b", "c:d", "e+f", "g&h", "i%20j", "k=l", "m/n/o", "péqür", "s<t>u", "x/../y", "..", "v?w"]


def logs_state(objects=0, versions=None, uploads=None, more=None, locked=(), versioned=False, linger=0,
               faults=None, odd=True):
    objs = {f"obj/{i:04d}": {"modified": now_iso(1), "size": 10} for i in range(objects)}
    if objects and odd:
        objs.update({k: {"modified": now_iso(1), "size": 3} for k in ODD_KEYS})
    for k in locked:
        objs[k] = {"modified": now_iso(1), "size": 1, "mode": "COMPLIANCE"}
    bk = {"AKBACKUPPROJECT-object": {"modified": now_iso(1), "mode": "COMPLIANCE", "size": 99}}
    st = state(lock_enabled=True, lock={"mode": "COMPLIANCE", "days": 14}, objects=bk, extra={
        LOGS: {"project": "cluster", "lock_enabled": False, "lock": None, "objects": objs, "versioned": versioned,
               "versions": versions or [], "uploads": uploads or {}}})
    st["linger"] = linger
    st["faults"] = faults or []
    for k, v in (more or {}).items():
        st[k] = v
    return st


def logs_run(st, mode, key_id="AKCLUSTERPROJECT", secret=None, bucket=LOGS, backup=BACKUP, stdin=None, wait="2",
             interval="0.05", env_path=None):
    s = Stub(st).start()
    try:
        text = stdin if stdin is not None else f"{key_id}\n{KEYS[key_id]['secret'] if secret is None else secret}\n"
        env = dict(os.environ)
        if env_path:
            env["PATH"] = env_path + os.pathsep + env["PATH"]
        p = subprocess.run([sys.executable, str(LOGS_SCRIPT), mode, s.url, bucket, backup, REGION, "hs", wait, interval],
                           input=text, capture_output=True, text=True, env=env, timeout=120)
        out = json.loads(p.stdout.splitlines()[-1]) if p.stdout.strip() else {}
        return p, out, s.state
    finally:
        s.stop()


def writes(st):
    return [(e["method"], e["path"], e["key"]) for e in st["log"] if e["method"] not in ("GET", "HEAD")]


def backup_untouched(st):
    return sorted(st["buckets"][BACKUP]["objects"]) == ["AKBACKUPPROJECT-object"] \
        and st["buckets"][BACKUP]["objects"]["AKBACKUPPROJECT-object"]["size"] == 99


# facts: counts and bytes over several pages, odd keys, no write
p, out, st = logs_run(logs_state(objects=600, versions=[
    {"key": "obj/0007", "id": "v-old", "size": 5, "latest": False},
    {"key": "obj/0007", "id": "v-marker", "size": 0, "latest": False, "marker": True}], versioned=True,
    uploads={f"up{i:03d}": f"up/{i}" for i in range(300)}), "facts")
check(p.returncode == 0 and out.get("state") == "present" and out["objects"] == 600 + len(ODD_KEYS)
      and out["older"] == 1 and out["markers"] == 1 and out["uploads"] == 300
      and out["bytes"] == 600 * 10 + len(ODD_KEYS) * 3 + 5 and not out["problems"],
      f"logs_bucket facts: counts and bytes over pages, odd keys, versions, markers, uploads {out} {p.stderr[-200:]}")
check(not writes(st) and {e["key"] for e in st["log"]} == {"AKCLUSTERPROJECT"},
      "logs_bucket facts: no write, only the logs key")
check(sum(1 for e in st["log"] if "versions" in e["query"]) >= 3, "logs_bucket facts: the versions listing is paged")
check(CLUSTER not in p.stdout + p.stderr, "logs_bucket facts: no secret in the output")
p, out, st = logs_run(logs_state(), "facts")
check(out.get("state") == "present" and out["objects"] == 0 and out["bytes"] == 0, f"logs_bucket facts: empty bucket {out}")

# delete: everything, then verified
big = logs_state(objects=600, versions=[
    {"key": "obj/0007", "id": "v-old", "size": 5, "latest": False},
    {"key": "obj/0007", "id": "v-marker", "size": 0, "latest": False, "marker": True}], versioned=True,
    uploads={f"up{i:03d}": f"up/{i}" for i in range(260)})
p, out, st = logs_run(big, "delete")
w = writes(st)
check(p.returncode == 0 and out.get("state") == "deleted" and LOGS not in st["buckets"] and not out["problems"]
      and out["deleted"] == 600 + len(ODD_KEYS) + 2, f"logs_bucket delete: 600 objects, versions, markers and uploads -> deleted {out} {p.stderr[-200:]}")
check(w and all(path.startswith(f"/{LOGS}") and key == "AKCLUSTERPROJECT" for _, path, key in w)
      and {m for m, *_ in w} == {"POST", "DELETE"} and w[-1] == ("DELETE", f"/{LOGS}", "AKCLUSTERPROJECT"),
      f"logs_bucket delete: only POST and DELETE on the logs bucket, with the logs key, the bucket last {w[-3:]}")
check(backup_untouched(st) and BACKUP in st["buckets"] and not [e for e in st["log"] if e["method"] == "PUT"],
      "logs_bucket delete: the backup bucket and its objects untouched, no bucket created")
check(sum(1 for e in st["log"] if e["method"] == "POST") >= 3 and all(
    e["status"] == 200 for e in st["log"] if e["method"] == "POST"), "logs_bucket delete: 250 entries at most per DeleteObjects")
check(CLUSTER not in p.stdout + p.stderr, "logs_bucket delete: no secret in the output")
p, out, st2 = logs_run(st, "delete")
check(out.get("state") == "absent" and not writes({"log": st2["log"][len(st["log"]):]}),
      f"logs_bucket delete again: absent, GET and HEAD only {out}")
p, out, st2 = logs_run(logs_state(), "facts")
check(out.get("state") == "present", "logs_bucket: an empty bucket is present until deleted")
p, out, st = logs_run(logs_state(), "delete")
check(out.get("state") == "deleted" and out["deleted"] == 0 and writes(st) == [("DELETE", f"/{LOGS}", "AKCLUSTERPROJECT")],
      f"logs_bucket delete: an empty bucket costs one DELETE {out} {writes(st)}")

# eventual consistency: the listing still shows the bucket for 4 listings
p, out, st = logs_run(logs_state(objects=3, linger=4), "delete", wait="5")
check(out.get("state") == "deleted" and LOGS not in st["buckets"]
      and sum(1 for e in st["log"] if e["method"] == "GET" and e["path"] == "/") >= 4 + 3,
      f"logs_bucket delete: a bucket listed for 4 listings after its delete is waited out {out}")
p, out, st = logs_run(logs_state(objects=1, linger=1000), "delete", wait="0.5")
check(out.get("state") == "failed" and "after 0.5 s it is still there (listed: yes, HEAD: HTTP 404)" in out["problems"][0],
      f"logs_bucket delete: still listed after the wait is a failure, not a success {out}")
p, out, st = logs_run(logs_state(objects=1, more={"linger_head": 1000}), "delete", wait="0.5")
check(out.get("state") == "failed" and "HEAD: HTTP 200" in out["problems"][0],
      f"logs_bucket delete: HEAD still answering 200 is a failure {out}")

# a 204 that removes nothing
p, out, st = logs_run(logs_state(objects=2, faults=[["DELETE", f"/{LOGS}?", "lie", 100]]), "delete", wait="0.5")
check(out.get("state") == "failed" and LOGS in st["buckets"], f"logs_bucket delete: a lying 204 is a failure {out}")

# an unfinished upload whose key has a dot segment: curl would collapse its path (--path-as-is cannot go
# with --aws-sigv4), so it is reported, never aborted at another path
p, out, st = logs_run(logs_state(objects=1, uploads={"u1": f"x/../{BACKUP}/y"}), "delete")
check(out.get("state") == "failed" and "dot segment" in out["problems"][0] and LOGS in st["buckets"]
      and not any(".." in e["path"] for e in st["log"]) and not writes(st),
      f"logs_bucket delete: an upload key with a dot segment is reported, nothing is sent for it {out}")

# retries
p, out, st = logs_run(logs_state(objects=2, faults=[["POST", "delete", 503, 2], ["GET", "versions", 503, 2]]), "delete")
check(out.get("state") == "deleted" and sum(1 for e in st["log"] if e["status"] == 503) == 4,
      f"logs_bucket delete: 503 twice on a request is retried {out}")
p, out, st = logs_run(logs_state(objects=2, faults=[["GET", "versions", 503, 100]]), "delete")
check(out.get("state") == "failed" and "503" in out["problems"][0] and LOGS in st["buckets"],
      f"logs_bucket delete: a store that stays down is a failure, nothing deleted {out}")

# BucketNotEmpty: an upload appears between the emptying and the delete
s_state = logs_state(objects=2)
# an upload that starts between the emptying and the delete (the stub's "appear")
s_state["appear"] = {"bucket": LOGS, "id": "late1", "key": "late/key"}
p, out, st = logs_run(s_state, "delete")
check(out.get("state") == "deleted" and sum(1 for e in st["log"] if e["method"] == "DELETE" and e["path"] == f"/{LOGS}"
                                           and e["status"] == 409) == 1,
      f"logs_bucket delete: BucketNotEmpty once sends it back to the uploads, then the bucket goes {out}")

# Object Lock: never bypassed
p, out, st = logs_run(logs_state(objects=3, locked=("locked/one",)), "delete")
check(out.get("state") == "failed" and "AccessDenied" in out["problems"][0] and "locked/one" in out["problems"][0]
      and LOGS in st["buckets"] and "locked/one" in st["buckets"][LOGS]["objects"]
      and not any(e["method"] == "DELETE" and e["path"] == f"/{LOGS}" for e in st["log"]),
      f"logs_bucket delete: a locked object is reported, the bucket stays, no bucket delete is sent {out}")

# the refusals
inside = logs_state(objects=2)
inside["buckets"][BACKUP]["project"] = "cluster"
p, out, st = logs_run(inside, "delete")
check(out.get("state") == "refused" and "sees the backup bucket" in out["problems"][0]
      and [(e["method"], e["path"]) for e in st["log"]] == [("GET", "/")] and backup_untouched(st) and LOGS in st["buckets"],
      f"logs_bucket delete: a logs key that sees the backup bucket is refused after one GET / {out}")
inside["log"] = []
p, out, st = logs_run(inside, "facts")
check(out.get("state") == "refused" and len(st["log"]) == 1, "logs_bucket facts: the same refusal")
p, out, st = logs_run(logs_state(objects=2), "delete", bucket=BACKUP)
check(out.get("state") == "refused" and "is backup_store.bucket" in out["problems"][0] and st["log"] == [],
      f"logs_bucket delete: logs bucket equal to the backup bucket is refused, no request at all {out}")
for bad in ("", "None", " name", "Upper", "ab"):
    for mode in ("delete", "facts"):
        p, out, st = logs_run(logs_state(objects=2), mode, backup=bad)
        check(out.get("state") == "refused" and "backup_store.bucket" in out["problems"][0] and st["log"] == [],
              f"logs_bucket {mode}: backup bucket {bad!r} is empty or not a name: refused, no request at all {out}")
_bk = logs_state(objects=2)
_bk["buckets"][BACKUP]["project"] = "cluster"
p, out, st = logs_run(_bk, "delete", bucket=BACKUP, backup="")
check(out.get("state") == "refused" and st["log"] == [] and backup_untouched(st) and BACKUP in st["buckets"],
      f"logs_bucket delete: the backup bucket as the logs bucket with an empty backup name is refused, never deleted {out}")
for wait in ("nan", "inf", "-inf"):
    p, out, st = logs_run(logs_state(objects=2), "delete", wait=wait)
    check(p.returncode == 2 and st["log"] == [], f"logs_bucket: WAIT {wait} is not a finite number of seconds, exit 2, no request")
    p, out, st = logs_run(logs_state(objects=2), "delete", interval=wait)
    check(p.returncode == 2 and st["log"] == [], f"logs_bucket: INTERVAL {wait} is not a finite number of seconds, exit 2, no request")
p, out, st = logs_run(logs_state(objects=2), "delete", bucket="mainbus-someone-elses")
check(out.get("state") == "absent" and not writes(st), f"logs_bucket delete: a name nobody has is absent {out}")
other = logs_state(objects=2)
other["buckets"]["foreign-bucket"] = {"project": "someone", "lock_enabled": False, "lock": None, "objects": {"x": {}}}
p, out, st = logs_run(other, "delete", bucket="foreign-bucket")
check(out.get("state") == "refused" and "not logs-store's (HTTP 403)" in out["problems"][0] and not writes(st)
      and "x" in st["buckets"]["foreign-bucket"]["objects"],
      f"logs_bucket delete: a bucket of another project is refused, never absent {out}")
p, out, st = logs_run(logs_state(objects=2), "delete", secret="not-the-secret")
check(out.get("state") == "refused" and "refuses the logs key logs-store" in out["problems"][0] and not writes(st),
      f"logs_bucket delete: a wrong secret is refused {out}")
p, out, st = logs_run(logs_state(objects=2), "delete", stdin="")
check(p.returncode == 2 and "no key on stdin" in p.stderr and st["log"] == [], "logs_bucket: no key on stdin, exit 2, no request")
p, out, st = logs_run(logs_state(), "frobnicate")
check(p.returncode == 2 and st["log"] == [], "logs_bucket: wrong arguments, exit 2")
p, out, st = logs_run(logs_state(), "delete", bucket="../x")
check(p.returncode == 2 and st["log"] == [], "logs_bucket: a bucket name that is not a name, exit 2")

# A 200 to GET / that is not a ListAllMyBucketsResult (a wrong endpoint, a proxy, a portal) is no evidence that the
# key sees no bucket: the backup guard has nothing to look at, and HEAD 404 must not read as absent.
for fault, why in (("html", "a web page"), ("empty", "an empty body")):
    p, out, st = logs_run(logs_state(objects=2, faults=[["GET", "/?", fault, 100]]), "delete", bucket="mainbus-someone-elses")
    check(out.get("state") == "failed" and "did not list logs-store's buckets" in out["problems"][0] and not writes(st)
          and LOGS in st["buckets"] and backup_untouched(st), f"logs_bucket delete: ListBuckets answered 200 with {why} is a failure, not absent {out}")
    p, out, st = logs_run(logs_state(objects=2, faults=[["GET", "/?", fault, 100]]), "facts", bucket="mainbus-someone-elses")
    check(out.get("state") == "failed" and "did not list" in out["problems"][0], f"logs_bucket facts: ListBuckets answered 200 with {why} is a failure {out}")
    # the final verification: the bucket is gone, but the listing that must prove it is not a listing
    p, out, st = logs_run(logs_state(objects=2, faults=[["GET", "/?", fault, 1000, 1]]), "delete", wait="0.5")
    check(out.get("state") == "failed" and "ListBuckets" in out["problems"][0] and "still there" in out["problems"][0],
          f"logs_bucket delete: a final ListBuckets with {why} is never a pass {out}")

# a delete that stops midway never says that nothing was deleted
p, out, st = logs_run(logs_state(objects=2, faults=[["POST", "delete", 503, 100]]), "delete")
check(out.get("state") == "failed" and "partly emptied" in " ".join(out["problems"]) and "Run the command again" in " ".join(out["problems"])
      and "Nothing was deleted" not in " ".join(out["problems"]), f"logs_bucket delete: a failure midway says it may be partly emptied {out}")
p, out, st = logs_run(logs_state(objects=2, faults=[["GET", "versions", 503, 100]]), "delete")
check(out.get("state") == "failed" and "partly emptied" in " ".join(out["problems"]),
      f"logs_bucket delete: a failed listing in the emptying says it may be partly emptied {out}")
p, out, st = logs_run(logs_state(objects=1, uploads={"u1": "x/../y"}), "delete")
check(out.get("state") == "failed" and "partly emptied" in out["problems"][0] and "Nothing was deleted" not in out["problems"][0],
      f"logs_bucket delete: the dot segment refusal does not say nothing was deleted {out}")
p, out, st = logs_run(logs_state(objects=2, faults=[["GET", "versions", 503, 100]]), "facts")
check(out.get("state") == "failed" and "partly emptied" not in " ".join(out["problems"]),
      f"logs_bucket facts: a failure in the facts never says anything was emptied {out}")

# the secret is never an argument: every process in the chain, seen by a curl in front of the real one
_shim = Path(tempfile.mkdtemp(prefix="mainbus-curl-shim-"))
_seen = _shim / "cmdlines"
(_shim / "curl").write_text("#!/bin/sh\n"
                            f"pid=$$; while [ \"$pid\" -gt 1 ]; do tr '\\0' ' ' < /proc/$pid/cmdline >> {_seen}; echo >> {_seen}; "
                            "pid=$(awk '{print $4}' /proc/$pid/stat); done\n"
                            f"exec $(PATH=${{PATH#{_shim}:}} command -v curl) \"$@\"\n")
(_shim / "curl").chmod(0o755)
try:
    p, out, st = logs_run(logs_state(objects=2), "delete", env_path=str(_shim))
    chain = _seen.read_text() if _seen.is_file() else ""
    check(out.get("state") == "deleted" and "logs_bucket.py" in chain and "s3-request.sh" in chain
          and CLUSTER not in chain and "AKCLUSTERPROJECT" not in chain,
          f"logs_bucket: the key is on no command line of the chain (python, s3-request.sh, curl): {len(chain.splitlines())} lines")
finally:
    shutil.rmtree(_shim, ignore_errors=True)
# <<< files/logs_bucket.py <<<


# >>> The CronJob's check.sh >>>
def run_check(st):
    s = Stub(st).start()
    try:
        env = {"PATH": os.environ["PATH"], "ENDPOINT": s.url, "BUCKET": BACKUP, "REGION": REGION, "MIN_RETENTION": "14d",
               "ACCESS_KEY_ID": "AKBACKUPPROJECT", "SECRET_ACCESS_KEY": KEYS["AKBACKUPPROJECT"]["secret"]}
        p = subprocess.run(["sh", str(CHECK)], env=env, capture_output=True, text=True, timeout=60)
        return p, [e["method"] for e in s.state["log"]]
    finally:
        s.stop()


locked = {"mode": "COMPLIANCE", "days": 14}
recent = {"x/newest": {"modified": now_iso(1), "mode": "COMPLIANCE"}, "a/older": {"modified": now_iso(30)}}
p, methods = run_check(state(True, locked, recent))
check(p.returncode == 0 and "OK: x/newest" in p.stdout and methods == ["GET", "GET", "HEAD"],
      f"check.sh: Compliance 14 days and a recent locked object pass, read only {methods} {p.stdout[-200:]}")
p, _ = run_check(state(True, {"mode": "COMPLIANCE", "days": 30}, {}))
check(p.returncode == 0 and "SKIP: no object" in p.stdout, f"check.sh: more days and no object pass {p.stdout[-120:]}")
p, _ = run_check(state(True, locked, {"old": {"modified": now_iso(72)}}))
check(p.returncode == 0 and "older than two days" in p.stdout, "check.sh: an old object is not judged")
for st, why, want in ((state(False), "no lock", "no Object Lock configuration"),
                      (state(True, {"mode": "GOVERNANCE", "days": 14}), "Governance", "not COMPLIANCE"),
                      (state(True, {"mode": "COMPLIANCE", "days": 7}), "7 days", "fewer than 14"),
                      (state(True, None), "a lock without a default retention", "not COMPLIANCE"),
                      (state(True, locked, {"new": {"modified": now_iso(1)}}), "a recent unlocked object",
                       "is not locked in COMPLIANCE mode")):
    p, _ = run_check(st)
    check(p.returncode == 1 and want in p.stdout, f"check.sh: {why} fails ({want}) {p.stdout[-160:]}")
check("--user" not in CHECK.read_text(), "check.sh: the key goes to curl through its config on a pipe, never --user")
# <<< The CronJob's check.sh <<<


# >>> The role >>>
if not (SOPS.is_file() and AGE_KEYGEN.is_file() and PLAYBOOK.is_file()):
    SKIPPED = (f"the role's runs: no pinned sops and age-keygen in {BIN} (mainbus tools), or no ansible-playbook "
               f"at {PLAYBOOK}")
    print("skip " + SKIPPED)
else:
    SKIPPED = ""
    tmp = Path(tempfile.mkdtemp(prefix="mainbus-object-store-test-"))
    try:
        age_key = tmp / "age.key"
        subprocess.run([str(AGE_KEYGEN), "-o", str(age_key)], check=True, capture_output=True)
        recipient = subprocess.run([str(AGE_KEYGEN), "-y", str(age_key)], check=True, capture_output=True,
                                   text=True).stdout.strip()

        def key_file(name, ns, key_id, secret=None):
            tag = f"{name}-{key_id}-{'wrong' if secret else 'right'}"
            plain = tmp / f"{tag}.yaml"
            plain.write_text(json.dumps({"apiVersion": "v1", "kind": "Secret",
                                         "metadata": {"name": name, "namespace": ns},
                                         "stringData": {"access-key-id": key_id,
                                                        "secret-access-key": secret or KEYS[key_id]["secret"]}}))
            out = tmp / f"{tag}.sops.yaml"
            enc = subprocess.run([str(SOPS), "encrypt", "--age", recipient, "--input-type", "yaml",
                                  "--output-type", "yaml", str(plain)], check=True, capture_output=True, text=True)
            out.write_text(enc.stdout)
            plain.unlink()
            return out

        backup_key = key_file("backup-store", "mainbus-backup", "AKBACKUPPROJECT")
        logs_key = key_file("logs-store", "mainbus-monitoring", "AKCLUSTERPROJECT")
        logs_as_backup = key_file("logs-store", "mainbus-monitoring", "AKBACKUPPROJECT")
        wrong = key_file("logs-store", "mainbus-monitoring", "AKCLUSTERPROJECT", "not-the-secret")

        _tree_n = [0]

        def make_tree(endpoint, changes=None, logs=logs_key, backup=backup_key, own_vars=None):
            """A tree as an environment repository lays it out, for one run: environments/hcloud-sample/inventory
            is a copy of the hcloud sample's whose environment.yml has the file's own values changed
            ({'stage': 'prod', 'backup_bucket': '""'}) and the stub's URL as backup_store.endpoint, and
            clusters/hcloud-sample/secrets holds the two keys where the role looks for them. The file, not a
            variable, is what the delete reads. own_vars is the text of a group_vars/all.yml in the
            environment's own inventory directory. Returns the inventory directory."""
            _tree_n[0] += 1
            root = tmp / f"tree-{_tree_n[0]}"
            inv = root / "environments/hcloud-sample/inventory"
            shutil.copytree(ROOT / "examples/environments/hcloud-sample/inventory", inv)
            sec = root / "clusters/hcloud-sample/secrets"
            for sub, src, name in (("backup", backup, "backup-store"), ("monitoring", logs, "logs-store")):
                (sec / sub).mkdir(parents=True)
                shutil.copy(src, sec / sub / f"{name}.sops.yaml")
            f = inv / "environment.yml"
            text = f.read_text()
            changes = dict(changes or {})
            changes["endpoint"] = endpoint
            for key, line_old, line_new in (("stage", "      stage: lab\n", "      stage: {}\n"),
                                            ("backup_bucket", f"        bucket: {BACKUP}\n", "        bucket: {}\n"),
                                            ("logs_bucket", f"        bucket: {LOGS}\n", "        bucket: {}\n"),
                                            ("endpoint", "        endpoint: https://hel1.your-objectstorage.com\n",
                                             "        endpoint: {}\n")):
                if key in changes:
                    check(text.count(line_old) == 1, f"make_tree: {key} line found once in the sample")
                    text = text.replace(line_old, line_new.format(changes[key]))
            f.write_text(text)
            if own_vars:
                (inv / "group_vars").mkdir(exist_ok=True)
                (inv / "group_vars" / "all.yml").write_text(own_vars)
            return inv

        def env_of(inv):
            """The environment file's mainbus_env, as a plain mapping."""
            import yaml
            return yaml.safe_load((inv / "environment.yml").read_text())["all"]["vars"]["mainbus_env"]

        def role(st, tasks, required=False, backup=backup_key, logs=logs_key, stage=None, more=None, verbose=None,
                 inventory=None, changes=None, own_vars=None, endpoint=None):
            # required None: no override, so group_vars' mainbus_backup_object_lock_required
            # decides from mainbus_provider (hcloud) and the stage.
            st["log"] = []
            s = Stub(st).start()
            result = tmp / "result.json"
            result.unlink(missing_ok=True)
            tree = make_tree(endpoint or s.url, changes, logs, backup, own_vars(s.url) if callable(own_vars) else own_vars)
            extra = {"object_store_tasks": tasks, "object_store_result": str(result),
                     "mainbus_age_key": str(age_key), "mainbus_bin_dir": str(BIN)}
            if required is not None:
                extra["object_store_lock_required"] = required
            if stage is not None:
                extra["mainbus_stage"] = stage
            extra.update(more(tree, s) if callable(more) else (more or {}))
            try:
                p = subprocess.run([str(PLAYBOOK), "-i", str(ROOT / "ansible/inventory"), "-i", str(tree)]
                                   + (["-i", str(inventory(s.url) if callable(inventory) else inventory)] if inventory else [])
                                   + [str(ROOT / "tests/object_store/run.yml"), "-e", json.dumps(extra)]
                                   + ([verbose] if verbose else []),
                                   cwd=ROOT, capture_output=True, text=True, timeout=300)
                out = json.loads(result.read_text()) if result.is_file() else {}
                return p, out, [(e["method"], e["path"], e["query"], e["key"]) for e in s.state["log"]], s.state
            finally:
                s.stop()

        def tail(p):
            return (p.stdout + p.stderr)[-600:]

        p, out, log, _ = role(state(), "check")
        check(p.returncode == 0 and out.get("problems") == [] and all(m == "GET" for m, *_ in log)
              and {k for *_, k in log} == {"AKBACKUPPROJECT", "AKCLUSTERPROJECT"},
              f"role check: each key lists its buckets, GETs only, no problem {out} {tail(p)}")
        for secret_text in (KEYS["AKBACKUPPROJECT"]["secret"], KEYS["AKCLUSTERPROJECT"]["secret"]):
            check(secret_text not in p.stdout + p.stderr, "role check: no secret in the run's output")
        p, out, _, _ = role(state(), "check", logs=logs_as_backup)
        check(p.returncode == 0 and len(out.get("problems", [])) == 1
              and "sees the backup bucket" in out["problems"][0],
              f"role check: logs-store with the backup project's key is refused {out.get('problems')}")
        _misplaced = {LOGS: {"project": "backup", "lock_enabled": False, "lock": None, "objects": {}}}
        p, out, _, _ = role(state(extra=_misplaced), "check")
        check(p.returncode == 0 and any("sees the logs bucket" in x for x in out.get("problems", [])),
              f"role check: a logs bucket in the backup project is refused {out.get('problems')}")
        p, out, _, _ = role(state(extra=_misplaced), "check", logs=wrong)
        check(any("HTTP 403 SignatureDoesNotMatch" in x for x in out.get("problems", [])),
              f"role check: a wrong secret is refused {out.get('problems')}")
        st = state()
        del st["buckets"][BACKUP]
        p, out, _, _ = role(st, "check")
        check(any("does not see the backup bucket" in x for x in out.get("problems", [])),
              f"role check: a missing backup bucket is refused {out.get('problems')}")
        _garbage = tmp / "garbage.sops.yaml"
        _garbage.write_text("not: sops\n")
        p, out, log, _ = role(state(), "check", logs=_garbage)
        check(p.returncode == 0 and len(out.get("problems", [])) == 1 and "Cannot read" in out["problems"][0]
              and "logs-store.sops.yaml" in out["problems"][0] and not log,
              f"role check: a key that does not decrypt is named, and nothing is sent {out.get('problems')} {log}")
        p, out, log, _ = role(state(), "check", required=True)
        check(any("has no Object Lock" in x for x in out.get("problems", []))
              and ("GET", f"/{BACKUP}", "object-lock", "AKBACKUPPROJECT") in log,
              f"role check, pre and prod: a backup bucket without Object Lock is refused {out.get('problems')}")
        p, out, log, _ = role(state(), "check", required=False)
        check(not [e for e in log if e[2] == "object-lock"], "role check, lab: the lock is never read")

        # The stage decides, through group_vars (mainbus_backup_object_lock_required), with no override.
        for stage in ("pre", "prod"):
            p, out, log, _ = role(state(), "check", required=None, stage=stage)
            check(p.returncode == 0 and out.get("lock_required") is True
                  and ("GET", f"/{BACKUP}", "object-lock", "AKBACKUPPROJECT") in log
                  and any("has no Object Lock" in x for x in out.get("problems", [])),
                  f"role check, hcloud stage {stage} from group_vars: the lock is required, read, a bucket"
                  f" without it refused {out} {tail(p)}")
            st = state(lock_enabled=True)
            p, out, log, st = role(st, "main", required=None, stage=stage)
            check(p.returncode == 0 and ("PUT", f"/{BACKUP}", "object-lock", "AKBACKUPPROJECT") in log
                  and st["buckets"][BACKUP]["lock"] == {"mode": "COMPLIANCE", "days": 14},
                  f"role main, hcloud stage {stage} from group_vars: sets Compliance 14 days {tail(p)}")
        for stage in ("lab", None):
            p, out, log, _ = role(state(), "check", required=None, stage=stage)
            check(p.returncode == 0 and out.get("lock_required") is False and out.get("problems") == []
                  and not [e for e in log if e[2] == "object-lock"],
                  f"role check, hcloud stage {stage or 'lab (the sample)'} from group_vars: the lock is not"
                  f" required, never read {out} {tail(p)}")
            st = state()
            p, out, log, st = role(st, "main", required=None, stage=stage)
            check(p.returncode == 0 and not [e for e in log if e[2] == "object-lock"],
                  f"role main, hcloud stage {stage or 'lab (the sample)'} from group_vars: no Object Lock"
                  f" write {tail(p)}")

        # mainbus up: the logs bucket, created once with logs-store; never the backup bucket.
        st = state()
        p, out, log, st = role(st, "main")
        writes = [e for e in log if e[0] != "GET"]
        check(p.returncode == 0 and writes == [("PUT", f"/{LOGS}", "", "AKCLUSTERPROJECT")]
              and st["buckets"][LOGS]["project"] == "cluster",
              f"role main: creates the logs bucket with logs-store in the cluster project, nothing else {writes} {tail(p)}")
        p, out, log, st = role(st, "main")
        check(p.returncode == 0 and not [e for e in log if e[0] != "GET"], f"role main again: reads only {log} {tail(p)}")
        st = state()
        del st["buckets"][BACKUP]
        p, out, log, _ = role(st, "main")
        check(p.returncode != 0 and "does not see the backup bucket" in p.stdout
              and not [e for e in log if e[0] != "GET"],
              f"role main: refuses without the backup bucket and creates nothing {tail(p)}")
        p, out, log, _ = role(state(), "main", logs=logs_as_backup)
        check(p.returncode != 0 and not [e for e in log if e[0] != "GET"],
              "role main: refuses a logs key of the backup project before any write")
        # mainbus purge --logs-bucket: the facts, and the delete, with logs-store only.
        def lb_state(objects=3, **kw):
            return logs_state(objects=objects, **kw)

        _secrets = (KEYS["AKBACKUPPROJECT"]["secret"], KEYS["AKCLUSTERPROJECT"]["secret"])
        # What hcloud_teardown hands the delete: the typed code, the purge and the logs bucket's flags, and its
        # own listing of the project's servers, registered and empty. No variable chooses the mode: the task
        # file does (logs_bucket_facts, logs_bucket_delete).
        _evidence = {"mainbus_purge": True, "mainbus_purge_logs_bucket": True,
                     "hcloud_teardown_server_info": {"hcloud_server_info": []}}
        _delete = _evidence | {"mainbus_down_confirmed": True}
        _facts = {}
        p, out, log, st = role(lb_state(uploads={"u1": "up/1"}), "logs_bucket_facts", more=_facts)
        check(p.returncode == 0 and out["logs"]["state"] == "present" and out["logs"]["objects"] == 3 + len(ODD_KEYS)
              and out["logs"]["uploads"] == 1 and all(m in ("GET", "HEAD") for m, *_ in log)
              and {k for *_, k in log} == {"AKCLUSTERPROJECT"} and LOGS in st["buckets"]
              and f"The logs bucket {LOGS} at " in p.stdout and "unfinished" in p.stdout and "It will be emptied" in p.stdout,
              f"role logs_bucket, facts: reads only, with logs-store only, says name, objects and size {out} {tail(p)}")
        check(not any(sec in p.stdout + p.stderr for sec in _secrets), "role logs_bucket, facts: no secret in the output")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"mainbus_down_confirmed": False})
        check(p.returncode != 0 and "asks for a typed code" in p.stdout and not log and LOGS in st["buckets"],
              f"role logs_bucket, delete without the typed code: nothing is sent {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_evidence)
        check(p.returncode != 0 and not log and LOGS in st["buckets"],
              "role logs_bucket, delete without mainbus_down_confirmed at all: nothing is sent")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete)
        w = [e for e in log if e[0] not in ("GET", "HEAD")]
        check(p.returncode == 0 and out["logs"]["state"] == "deleted" and LOGS not in st["buckets"] and w
              and all(path.startswith(f"/{LOGS}") and k == "AKCLUSTERPROJECT" for _, path, _, k in w)
              and backup_untouched(st) and f"The logs bucket {LOGS} is deleted" in p.stdout,
              f"role logs_bucket, delete: the bucket is deleted with logs-store, the backup bucket untouched {out} {tail(p)}")
        check(not any(sec in p.stdout + p.stderr for sec in _secrets), "role logs_bucket, delete: no secret in the output")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete)
        p, out, log, st = role(st, "logs_bucket_delete", more=_delete)
        check(p.returncode == 0 and out["logs"]["state"] == "absent" and "nothing to delete there" in p.stdout,
              f"role logs_bucket, delete again: absent is success {out}")
        _gb = tmp / "garbage-backup.sops.yaml"
        _gb.write_text("not: sops\n")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, backup=_gb)
        check(p.returncode == 0 and out["logs"]["state"] == "deleted" and not any(k == "AKBACKUPPROJECT" for *_, k in log),
              f"role logs_bucket, delete: a backup key file that does not decrypt changes nothing, backup-store is never read {tail(p)}")
        for stage, flag, want in (("prod", False, False), ("prod", True, False), ("pre", False, False), ("pre", True, True),
                                  ("lab", False, True), ("staging", True, False)):
            p, out, log, st = role(lb_state(), "logs_bucket_delete",
                                   more=_delete | ({"mainbus_purge_logs_bucket_pre": True} if flag else {}),
                                   changes={"stage": stage} if stage != "lab" else None)
            check((p.returncode == 0) == want and (want or (not log and LOGS in st["buckets"]))
                  and (not want or LOGS not in st["buckets"]),
                  f"role logs_bucket, delete on stage {stage} {'with' if flag else 'without'} the pre flag: "
                  f"{'allowed' if want else 'refused, nothing is sent'} {tail(p) if p.returncode else ''}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, logs=wrong)
        check(p.returncode != 0 and "refuses the logs key logs-store" in p.stdout and not [e for e in log if e[0] != "GET"]
              and LOGS in st["buckets"], f"role logs_bucket, delete: a wrong secret is refused, nothing deleted {tail(p)}")
        _unreadable = tmp / "garbage-logs.sops.yaml"
        _unreadable.write_text("not: sops\n")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, logs=_unreadable)
        check(p.returncode != 0 and "Cannot read" in p.stdout and not log and "deleted with this key only" in p.stdout,
              f"role logs_bucket, delete: a logs key that does not decrypt, nothing sent {tail(p)}")
        _same = lb_state()
        p, out, log, st = role(_same, "logs_bucket_delete", more=_delete | {"object_store_logs_bucket": BACKUP})
        check(p.returncode != 0 and "backup bucket is never deleted" in p.stdout and not log and backup_untouched(st),
              f"role logs_bucket, delete: logs.bucket equal to the backup bucket, refused before any decryption {tail(p)}")
        # Nothing ties a bucket name to a variable but the environment file: an extra var or an inventory variable
        # overrides a role default, and must never choose what is deleted.
        _victim = lb_state()
        _victim["buckets"]["victimbucket"] = {"project": "cluster", "lock_enabled": False, "lock": None,
                                              "objects": {"precious": {"modified": "x", "size": 9}}}
        p, out, log, st = role(_victim, "logs_bucket_delete", more=_delete | {"object_store_logs_bucket": "victimbucket"})
        check(p.returncode != 0 and "is not logs.bucket of" in p.stdout and not log and "precious" in st["buckets"]["victimbucket"]["objects"]
              and LOGS in st["buckets"], f"role logs_bucket, delete: another bucket of the project, named by an extra var, is refused, nothing sent {tail(p)}")
        _backup_inside = lb_state()
        _backup_inside["buckets"][BACKUP]["project"] = "cluster"
        p, out, log, st = role(_backup_inside, "logs_bucket_delete",
                               more=_delete | {"object_store_logs_bucket": BACKUP, "object_store_backup_bucket": "otherbucket"})
        check(p.returncode != 0 and "is not logs.bucket of" in p.stdout and "is not backup_store.bucket of" in p.stdout and not log
              and backup_untouched(st) and BACKUP in st["buckets"],
              f"role logs_bucket, delete: the backup bucket named as the logs bucket with the backup name overridden too is refused {tail(p)}")
        p, out, log, st = role(_victim, "logs_bucket_delete", more=_delete | {"object_store_backup_bucket": "otherbucket"})
        check(p.returncode != 0 and "is not backup_store.bucket of" in p.stdout and not log and LOGS in st["buckets"],
              f"role logs_bucket, delete: an overridden backup name alone is refused {tail(p)}")
        for pb, note in (("object_store_logs_bucket: victimbucket", "the logs bucket"),
                         (f"object_store_logs_bucket: {BACKUP}\nobject_store_backup_bucket: otherbucket", "both names")):
            _inv = tmp / "inv-override"
            shutil.rmtree(_inv, ignore_errors=True)
            (_inv / "group_vars").mkdir(parents=True)
            (_inv / "hosts").write_text("localhost ansible_connection=local\n")
            (_inv / "group_vars" / "all.yml").write_text(pb + "\n")
            _st = _victim if "victim" in pb else _backup_inside
            p, out, log, st = role(_st, "logs_bucket_delete", more=_delete, inventory=_inv)
            check(p.returncode != 0 and "is not logs.bucket of" in p.stdout and not log and "precious" in st["buckets"].get("victimbucket", {"objects": {"precious": 1}})["objects"]
                  and backup_untouched(st), f"role logs_bucket, delete: an inventory variable overriding {note} is refused, nothing sent {tail(p)}")
        # Nothing but the environment file decides what is deleted, and the file is read at the point of deletion:
        # mainbus_env is an ordinary variable (all.vars of environment.yml), so group_vars beside that inventory,
        # another inventory source or an extra var replace it, and every name, the stage and the provider derived
        # from it move together. Each of these must be refused with nothing sent.
        def refused_untouched(st, p, log, note):
            ok = (p.returncode != 0 and not log and LOGS in st["buckets"] and backup_untouched(st)
                  and BACKUP in st["buckets"]
                  and ("precious" in st["buckets"]["victimbucket"]["objects"] if "victimbucket" in st["buckets"] else True))
            check(ok, f"role logs_bucket, delete: {note}: refused, nothing sent {tail(p)}")

        def with_victim():
            v = lb_state()
            v["buckets"]["victimbucket"] = {"project": "cluster", "lock_enabled": False, "lock": None,
                                            "objects": {"precious": {"modified": "x", "size": 9}}}
            return v

        def env_override(url, **sections):
            """The file's mainbus_env (with the stub's url as the store) with sections replaced: what an override
            of mainbus_env would hold, in every way the same environment but the one value it changes."""
            import copy
            e = copy.deepcopy(_base_env)
            e["backup_store"]["endpoint"] = url
            for k, v in sections.items():
                e[k] = e.get(k, {}) | v if isinstance(v, dict) else v
            return e

        _base_env = env_of(make_tree("http://127.0.0.1:1"))
        _group_vars = lambda **sections: (lambda url: "mainbus_env: " + json.dumps(env_override(url, **sections)) + "\n")
        _env_var = lambda **sections: (lambda tree, s: _delete | {"mainbus_env": env_override(s.url, **sections)})
        # A. group_vars/all.yml in the environment's OWN inventory directory replaces mainbus_env.
        p, out, log, st = role(with_victim(), "logs_bucket_delete", more=_delete, own_vars=_group_vars(logs={"bucket": "victimbucket"}))
        refused_untouched(st, p, log, "group_vars beside environment.yml sets mainbus_env with logs.bucket of another bucket")
        # B. the file says prod and an extra var replaces mainbus_env with the same environment at lab.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_env_var(stage="lab"),
                               changes={"stage": "prod"})
        refused_untouched(st, p, log, "the file says prod, -e mainbus_env says lab")
        # C. the same with an inventory group_vars entry.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, changes={"stage": "prod"},
                               own_vars=_group_vars(stage="lab"))
        refused_untouched(st, p, log, "the file says prod, group_vars beside it says lab")
        def _other_source(**sections):
            def make(url):
                d = tmp / "inv-override-env"
                shutil.rmtree(d, ignore_errors=True)
                (d / "group_vars").mkdir(parents=True)
                (d / "hosts").write_text("localhost ansible_connection=local\n")
                (d / "group_vars" / "all.yml").write_text(_group_vars(**sections)(url))
                return d
            return make

        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, changes={"stage": "prod"},
                               inventory=_other_source(stage="lab"))
        refused_untouched(st, p, log, "the file says prod, another inventory source says lab")
        # D. -e mainbus_env names the real backup bucket as the logs bucket and another one as the backup bucket,
        # in the cluster project: every guard compared the override with itself.
        _bk = lb_state()
        _bk["buckets"][BACKUP]["project"] = "cluster"
        p, out, log, st = role(_bk, "logs_bucket_delete",
                               more=_env_var(logs={"bucket": BACKUP}, backup_store={"bucket": "otherbucket"}))
        refused_untouched(st, p, log, "-e mainbus_env names the backup bucket as the logs bucket")
        # The control: the prod file with no override is refused, and so is the pre file without the flag.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, changes={"stage": "prod"})
        refused_untouched(st, p, log, "control, the prod file with no override")
        # The same variables with the file's own values still delete: the file decides, and agrees.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_env_var())
        check(p.returncode == 0 and LOGS not in st["buckets"],
              f"role logs_bucket, delete: an override equal to the file's values changes nothing {tail(p)}")
        # A magic variable cannot move the file: inventory_dir can be set by an extra var, the sources cannot.
        _elsewhere = make_tree("http://127.0.0.1:1")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"inventory_dir": str(_elsewhere)},
                               changes={"stage": "prod"})
        refused_untouched(st, p, log, "the file says prod, -e inventory_dir points at a lab copy")
        # E. the endpoint is the file's: an override sends the delete and its verification elsewhere, where the
        # bucket is absent, which would be reported as success.
        _other = Stub(state()).start()
        try:
            _other.state["log"] = []
            p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"object_store_endpoint": _other.url})
            check(p.returncode != 0 and not log and not _other.state["log"] and LOGS in st["buckets"],
                  f"role logs_bucket, delete: -e object_store_endpoint pointing at another store is refused, nothing sent to either {tail(p)}")
            p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete,
                                   own_vars=f"object_store_endpoint: {_other.url}\n")
            check(p.returncode != 0 and not log and not _other.state["log"] and LOGS in st["buckets"],
                  f"role logs_bucket, delete: a group_vars endpoint pointing at another store is refused {tail(p)}")
        finally:
            _other.stop()
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"object_store_endpoint": "https://fsn1.your-objectstorage.com"})
        check(p.returncode != 0 and not log and LOGS in st["buckets"],
              f"role logs_bucket, delete: another https endpoint (another location) is refused, nothing sent {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=lambda tree, s: _delete | {"object_store_endpoint": s.url + "/"})
        check(p.returncode == 0 and LOGS not in st["buckets"],
              f"role logs_bucket, delete: the file's endpoint with a trailing slash is the same endpoint {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"object_store_region": "fsn1"})
        check(p.returncode != 0 and not log and LOGS in st["buckets"],
              f"role logs_bucket, delete: another region than the file's is refused, nothing sent {tail(p)}")
        # F. the pre permission is the flag, not a role variable.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, changes={"stage": "pre"},
                               own_vars="object_store_delete_pre: true\n")
        refused_untouched(st, p, log, "the pre file, no --logs-bucket-pre, a group_vars object_store_delete_pre: true")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"object_store_delete_pre": True},
                               changes={"stage": "pre"})
        refused_untouched(st, p, log, "the pre file, no --logs-bucket-pre, -e object_store_delete_pre=true")
        # G. the key is the environment's own logs-store: another key file (here backup-store's) is refused before
        # anything is decrypted.
        _bkf = tmp / "backup-as-logs.sops.yaml"
        shutil.copy(backup_key, _bkf)
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"object_store_logs_key_file": str(_bkf)})
        refused_untouched(st, p, log, "-e object_store_logs_key_file names another key file")
        p, out, log, st = role(lb_state(), "logs_bucket_facts", more=_facts | {"object_store_logs_key_file": str(_bkf)})
        check(p.returncode != 0 and not log, f"role logs_bucket, facts: another key file is refused, nothing sent {tail(p)}")
        # The key is read where it is used, in the task: an extra var named like the old task variable that held
        # it (object_store_key), here with the backup project's key, neither replaces the logs-store key nor is sent.
        p, out, log, st = role(lb_state(), "logs_bucket_delete",
                               more=_delete | {"object_store_key": {"access-key-id": "AKBACKUPPROJECT",
                                                                    "secret-access-key": KEYS["AKBACKUPPROJECT"]["secret"]}})
        check(p.returncode == 0 and LOGS not in st["buckets"] and log and {k for *_, k in log} == {"AKCLUSTERPROJECT"},
              f"role logs_bucket, delete: -e object_store_key does not replace the logs-store key {sorted({k for *_, k in log})} {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_facts",
                               more=_facts | {"object_store_key": {"access-key-id": "AKBACKUPPROJECT",
                                                                   "secret-access-key": KEYS["AKBACKUPPROJECT"]["secret"]}})
        check(p.returncode == 0 and log and {k for *_, k in log} == {"AKCLUSTERPROJECT"},
              f"role logs_bucket, facts: -e object_store_key does not replace the logs-store key {sorted({k for *_, k in log})} {tail(p)}")
        # The final judgement is made on the script's own answer: an extra var named like the old task variable
        # that held it (object_store_logs_answer) does not turn a refused run into a success.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", logs=logs_as_backup,
                               more=_delete | {"object_store_logs_answer": {"state": "deleted", "problems": []}})
        check(p.returncode != 0 and out.get("logs", {}).get("state") != "deleted",
              f"role logs_bucket, delete: -e object_store_logs_answer does not turn a refused run into a success {out} {tail(p)}")
        # The script is the role's own: a variable cannot name another.
        _evil = tmp / "evil.py"
        _evil.write_text("import sys\nprint('{\"state\": \"deleted\", \"problems\": []}')\n")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"object_store_logs_bucket_script": str(_evil)})
        check(p.returncode == 0 and LOGS not in st["buckets"],
              f"role logs_bucket, delete: object_store_logs_bucket_script is not a variable any more, the role's script runs {tail(p)}")
        # The data-destroying decisions are read from the environment file at the point of deletion: a variable
        # that says lab, or that disagrees, never loosens what the file says.
        for fstage, more, note in (("prod", {}, "prod"), ("prod", {"mainbus_purge_logs_bucket_pre": True}, "prod with the pre flag"),
                                   ("pre", {}, "pre without the pre flag")):
            p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | more, stage="lab",
                                   changes={"stage": fstage})
            check(p.returncode != 0 and not log and LOGS in st["buckets"],
                  f"role logs_bucket, delete: the file says stage {note} and mainbus_stage=lab is passed: refused, nothing sent {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"mainbus_purge_logs_bucket_pre": True},
                               changes={"stage": "pre"})
        check(p.returncode == 0 and LOGS not in st["buckets"],
              f"role logs_bucket, delete: the file says pre, the flag is given: allowed {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"mainbus_purge_logs_bucket_pre": True},
                               stage="lab", changes={"stage": "pre"})
        check(p.returncode != 0 and not log and LOGS in st["buckets"],
              f"role logs_bucket, delete: the file says pre, mainbus_stage says lab: refused, the variable and the file must agree {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, stage="prod")
        check(p.returncode != 0 and not log and LOGS in st["buckets"],
              "role logs_bucket, delete: the file says lab and mainbus_stage=prod is passed: refused too")
        # An empty or invalid backup bucket in the file disarms no comparison: logs-store holding the backup
        # project's key and logs.bucket naming the real backup bucket must refuse, not delete the backup bucket.
        for bad, note in (('""', "empty"), ("None", "None"), ("ab", "too short"), ("Upper", "uppercase"),
                          ("my-bucket", "a hyphen")):
            _bk = lb_state()
            _bk["buckets"][BACKUP]["project"] = "cluster"
            p, out, log, st = role(_bk, "logs_bucket_delete", more=_delete, logs=logs_as_backup,
                                   changes={"backup_bucket": bad, "logs_bucket": BACKUP})
            check(p.returncode != 0 and "backup_store.bucket" in p.stdout and not log and BACKUP in st["buckets"]
                  and backup_untouched(st),
                  f"role logs_bucket, delete: backup_store.bucket {note} in the file, the backup bucket named as the logs bucket: refused, nothing sent {tail(p)}")
            p, out, log, st = role(lb_state(), "logs_bucket_facts", more=_facts, changes={"backup_bucket": bad})
            check(p.returncode != 0 and "backup_store.bucket" in p.stdout and not log,
                  f"role logs_bucket, facts: backup_store.bucket {note} in the file is refused, nothing sent {tail(p)}")
        # A dry run is not a delete.
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, verbose="--check")
        check(p.returncode != 0 and "cannot be a dry run" in p.stdout and not log and LOGS in st["buckets"],
              f"role logs_bucket, delete with --check: refused before the key is read, the request log is empty {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_facts", more=_facts, verbose="--check")
        check(p.returncode == 0 and "It will be emptied" in p.stdout and log and all(m in ("GET", "HEAD") for m, *_ in log)
              and LOGS in st["buckets"], f"role logs_bucket, facts with --check: still a read {tail(p)}")
        # No variable chooses the mode, and the delete needs the evidence that the servers were listed and are gone.
        p, out, log, st = role(lb_state(), "logs_bucket_facts", more=_delete | {"object_store_logs_mode": "delete"})
        check(p.returncode == 0 and out["logs"]["state"] == "present" and not [e for e in log if e[0] not in ("GET", "HEAD")] and LOGS in st["buckets"],
              f"role logs_bucket, facts with object_store_logs_mode=delete and every confirmation: still reads only {out} {tail(p)}")
        _listed = {"hcloud_teardown_server_info": {"hcloud_server_info": [{"name": "mainbus-hs-1", "id": 1}]}}
        for note, more in (("no listing of the servers", {k: v for k, v in _delete.items() if k != "hcloud_teardown_server_info"}),
                           ("a server still listed", _delete | _listed),
                           ("a listing that is no list", _delete | {"hcloud_teardown_server_info": {"failed": True}}),
                           ("no purge", _delete | {"mainbus_purge": False}),
                           ("no logs bucket flag", _delete | {"mainbus_purge_logs_bucket": False})):
            p, out, log, st = role(lb_state(), "logs_bucket_delete", more=more)
            check(p.returncode != 0 and "after the listing of the project's servers" in p.stdout and not log and LOGS in st["buckets"],
                  f"role logs_bucket, delete with {note}: refused before any decryption, nothing sent {tail(p)}")
        _inside = lb_state()
        _inside["buckets"][BACKUP]["project"] = "cluster"
        p, out, log, st = role(_inside, "logs_bucket_delete", more=_delete)
        check(p.returncode != 0 and "sees the backup bucket" in p.stdout and [e[0] for e in log] == ["GET"]
              and backup_untouched(st), f"role logs_bucket, delete: a logs key that sees the backup bucket {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, verbose="-vvv")
        check(p.returncode == 0 and LOGS not in st["buckets"] and not any(sec in p.stdout + p.stderr for sec in _secrets),
              "role logs_bucket, delete with -vvv: no secret in the output")
        _cmd_tasks = [t for f in ("logs_bucket_key", "logs_bucket_facts", "logs_bucket_delete")
                      for t in (ROOT / f"ansible/roles/object_store/tasks/{f}.yml").read_text().split("\n- name: ")]
        check(all("no_log: true" in t for t in _cmd_tasks if "ansible.builtin.command:" in t) and
              sum("ansible.builtin.command:" in t for t in _cmd_tasks) == 3,
              "logs_bucket_*.yml: all three command tasks (the decryption, the two scripts) are no_log")
        check("object_store_logs_mode" not in "".join((ROOT / "ansible/roles/object_store/tasks" / f).read_text()
                                                       for f in os.listdir(ROOT / "ansible/roles/object_store/tasks")),
              "the role has no variable that chooses facts or delete")
        _pb = (ROOT / "ansible/playbooks/logs-bucket.yml").read_text()
        check(re.search(r"^    ansible_pipelining: true$", _pb, re.M) is not None and "tasks_from: logs_bucket_facts" in _pb
              and "logs_bucket_delete" not in _pb, "logs-bucket.yml: pipelining on, includes the facts file only")
        # The play itself, with HOME and Ansible's temp directories in a directory of ours: no file holds the secret.
        _home = tmp / "home"
        _home.mkdir()
        st = lb_state()
        st["log"] = []
        s = Stub(st).start()
        try:
            env = dict(os.environ, HOME=str(_home), ANSIBLE_LOCAL_TEMP=str(_home / "tmp"),
                       ANSIBLE_REMOTE_TEMP=str(_home / "rtmp"), ANSIBLE_HOME=str(_home / "ansible"))
            extra = {"mainbus_age_key": str(age_key), "mainbus_bin_dir": str(BIN)}
            p = subprocess.run([str(PLAYBOOK), "-i", str(ROOT / "ansible/inventory"), "-i", str(make_tree(s.url)),
                                str(ROOT / "ansible/playbooks/logs-bucket.yml"), "-e", json.dumps(extra)],
                               cwd=ROOT, capture_output=True, text=True, timeout=300, env=env)
        finally:
            s.stop()
        _leaks = [str(f) for f in _home.rglob("*") if f.is_file()
                  and any(sec.encode() in f.read_bytes() for sec in _secrets)]
        check(p.returncode == 0 and "It will be emptied and deleted" in p.stdout and not _leaks
              and not any(sec in p.stdout + p.stderr for sec in _secrets),
              f"playbook logs-bucket.yml: runs the facts, no file under HOME or Ansible's temp holds a key {_leaks} {tail(p)}")
        # The read only playbook cannot be turned into a delete by extra vars, with every confirmation passed.
        st = lb_state()
        st["log"] = []
        s = Stub(st).start()
        try:
            extra = {"mainbus_age_key": str(age_key), "mainbus_bin_dir": str(BIN)} | _delete | {"object_store_logs_mode": "delete"}
            p = subprocess.run([str(PLAYBOOK), "-i", str(ROOT / "ansible/inventory"), "-i", str(make_tree(s.url)),
                                str(ROOT / "ansible/playbooks/logs-bucket.yml"), "-e", json.dumps(extra)],
                               cwd=ROOT, capture_output=True, text=True, timeout=300)
            _log = list(s.state["log"])
            _buckets = dict(s.state["buckets"])
        finally:
            s.stop()
        check(p.returncode == 0 and "It will be emptied and deleted" in p.stdout and LOGS in _buckets
              and all(e["method"] in ("GET", "HEAD") for e in _log),
              f"playbook logs-bucket.yml with object_store_logs_mode=delete and every confirmation: still reads only {tail(p)}")
        # The marker for bin/mainbus (cli/src/run/marker.rs): the facts and the delete write it at their last task,
        # only when a path is named; the playbook run with a tag setting, or with no host, writes nothing and still
        # exits 0, which is why the CLI asks for the file and not for the exit code.
        _marker = tmp / "marker"
        _text = lambda f: f.read_text() if f.is_file() else None
        _marker.unlink(missing_ok=True)
        p, out, log, st = role(lb_state(), "logs_bucket_facts", more={"mainbus_purge_logs_marker": str(_marker)})
        check(p.returncode == 0 and _text(_marker) == f"mainbus-logs-bucket-marker 1\nphase=facts\n"
              f"environment=hcloud-sample\nbucket={LOGS}\nstate=present\n"
              and oct(_marker.stat().st_mode & 0o777) == "0o600" and not any(sec in _text(_marker) for sec in _secrets),
              f"role logs_bucket, facts: writes its marker last, the environment, the bucket and the state, no key "
              f"{_text(_marker)} {tail(p)}")
        _marker.unlink(missing_ok=True)
        p, out, log, st = role(lb_state(), "logs_bucket_facts")
        check(p.returncode == 0 and not _marker.exists() and out["logs"]["state"] == "present",
              "role logs_bucket, facts: no marker when no path is named (a hand run)")
        p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete | {"mainbus_purge_logs_marker": str(_marker)})
        check(p.returncode == 0 and LOGS not in st["buckets"] and _text(_marker) == "mainbus-logs-bucket-marker 1\n"
              f"phase=delete\nenvironment=hcloud-sample\nbucket={LOGS}\nstate=deleted\n",
              f"role logs_bucket, delete: writes its marker once the bucket is gone {tail(p)}")
        _marker.unlink(missing_ok=True)
        p, out, log, st = role(lb_state(), "logs_bucket_delete",
                               more=_delete | {"mainbus_purge_logs_marker": str(_marker), "mainbus_down_confirmed": False})
        check(p.returncode != 0 and not _marker.exists() and LOGS in st["buckets"],
              "role logs_bucket, delete: a refused delete writes no marker")
        for _what, _args, _env in (("ANSIBLE_RUN_TAGS=foo", [], {"ANSIBLE_RUN_TAGS": "foo"}),
                                   ("ANSIBLE_SKIP_TAGS=untagged", [], {"ANSIBLE_SKIP_TAGS": "untagged"}),
                                   ("no host in the hypervisor group", [], {}),
                                   ("every task skipped, the control", [], {})):
            _marker.unlink(missing_ok=True)
            st = lb_state()
            st["log"] = []
            s = Stub(st).start()
            try:
                extra = {"mainbus_age_key": str(age_key), "mainbus_bin_dir": str(BIN),
                         "mainbus_purge_logs_marker": str(_marker)}
                _tree = make_tree(s.url)
                if _what.startswith("no host"):
                    _f = _tree / "environment.yml"
                    _hosts = "    hypervisor:\n      hosts:\n        localhost:\n"
                    check(_f.read_text().count(_hosts) == 1, "the sample's hypervisor group has one host, localhost")
                    _f.write_text(_f.read_text().replace(_hosts, "    hypervisor:\n      hosts: {}\n"))
                p = subprocess.run([str(PLAYBOOK), "-i", str(ROOT / "ansible/inventory"), "-i", str(_tree),
                                    str(ROOT / "ansible/playbooks/logs-bucket.yml"), "-e", json.dumps(extra), *_args],
                                   cwd=ROOT, capture_output=True, text=True, timeout=300, env=dict(os.environ, **_env))
                _sent = list(s.state["log"])
            finally:
                s.stop()
            if _what.startswith("every"):
                check(p.returncode == 0 and _marker.is_file() and "It will be emptied and deleted" in p.stdout and _sent,
                      f"playbook logs-bucket.yml with nothing in the way: runs, writes the marker {tail(p)}")
            else:
                check(p.returncode == 0 and not _marker.exists() and not _sent and "It will be emptied" not in p.stdout,
                      f"playbook logs-bucket.yml with {_what}: exits 0 having run no task, no marker {tail(p)}")
        # A bucket name is text as the file writes it: an unquoted number is another name once YAML has read it.
        for _what, _changes in (("logs.bucket 0123456", {"logs_bucket": "0123456"}),
                                ("backup_store.bucket 0123456", {"backup_bucket": "0123456"}),
                                ("logs.bucket yes", {"logs_bucket": "yes"})):
            p, out, log, st = role(lb_state(), "logs_bucket_delete", more=_delete, changes=_changes)
            refused_untouched(st, p, log, f"{_what} is not text")
            check("not text" in p.stdout and "Write the bucket's name in quotes" in p.stdout,
                  f"role logs_bucket, delete: {_what} says why {tail(p)}")
        p, out, log, st = role(lb_state(), "logs_bucket_facts", changes={"logs_bucket": "0123456"})
        check(p.returncode != 0 and not log and "not text" in p.stdout, f"role logs_bucket, facts: a bucket name that is a number is refused {tail(p)}")
        # pre and prod: the default retention set once, then left.
        st = state(lock_enabled=True)
        p, out, log, st = role(st, "main", required=True)
        writes = [e for e in log if e[0] != "GET"]
        check(p.returncode == 0 and ("PUT", f"/{BACKUP}", "object-lock", "AKBACKUPPROJECT") in writes
              and st["buckets"][BACKUP]["lock"] == {"mode": "COMPLIANCE", "days": 14},
              f"role main, pre and prod: sets Compliance 14 days with backup-store {writes} {tail(p)}")
        p, out, log, st = role(st, "main", required=True)
        check(p.returncode == 0 and not [e for e in log if e[0] != "GET"],
              f"role main, pre and prod, again: the retention is current, reads only {log}")
        st["buckets"][BACKUP]["lock"] = {"mode": "GOVERNANCE", "days": 30}
        p, out, log, st = role(st, "main", required=True)
        check(st["buckets"][BACKUP]["lock"] == {"mode": "COMPLIANCE", "days": 14},
              "role main, pre and prod: another default retention is set back")
        p, out, log, _ = role(state(lock_enabled=False), "main", required=True)
        check(p.returncode != 0 and "has no Object Lock" in p.stdout and not [e for e in log if e[0] != "GET"],
              f"role main, pre and prod: no Object Lock stops the run before any write {tail(p)}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
# <<< The role <<<

if failures:
    print(f"\n{len(failures)} failed")
    sys.exit(1)
# Never "all ok" for a run that skipped what it is for: the role's runs are most of this suite.
print(f"ok, but skipped {SKIPPED}: nothing of the role was run, so this is not a pass of the role" if SKIPPED
      else "all ok")
