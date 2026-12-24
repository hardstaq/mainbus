"""The judgements of roles/object_store: the two buckets on Hetzner Object
Storage, each in its own project with its own key (https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets).
Pure functions of what files/s3-request.sh printed, so
tests/object_store checks them without a store.

s3_response(stdout): the request's status and S3 error code.
object_store_bucket_names(stdout): the buckets a ListBuckets lists.
object_store_lock(stdout): a GetObjectLockConfiguration's answer.
object_store_lock_body(days): the PutObjectLockConfiguration document.
object_store_lock_current(lock, days): whether a bucket's default
  retention is COMPLIANCE for exactly those days.
object_store_problems(...): everything the preflight refuses, each with
  its fix.
object_store_logs_key_problems(...): the two refusals about the logs key
  alone (mainbus purge --logs-bucket decrypts no other key).
object_store_logs_delete_problems(...): the provider, stage and names a
  delete of the logs bucket is refused for, among them a backup bucket
  name that is empty or not a bucket name (the comparison would be
  vacuous).
object_store_logs_env_problems(...): the same judgement on the values the
  environment file itself holds (provider, stage, both bucket names).
object_store_logs_names_problems(...): the names a delete is refused for
  when they are not the environment file's (a variable overrides a role
  default, never the file).
object_store_logs_file(sources, field=None): the environment file itself,
  parsed at the point of deletion from Ansible's own inventory sources
  (ansible_inventory_sources, a magic variable no extra var, group_vars or
  host_vars can replace), with the provider, the stage, both bucket
  names, the store's endpoint and region and the logs key's path it
  says. mainbus_env, which an extra var or a group_vars file replaces, is
  never consulted.
object_store_logs_refusals(sources, effective, pre_ok): everything that
  refuses a delete of the logs bucket: what the file says (the delete
  judgement, the logs bucket's name rule) and every effective value of the
  role (the provider, stage, both names, the endpoint, the region, the key
  file) that is not what the file says.
object_store_buckets(stdout): {error, names} of a ListBuckets that must
  be a ListAllMyBucketsResult (files/logs_bucket.py: a 200 that is not one
  is an error, never "this key sees no bucket").
object_store_versions, object_store_uploads, object_store_delete_body,
object_store_delete_chunks, object_store_delete_errors: the documents
  files/logs_bucket.py reads and writes to empty a bucket. A 200 that is
  not the expected document is an error, never an empty bucket.
"""

import importlib.util
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

import yaml

LAST = re.compile(r"\n?HTTP (\d{3})(?: curl exit (\d+))?\s*$")


def s3_response(stdout):
    """{status, body, code, message}: status 0 when nothing answered (then
    message is curl's error), code the S3 error code of an error body."""
    text = str(stdout or "")
    m = LAST.search(text)
    status = int(m.group(1)) if m else 0
    body = text[:m.start()] if m else text
    code = message = ""
    if "<Error>" in body:
        code = _text(body, "Code")
        message = _text(body, "Message")
    elif status == 0:
        message = body.strip().splitlines()[-1] if body.strip() else "no answer"
    return {"status": status, "body": body, "code": code, "message": message}


def _root(body):
    try:
        return ET.fromstring(body.strip())
    except ET.ParseError:
        return None


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(body, name):
    """The first element called name (any namespace) in an XML body."""
    root = _root(body)
    if root is None:
        return ""
    for el in root.iter():
        if _local(el.tag) == name:
            return (el.text or "").strip()
    return ""


def object_store_bucket_names(stdout):
    """The bucket names a ListBuckets answer lists, sorted; [] for anything
    else (the caller checks the status first)."""
    r = s3_response(stdout)
    root = _root(r["body"]) if r["status"] == 200 else None
    if root is None:
        return []
    return sorted({(el.text or "").strip() for el in root.iter() if _local(el.tag) == "Name"} - {""})


def object_store_lock(stdout):
    """A GetObjectLockConfiguration answer: {enabled, mode, days, years,
    status, code, message}. A bucket without Object Lock answers 404
    ObjectLockConfigurationNotFoundError: enabled false, as is any other
    answer without ObjectLockEnabled Enabled (object_store_problems tells
    a missing lock from a refused or failed read by status and code)."""
    r = s3_response(stdout)
    out = {"enabled": False, "mode": "", "days": None, "years": None, "status": r["status"], "code": r["code"],
           "message": r["message"]}
    if r["status"] != 200:
        return out
    out["enabled"] = _text(r["body"], "ObjectLockEnabled") == "Enabled"
    out["mode"] = _text(r["body"], "Mode")
    for key in ("days", "years"):
        v = _text(r["body"], key.capitalize())
        out[key] = int(v) if v.isdigit() else None
    return out


def object_store_lock_body(days):
    """PutObjectLockConfiguration's document: Compliance, days days, by
    default for every new object version."""
    return ('<ObjectLockConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            "<ObjectLockEnabled>Enabled</ObjectLockEnabled><Rule><DefaultRetention><Mode>COMPLIANCE</Mode>"
            f"<Days>{int(days)}</Days></DefaultRetention></Rule></ObjectLockConfiguration>")


def object_store_lock_current(lock, days):
    """True when the bucket's default retention is Compliance for exactly
    days days (mainbus up leaves it then; any other it sets)."""
    lock = lock or {}
    return (bool(lock.get("enabled")) and lock.get("mode") == "COMPLIANCE" and lock.get("days") == int(days)
            and lock.get("years") is None)


def _refused(what, secret_file, r, endpoint, fix):
    why = f"HTTP {r['status']} {r['code']}".strip() if r["status"] else f"no answer: {r['message']}"
    if r["message"] and r["status"]:
        why += f", {r['message']}"
    return f"{endpoint} refuses {what} ({secret_file}): {why}. {fix}"


def _paths(env):
    secrets = f"clusters/{env}/secrets"
    return f"{secrets}/backup/backup-store.sops.yaml", f"{secrets}/monitoring/logs-store.sops.yaml"


HCLOUD_MD = 'https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets'

# What mainbus_env.py's BUCKET_NAME says a bucket is called (https://docs.hardstaq.com/mainbus/naming.html):
# the backup bucket's name is judged with the same rule, here, because a
# comparison with an empty or malformed name is never true.
BUCKET_NAME = re.compile(r"[a-z0-9]{3,63}")


def _logs_key_refused(rl, endpoint, env):
    """The problem when logs-store's ListBuckets (rl, an s3_response) was
    not answered 200, else None."""
    if rl["status"] == 200:
        return None
    logs_file = _paths(env)[1]
    return _refused("the logs key logs-store", logs_file, rl, endpoint,
                    f"Type the S3 key of the cluster project with mainbus secret-set -e {env}"
                    f" --file {logs_file} --force ({HCLOUD_MD}).")


def _logs_sees_backup(seen_l, backup_bucket, env):
    """The problem when the buckets logs-store sees (seen_l, None when it
    was not answered) hold the backup bucket, else None."""
    if seen_l is None or backup_bucket not in seen_l:
        return None
    logs_file = _paths(env)[1]
    return (f"The logs key logs-store sees the backup bucket {backup_bucket}: it is a key of the backup"
            f" project, or the backup bucket is in the cluster project. Loki must never reach the"
            f" backups: type the S3 key of the cluster project into {logs_file} with mainbus secret-set"
            f" -e {env} --file {logs_file} --force, or move the backup bucket to the backup project"
            f" ({HCLOUD_MD}).")


def object_store_logs_key_problems(logs_list, endpoint, backup_bucket, env):
    """What the preflight refuses about the logs key alone, with its own
    texts: ListBuckets with logs-store's key not answered 200, or listing
    the backup bucket. mainbus purge --logs-bucket reads no other key."""
    rl = s3_response(logs_list)
    refused = _logs_key_refused(rl, endpoint, env)
    if refused:
        return [refused]
    seen = _logs_sees_backup(object_store_bucket_names(logs_list), backup_bucket, env)
    return [seen] if seen else []


def object_store_logs_delete_problems(provider, stage, pre_ok, logs_bucket, backup_bucket, env):
    """What refuses mainbus purge --logs-bucket before anything is read or
    decrypted. Any stage but exactly lab or pre (a missing one, an unknown
    one) counts as prod. A backup bucket that is empty or not a bucket name
    (None, blanks, 'None', anything outside [a-z0-9]{3,63}) is refused: the
    comparisons with it would never be true, and the backup guard would be
    off."""
    out = []
    if provider != "hcloud":
        out.append(f"mainbus purge --logs-bucket is for Hetzner Cloud only, and environment {env} has no hcloud"
                   " section: on libvirt the logs bucket is in the lab's own Garage VM. Nothing was changed.")
    if stage == "pre":
        if not pre_ok:
            out.append(f"mainbus purge --logs-bucket on stage pre also needs --logs-bucket-pre: mainbus purge -e {env}"
                       " --logs-bucket --logs-bucket-pre. Nothing was changed.")
    elif stage != "lab":
        out.append(f"mainbus purge --logs-bucket is refused on stage prod: environment {env}'s logs bucket is deleted"
                   f" only by hand ({HCLOUD_MD}). Nothing was changed.")
    if backup_bucket is None or not BUCKET_NAME.fullmatch(str(backup_bucket)):
        out.append(f"backup_store.bucket of environment {env} ({backup_bucket if backup_bucket else 'empty'}) is empty"
                   " or not a bucket name (3 to 63 lowercase letters and digits): the backup guard has nothing to"
                   " compare with, so the logs bucket is not deleted. Fix backup_store.bucket in the environment"
                   " file. Nothing was deleted.")
    if not logs_bucket:
        out.append(f"logs.bucket of environment {env} is empty: there is no logs bucket to delete. Nothing was deleted.")
    elif logs_bucket == backup_bucket:
        out.append(f"logs.bucket {logs_bucket} is backup_store.bucket: the backup bucket is never deleted by MainBus"
                   " (ADR-0038). Nothing was deleted.")
    return out


def object_store_logs_env_problems(env, pre_ok, env_name):
    """object_store_logs_delete_problems of what the environment file itself
    holds (env: mainbus_env, the file's content), the provider (exactly one
    of the hcloud and libvirt sections), the stage (none counts as prod) and
    both bucket names. object_store_logs_refusals calls it with the file
    read at the point of deletion (object_store_logs_file), next to the
    judgement of the effective values: both must allow, so a variable never
    loosens what the file says."""
    env = env if isinstance(env, dict) else {}
    hcloud, libvirt = "hcloud" in env, "libvirt" in env
    provider = "hcloud" if hcloud and not libvirt else ("libvirt" if libvirt and not hcloud else "")
    stage = env.get("stage") or "prod"

    def name(section, key):
        sec = env.get(section)
        v = sec.get(key) if isinstance(sec, dict) else None
        return "" if v is None else str(v)

    return object_store_logs_delete_problems(provider, stage, pre_ok, name("logs", "bucket"),
                                             name("backup_store", "bucket"), env_name)


def object_store_logs_names_problems(logs_bucket, backup_bucket, env_logs, env_backup, env, env_file):
    """What refuses mainbus purge --logs-bucket when the bucket names the
    delete would use (logs_bucket, backup_bucket: the role's variables,
    which an extra var or an inventory variable can override) are not the
    ones in the environment file (env_logs: logs.bucket, env_backup:
    backup_store.bucket). The delete is of the file's logs bucket and of no
    other, and the backup guards judge the file's backup bucket."""
    out = []
    if str(logs_bucket or "") != str(env_logs or ""):
        out.append(f"The bucket to delete, {logs_bucket or '(none)'}, is not logs.bucket of {env_file}"
                   f" ({env_logs or 'absent'}): a variable overrides it (object_store_logs_bucket). Only environment"
                   f" {env}'s own logs bucket, as the file names it, is deleted. Nothing was deleted.")
    if str(backup_bucket or "") != str(env_backup or ""):
        out.append(f"The backup bucket the guards compare against, {backup_bucket or '(none)'}, is not"
                   f" backup_store.bucket of {env_file} ({env_backup or 'absent'}): a variable overrides it"
                   " (object_store_backup_bucket). The backup bucket is never deleted by MainBus (ADR-0038)."
                   " Nothing was deleted.")
    return out


KEY_PATH = "clusters/{env}/secrets/monitoring/logs-store.sops.yaml"
FILE_FIELDS = ("provider", "stage", "logs_bucket", "backup_bucket", "endpoint", "region")


def _file_problem(why):
    return {"error": why, "path": "", "name": "", "env": {}, "provider": "", "stage": "prod", "logs_bucket": "",
            "backup_bucket": "", "endpoint": "", "region": "", "key_file": ""}


def object_store_logs_file(sources, field=None):
    """The environment file of this run, read now: the one environment.yml
    among the inventory sources (ansible_inventory_sources: the directories
    or files bin/mainbus names with -i). {error, path, name, env, provider,
    stage, logs_bucket, backup_bucket, endpoint, region, key_file}, error
    empty when it was read; a file that cannot be read or parsed, that has
    no all.vars.mainbus_env mapping, or a run with no or several of them,
    is an error and every value is empty. name is the environment's, the
    directory two above the file (environments/<name>/inventory), and
    key_file the logs key where it lives in the environment repository,
    clusters/<name>/secrets/monitoring/logs-store.sops.yaml, two levels
    above that directory (group_vars/all.yml's mainbus_data_dir). With
    field, that one value."""
    out = _object_store_logs_file(sources)
    return out[field] if field else out


def _object_store_logs_file(sources):
    found = []
    for src in sources if isinstance(sources, (list, tuple)) else []:
        p = Path(str(src))
        f = p / "environment.yml" if p.is_dir() else p if p.name == "environment.yml" else None
        if f is not None and f.is_file():
            found.append(f)
    if len(found) != 1:
        return _file_problem(f"The run has {'no' if not found else str(len(found))} environment.yml among its"
                             f" inventory sources ({', '.join(map(str, sources or [])) or 'none'}): it needs exactly"
                             " one, the environment's own, to judge the logs bucket by. Nothing was deleted.")
    f = found[0]
    try:
        doc = yaml.safe_load(f.read_text())
        env = doc["all"]["vars"]["mainbus_env"]
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        return _file_problem(f"Cannot read all.vars.mainbus_env of {f} ({type(exc).__name__}): the logs bucket is"
                             " judged by the environment file itself. Nothing was deleted.")
    if not isinstance(env, dict):
        return _file_problem(f"all.vars.mainbus_env of {f} is not a mapping: the logs bucket is judged by the"
                             " environment file itself. Nothing was deleted.")

    # A bucket name is read as the text it is written as. YAML turns an unquoted
    # 0123456 into the number 42798, which is then another valid name, and the
    # comparison of the two names would compare that: refused, never converted.
    for section, key in (("logs", "bucket"), ("backup_store", "bucket")):
        sec = env.get(section)
        v = sec.get(key) if isinstance(sec, dict) else None
        if v is not None and not isinstance(v, str):
            return _file_problem(f"{section}.{key} of {f} is a {type(v).__name__} ({v!r}), not text: YAML turns an"
                                 " unquoted number or yes/no into another value than the one written. Write the"
                                 " bucket's name in quotes. Nothing was deleted.")

    def name(section, key):
        sec = env.get(section)
        v = sec.get(key) if isinstance(sec, dict) else None
        return "" if v is None else str(v)

    hcloud, libvirt = "hcloud" in env, "libvirt" in env
    env_name = f.parent.parent.name
    return {"error": "", "path": str(f), "name": env_name, "env": env,
            "provider": "hcloud" if hcloud and not libvirt else ("libvirt" if libvirt and not hcloud else ""),
            "stage": env.get("stage", "prod"), "logs_bucket": name("logs", "bucket"),
            "backup_bucket": name("backup_store", "bucket"),
            "endpoint": re.sub(r"/+$", "", name("backup_store", "endpoint")),
            "region": name("backup_store", "region"),
            "key_file": str(f.parent.parent.parent.parent / KEY_PATH.format(env=env_name))}


def _mainbus_logs_bucket_problems(env, path):
    """filter_plugins/mainbus_env.py's judgement of logs.bucket (the name rule)."""
    src = Path(__file__).resolve().parents[3] / "filter_plugins" / "mainbus_env.py"
    spec = importlib.util.spec_from_file_location("mainbus_env_for_object_store", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.mainbus_logs_bucket_problems(env, path)


def object_store_logs_refusals(sources, effective, pre_ok):
    """What refuses mainbus purge --logs-bucket, decided by the environment
    file read here (object_store_logs_file(sources)) and by nothing that a
    variable can replace. effective is what the role would act on, from its
    variables: provider, stage, logs_bucket, backup_bucket, endpoint,
    region, key_file. Each must be what the file says (a trailing slash of
    the endpoint aside), and both are judged: the file by the delete
    judgement and the logs bucket's name rule, the effective values by the
    delete judgement too. pre_ok is --logs-bucket-pre itself. Every
    problem says that nothing was deleted."""
    f = _object_store_logs_file(sources)
    if f["error"]:
        return [f["error"]]
    eff = {k: ("" if (effective or {}).get(k) is None else str((effective or {}).get(k)))
           for k in FILE_FIELDS + ("key_file",)}
    eff["endpoint"] = re.sub(r"/+$", "", eff["endpoint"])
    pre_ok = pre_ok is True
    out = object_store_logs_env_problems(f["env"], pre_ok, f["name"])
    out += _mainbus_logs_bucket_problems(f["env"], f["path"])
    out += object_store_logs_delete_problems(eff["provider"], eff["stage"], pre_ok, eff["logs_bucket"],
                                             eff["backup_bucket"], f["name"])
    out += object_store_logs_names_problems(eff["logs_bucket"], eff["backup_bucket"], f["logs_bucket"],
                                            f["backup_bucket"], f["name"], f["path"])
    for key, what, var in (("provider", "The provider", "mainbus_provider"), ("stage", "The stage", "mainbus_stage"),
                           ("endpoint", "The store's endpoint", "object_store_endpoint"),
                           ("region", "The store's region", "object_store_region"),
                           ("key_file", "The logs key's file", "object_store_logs_key_file")):
        want, have = str(f[key]), eff[key]
        if have != want:
            out.append(f"{what} the run would use, {have or '(none)'}, is not what {f['path']} says"
                       f" ({want or 'nothing'}): a variable overrides it ({var}). Only what the environment file"
                       f" says is used. Nothing was deleted.")
    return list(dict.fromkeys(out))


def object_store_problems(backup_list, logs_list, lock, endpoint, backup_bucket, logs_bucket, env,
                          lock_required, lock_days):
    """What the preflight refuses about the two buckets, each with its fix.

    backup_list, logs_list: ListBuckets with backup-store's and logs-store's
    key (s3-request.sh's output). lock: GetObjectLockConfiguration of the
    backup bucket with backup-store's key, read only where lock_required
    (stage pre and prod on hcloud), else ignored. A key that sees the other
    bucket is a key or a bucket in the wrong project."""
    backup_file, logs_file = _paths(env)
    hcloud_md = HCLOUD_MD
    out = []
    rb, rl = s3_response(backup_list), s3_response(logs_list)
    if rb["status"] != 200:
        out.append(_refused("the backup key backup-store", backup_file, rb, endpoint,
                            "Type the S3 key of the backup project with mainbus secret-set -e "
                            f"{env} --file {backup_file} --force ({hcloud_md})."))
    refused = _logs_key_refused(rl, endpoint, env)
    if refused:
        out.append(refused)
    seen_b = object_store_bucket_names(backup_list) if rb["status"] == 200 else None
    seen_l = object_store_bucket_names(logs_list) if rl["status"] == 200 else None
    if seen_b is not None and backup_bucket not in seen_b:
        out.append(f"The backup key backup-store does not see the backup bucket {backup_bucket} at {endpoint}"
                   f" (it sees {', '.join(seen_b) or 'no bucket'}). Nothing creates the backup bucket (ADR-0038):"
                   f" create it by hand in the backup project, in backup_store.region, with Object Lock on stage pre"
                   f" and prod, or type that project's key into {backup_file} ({hcloud_md}).")
    sees = _logs_sees_backup(seen_l, backup_bucket, env)
    if sees:
        out.append(sees)
    if seen_b is not None and logs_bucket in seen_b:
        out.append(f"The backup key backup-store sees the logs bucket {logs_bucket}: the logs bucket is in the"
                   f" backup project (made by hand, or by a mainbus up with the wrong logs-store), or backup-store"
                   f" is a key of the cluster project. Delete {logs_bucket} in the backup project, which holds"
                   f" only logs, so mainbus up creates it in the cluster project with logs-store; or type the backup"
                   f" project's key into {backup_file} ({hcloud_md}).")
    if lock_required and seen_b is not None and backup_bucket in seen_b:
        lk = lock or {}
        status, code = lk.get("status"), lk.get("code") or ""
        no_lock = status == 200 or (status == 404 and code == "ObjectLockConfigurationNotFoundError")
        if not lk.get("enabled") and not no_lock:
            # Not an answer about the lock: the key may not read it (403), the
            # store failed (5xx), or nothing answered. The bucket may well
            # have Object Lock, so never send the operator to a new bucket.
            r = {"status": status or 0, "code": code, "message": lk.get("message") or ""}
            if not r["status"] and not r["message"]:
                r["message"] = "no answer"
            out.append(_refused(f"reading the backup bucket {backup_bucket}'s Object Lock to the backup key"
                                " backup-store", backup_file, r, endpoint,
                                "The key lists the bucket but may not read its Object Lock"
                                " (GetBucketObjectLockConfiguration), or the store failed: allow that read for"
                                " the backup project's key, or type a key that has it with mainbus secret-set"
                                f" -e {env} --file {backup_file} --force, or run again when the store answers"
                                f" ({hcloud_md})."))
        elif not lk.get("enabled"):
            got = f"HTTP {status} {code}".strip() if status != 200 else "ObjectLockEnabled is not Enabled"
            out.append(f"The backup bucket {backup_bucket} has no Object Lock ({got}), which stage pre and prod"
                       f" require (ADR-0038; https://docs.hardstaq.com/mainbus/backups.html#the-store). It cannot be added to an existing"
                       f" bucket: create a new bucket with Object Lock on in the backup project, set"
                       f" backup_store.bucket to it, and leave the old one ({hcloud_md}). mainbus up then sets its"
                       f" default retention, Compliance {int(lock_days)} days.")
    return out


def _s3_error(r, what):
    if r["status"] == 0:
        return f"{what}: no answer: {r['message']}"
    if r["status"] != 200:
        return f"{what}: HTTP {r['status']} {r['code']} {r['message']}".strip()
    return ""


def _kids(root, name):
    return [el for el in root if _local(el.tag) == name]


def _kid_text(el, name):
    """The text of el's child called name; a key keeps its blanks."""
    for k in el:
        if _local(k.tag) == name:
            return (k.text or "") if name == "Key" else (k.text or "").strip()
    return ""


def _document(stdout, root_name, what):
    """(error, root): the XML root of a 200 answer that is a root_name,
    else why it is not."""
    r = s3_response(stdout)
    err = _s3_error(r, what)
    if err:
        return err, None
    root = _root(r["body"])
    if root is None or _local(root.tag) != root_name:
        return f"{what}: HTTP 200 but the body is not a {root_name}", None
    return "", root


def object_store_buckets(stdout):
    """{error, names} of a ListBuckets that must be answered 200 with a
    ListAllMyBucketsResult: anything else (no answer, an S3 error, a proxy's
    or a portal's page, an empty body) is an error with no names, never
    "this key sees no bucket". The preflight's object_store_bucket_names is
    the lenient one and stays as it is."""
    err, root = _document(stdout, "ListAllMyBucketsResult", "ListBuckets")
    if err:
        return {"error": err, "names": []}
    return {"error": "", "names": object_store_bucket_names(stdout)}


def object_store_versions(stdout):
    """A ListObjectVersions page: {error, entries: [{key, version, size,
    marker, latest}], truncated, key_marker, version_marker}. Versions and
    delete markers (marker true), in the order the store listed them. error
    is empty only for a 200 that is a ListVersionsResult: anything else (no
    answer, an S3 error, another document) is an error with no entries,
    never an empty bucket."""
    out = {"error": "", "entries": [], "truncated": False, "key_marker": "", "version_marker": ""}
    err, root = _document(stdout, "ListVersionsResult", "ListObjectVersions")
    if err:
        out["error"] = err
        return out
    for el in root:
        kind = _local(el.tag)
        if kind in ("Version", "DeleteMarker"):
            size = _kid_text(el, "Size")
            out["entries"].append({"key": _kid_text(el, "Key"), "version": _kid_text(el, "VersionId"),
                                   "size": int(size) if size.isdigit() else 0, "marker": kind == "DeleteMarker",
                                   "latest": _kid_text(el, "IsLatest") == "true"})
    out["truncated"] = _kid_text(root, "IsTruncated") == "true"
    out["key_marker"] = _kid_text(root, "NextKeyMarker")
    out["version_marker"] = _kid_text(root, "NextVersionIdMarker")
    return out


def object_store_uploads(stdout):
    """A ListMultipartUploads page: {error, uploads: [{key, upload}],
    truncated, key_marker, upload_marker}; error as in
    object_store_versions."""
    out = {"error": "", "uploads": [], "truncated": False, "key_marker": "", "upload_marker": ""}
    err, root = _document(stdout, "ListMultipartUploadsResult", "ListMultipartUploads")
    if err:
        out["error"] = err
        return out
    out["uploads"] = [{"key": _kid_text(el, "Key"), "upload": _kid_text(el, "UploadId")}
                      for el in _kids(root, "Upload")]
    out["truncated"] = _kid_text(root, "IsTruncated") == "true"
    out["key_marker"] = _kid_text(root, "NextKeyMarker")
    out["upload_marker"] = _kid_text(root, "NextUploadIdMarker")
    return out


def object_store_delete_body(entries):
    """DeleteObjects' document for entries ({key, version}): quiet (only
    failures are answered), each with its VersionId when the listing gave
    one ('null' included), keys escaped."""
    objs = "".join(f"<Object><Key>{escape(e['key'])}</Key>"
                   + (f"<VersionId>{escape(e['version'])}</VersionId>" if e.get("version") else "")
                   + "</Object>" for e in entries)
    return f'<Delete xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Quiet>true</Quiet>{objs}</Delete>'


def object_store_delete_chunks(entries, max_entries=250, max_bytes=100000):
    """entries split into DeleteObjects requests of at most max_entries
    entries and max_bytes bytes of body (one command-line argument is
    limited to 131072 bytes); an entry too big for that goes alone."""
    chunks, cur = [], []
    for e in entries:
        cur.append(e)
        if len(cur) > 1 and (len(cur) > max_entries or len(object_store_delete_body(cur).encode()) > max_bytes):
            cur.pop()
            chunks.append(cur)
            cur = [e]
    if cur:
        chunks.append(cur)
    return chunks


def object_store_delete_errors(stdout):
    """[{key, code, message}] a DeleteObjects answer says failed. A request
    not answered 200 with a DeleteResult is one error (key empty): never
    an empty list."""
    err, root = _document(stdout, "DeleteResult", "DeleteObjects")
    if err:
        r = s3_response(stdout)
        return [{"key": "", "code": r["code"] or (f"HTTP {r['status']}" if r["status"] else "NoAnswer"), "message": err}]
    return [{"key": _kid_text(el, "Key"), "code": _kid_text(el, "Code"), "message": _kid_text(el, "Message")}
            for el in _kids(root, "Error")]


class FilterModule:
    def filters(self):
        return {
            "object_store_logs_key_problems": object_store_logs_key_problems,
            "object_store_logs_delete_problems": object_store_logs_delete_problems,
            "object_store_logs_names_problems": object_store_logs_names_problems,
            "object_store_logs_env_problems": object_store_logs_env_problems,
            "object_store_logs_file": object_store_logs_file,
            "object_store_logs_refusals": object_store_logs_refusals,
            "object_store_versions": object_store_versions,
            "object_store_uploads": object_store_uploads,
            "object_store_delete_body": object_store_delete_body,
            "object_store_delete_chunks": object_store_delete_chunks,
            "object_store_delete_errors": object_store_delete_errors,
            "s3_response": s3_response,
            "object_store_bucket_names": object_store_bucket_names,
            "object_store_lock": object_store_lock,
            "object_store_lock_body": object_store_lock_body,
            "object_store_lock_current": object_store_lock_current,
            "object_store_problems": object_store_problems,
        }
