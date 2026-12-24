"""AWS access keys at rest (ADR-0046, https://docs.hardstaq.com/mainbus/aws.html).

    aws-key.py recipients ENV [--force]
        writes the operator's age recipients, read from the public
        "Recipient:" or "public key:" lines of the identity file
        (OPERATOR_IDENTITIES), into the .sops.yaml rule of ENV's key file
    aws-key.py set ENV --kind KIND [--force]
        one IAM user's access key (its id and its secret, from two hidden
        prompts) into environments/ENV/secrets/aws.sops.yaml, key KIND, value
        <ACCESS_KEY_ID>:<SECRET_ACCESS_KEY>

Run by mainbus with SOPS (the pinned sops) in the environment. It works in
ENV's data root, which bin/mainbus locate names. The operator's identities
are OPERATOR_IDENTITIES, else locate's (identities: the repository's own
file under ~/.config/mainbus/identities/, else operator-identities.txt).

Why only the operator: the environment's age key is in the cluster
(flux-system/sops-age) and Flux fetches the whole repository, so anything
encrypted to it the cluster could decrypt. The keys reach the environment's
AWS objects, so they are encrypted only to the operator's recipients (the
two hardware keys; ADR-0016 point 3, the exception ADR-0038 records and ADR-0046
keeps), and this tool refuses a rule that names an environment's recipient.

The key goes from the prompts to sops' stdin: never an argument, never a
file in clear, never printed (only its lengths). A new file is encrypted from
stdin; a key added to an existing file goes in with sops set --value-stdin,
which needs one of the operator's identities to open the file (a hardware
key asks for its PIN and a touch). Every AWS_* variable of the shell is taken out
of sops' environment, so no AWS profile or credential of the workstation is
ever used. Self-contained: it shares no code with scripts/hcloud-token.py.
"""

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

# The resolver (scripts/mainbus_locate.py,
# https://docs.hardstaq.com/mainbus/environments.html): run with python
# -I, so its directory is put on the path by hand.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mainbus_locate  # noqa: E402

# ADR-0046: one IAM user per kind. cluster_read (status, drift), cluster_write
# (every changing verb), cluster_failover (failover), backup_write (up's
# backup bucket).
KINDS = ("cluster_read", "cluster_write", "cluster_failover", "backup_write")
# A long-term access key of an IAM user: AKIA and 16 upper-case letters or
# digits; its secret: 40 characters of base64's alphabet without '='.
KEY_ID_SHAPE = re.compile(r"AKIA[A-Z0-9]{16}")
SECRET_SHAPE = re.compile(r"[A-Za-z0-9/+]{40}")
RECIPIENT = re.compile(r"age1[0-9a-z]+")
RECIPIENT_LINE = re.compile(r"^#\s*(?:Recipient|public key):\s*(age1[0-9a-z]+)\s*$", re.I | re.M)


class Refused(Exception):
    pass


# The environment check_env located: its fields (mainbus_locate.FIELDS).
LOCATED = {}


def key_file(env):
    return f"environments/{env}/secrets/aws.sops.yaml"


def placeholder(env):
    return f"PLACEHOLDER_OPERATOR_RECIPIENT_{env}"


def check_env(env):
    """Locates the environment and works in its data root from here on."""
    try:
        loc = mainbus_locate.locate(env, live=True)
    except mainbus_locate.Refused as e:
        raise Refused(str(e)) from e
    os.chdir(loc["data_root"])
    LOCATED.update(loc)
    doc = yaml.safe_load(Path(f"environments/{env}/inventory/environment.yml").read_text()) or {}
    if not (((doc.get("all") or {}).get("vars") or {}).get("mainbus_env") or {}).get("aws"):
        raise Refused(f"environment {env} has no aws section: AWS keys are for AWS environments only (ADR-0046)")


def rules():
    return (yaml.safe_load(Path(".sops.yaml").read_text()) or {}).get("creation_rules") or []


def split(age):
    return [r.strip() for r in str(age or "").split(",") if r.strip()]


def key_rule(env):
    """The rule sops uses for the key file: the first whose path_regex
    matches it, as sops picks."""
    for rule in rules():
        if re.search(rule.get("path_regex", "^$"), key_file(env)):
            return rule
    return None


def environment_recipients(env):
    """Every recipient an environment's age key could hold: those of every
    clusters/ rule, and the public key of environments/<env>/.secrets/age.key
    when it exists (its comment line, as age-keygen writes it)."""
    found = set()
    for rule in rules():
        if rule.get("path_regex", "").startswith("^clusters/"):
            found |= set(split(rule.get("age")))
    key = Path(LOCATED.get("age_key") or f"environments/{env}/.secrets/age.key")
    if key.is_file():
        found |= set(RECIPIENT_LINE.findall(key.read_text()))
    return found


def operator_recipients(env):
    """The recipients the key file must be encrypted to, or Refused."""
    rule = key_rule(env)
    if rule is None:
        raise Refused(f".sops.yaml has no rule for {key_file(env)}: add one with the placeholder "
                      f"{placeholder(env)} (https://docs.hardstaq.com/mainbus/aws.html), then "
                      f"mainbus aws-operator-recipients -e {env}")
    recipients = split(rule.get("age"))
    if recipients == [placeholder(env)]:
        raise Refused(f".sops.yaml names no operator recipient for {key_file(env)} yet: "
                      f"mainbus aws-operator-recipients -e {env} (https://docs.hardstaq.com/mainbus/aws.html)")
    if not recipients or not all(RECIPIENT.fullmatch(r) for r in recipients):
        raise Refused(f"the .sops.yaml rule for {key_file(env)} must name age recipients only")
    if set(rule) - {"path_regex", "age"}:
        raise Refused(f"the .sops.yaml rule for {key_file(env)} takes path_regex and age only "
                      f"(every value encrypted), not {sorted(set(rule) - {'path_regex', 'age'})}")
    leaked = set(recipients) & environment_recipients(env)
    if leaked:
        raise Refused(f"the .sops.yaml rule for {key_file(env)} names an environment's recipient "
                      f"{sorted(leaked)}: the cluster could decrypt the keys. Operator recipients only.")
    return recipients


def sops_bin():
    path = os.environ.get("SOPS", "")
    if not (path and os.access(path, os.X_OK)):
        raise Refused("No pinned sops (SOPS): mainbus tools")
    return path


def sops(*args, stdin=None, identities=False):
    """With identities, sops' stderr stays on the terminal: a hardware key's
    age plugin says there to touch it (its PIN is asked on /dev/tty)."""
    path = sops_bin()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "MAINBUS_AWS_"))}
    env.pop("SOPS_AGE_KEY", None)
    if identities:
        env["SOPS_AGE_KEY_FILE"] = identities_file()
    return subprocess.run([path, "--config", ".sops.yaml", *args], input=stdin, stdout=subprocess.PIPE,
                          stderr=None if identities else subprocess.PIPE, env=env, check=False)


def identities_file():
    path = os.environ.get("OPERATOR_IDENTITIES", "") or LOCATED.get("identities", "")
    if not (path and Path(path).is_file()):
        raise Refused(f"No operator identities at {path!r} (--operator-identities): "
                      f"https://docs.hardstaq.com/mainbus/aws.html")
    return path


def read_line(label):
    if sys.stdin.isatty():
        return getpass.getpass(f"{label} (hidden): ")
    # piped, e.g. from a password manager: one line each
    return sys.stdin.readline().removesuffix("\n").removesuffix("\r")


def read_key(kind):
    """The access key id and the secret, checked, as one value."""
    key_id = read_line(f"{kind}: Access key ID")
    if not key_id:
        raise Refused("no access key id entered: nothing written")
    if not KEY_ID_SHAPE.fullmatch(key_id):
        raise Refused(f"that is not an IAM user's access key id ({len(key_id)} characters; one is AKIA and 16 "
                      "upper-case letters or digits, from the IAM console: Users, Security credentials): "
                      "nothing written")
    secret = read_line(f"{kind}: Secret access key")
    if not secret:
        raise Refused("no secret access key entered: nothing written")
    if not SECRET_SHAPE.fullmatch(secret):
        raise Refused(f"that is not a secret access key ({len(secret)} characters; one is 40 letters, digits, "
                      "/ and +): nothing written")
    print(f"  {len(key_id)} + {len(secret)} characters", file=sys.stderr)
    return key_id, secret


def file_keys(path):
    doc = yaml.safe_load(Path(path).read_text()) or {}
    return doc, [k for k in doc if k != "sops"]


def file_recipients(doc):
    return sorted(a.get("recipient", "") for a in (doc.get("sops") or {}).get("age") or [])


def cmd_set(args):
    env, kind = args.env, args.kind
    check_env(env)
    if kind not in KINDS:
        raise Refused(f"--kind must be one of {', '.join(KINDS)}, got {kind!r}")
    path = key_file(env)
    recipients = operator_recipients(env)
    exists = Path(path).is_file()
    if exists:
        doc, keys = file_keys(path)
        if file_recipients(doc) != sorted(recipients):
            raise Refused(f"{path} is encrypted to other recipients than .sops.yaml names now: "
                          f"re-encrypt it first (sops updatekeys {path})")
        if kind in keys and not args.force:
            raise Refused(f"{path} holds {kind} already: --force replaces it (a rotated key)")
        identities_file()  # refuse before prompting
    sops_bin()  # refuse before prompting
    print(f"AWS key {kind} of {env} -> {path}, encrypted to the operator only. Not echoed.", file=sys.stderr)
    key_id, secret = read_key(kind)
    value = f"{key_id}:{secret}"
    if exists:
        p = sops("set", "--value-stdin", path, json.dumps([kind]), stdin=json.dumps(value).encode(),
                 identities=True)
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        tmp = f"{path}.tmp"
        p = sops("encrypt", "--filename-override", path, "--input-type", "json", "--output-type", "yaml",
                 "/dev/stdin", stdin=json.dumps({kind: value}).encode())
        if p.returncode == 0:
            Path(tmp).write_bytes(p.stdout)
            os.replace(tmp, path)
    if p.returncode != 0:
        why = p.stderr.decode(errors="replace").strip() if p.stderr else "its message is above"
        raise Refused(f"sops failed, nothing changed: {why}")
    doc, keys = file_keys(path)
    text = Path(path).read_text()
    if kind not in keys or file_recipients(doc) != sorted(recipients) or secret in text or key_id in text:
        raise Refused(f"{path} is not what was asked: check it before committing")
    print(f"ok: {path} holds {', '.join(keys)}, encrypted only to {len(recipients)} operator recipient(s). "
          "git add it and commit.")


def cmd_recipients(args):
    env = args.env
    check_env(env)
    path = identities_file()
    found = list(dict.fromkeys(RECIPIENT_LINE.findall(Path(path).read_text())))
    if not found:
        raise Refused(f"{path} has no '# Recipient: age1...' or '# public key: age1...' line "
                      "(the age plugin writes one per identity when it generates it)")
    leaked = set(found) & environment_recipients(env)
    if leaked:
        raise Refused(f"{sorted(leaked)} in {path} is an environment's recipient, not the operator's")
    text = Path(".sops.yaml").read_text()
    rule = key_rule(env)
    if rule is None:
        raise Refused(f".sops.yaml has no rule for {key_file(env)}: add one with the placeholder "
                      f"{placeholder(env)} (https://docs.hardstaq.com/mainbus/aws.html)")
    current = split(rule.get("age"))
    if current != [placeholder(env)] and not args.force:
        raise Refused(f".sops.yaml names {current} for {key_file(env)} already. --force replaces them; "
                      f"then re-encrypt the file to them (sops updatekeys {key_file(env)}) while the old "
                      "recipients can still open it")
    old = ",".join(current)
    if not old or text.count(old) != 1:
        raise Refused(f"cannot find the rule's age value once in .sops.yaml: edit it by hand to {','.join(found)}")
    Path(".sops.yaml").write_text(text.replace(old, ",".join(found)))
    if split(key_rule(env).get("age")) != found:
        raise Refused(".sops.yaml did not take the recipients: check it")
    print(f"ok: .sops.yaml encrypts {key_file(env)} to {len(found)} operator recipient(s) from {path}. "
          "Commit .sops.yaml (public keys only).")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("set")
    p.add_argument("env")
    p.add_argument("--kind", required=True)
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_set)
    p = sub.add_parser("recipients")
    p.add_argument("env")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_recipients)
    args = ap.parse_args()
    try:
        args.fn(args)
    except Refused as e:
        print(f"{Path(sys.argv[0]).name}: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\ninterrupted: nothing written", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
