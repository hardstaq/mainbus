"""Hetzner Cloud API tokens at rest (ADR-0038, https://docs.hardstaq.com/mainbus/hcloud.html).

    hcloud-token.py recipients ENV [--force]
        writes the operator's age recipients, read from the public
        "Recipient:" or "public key:" lines of the identity file
        (OPERATOR_IDENTITIES), into the .sops.yaml rule of ENV's token file
    hcloud-token.py set ENV PROJECT [--kind write] [--force]
        one token from a hidden prompt into
        environments/ENV/secrets/hcloud.sops.yaml, key PROJECT_KIND

Run by mainbus with SOPS (the pinned sops) in the environment. It works in
ENV's data root, which bin/mainbus locate names. The operator's identities
are OPERATOR_IDENTITIES, else locate's (identities: the repository's own
file under ~/.config/mainbus/identities/, else operator-identities.txt).

Why only the operator: the environment's age key is in the cluster
(flux-system/sops-age) and Flux fetches the whole repository, so anything
encrypted to it the cluster could decrypt. The tokens reach the whole
Hetzner project, so they are encrypted only to the operator's recipients
(ADR-0016 point 3, the exception ADR-0038 records), and this tool refuses a
rule that names an environment's recipient.

The token goes from the prompt to sops' stdin: never an argument, never a
file in clear, never printed (only its length). A new file is encrypted from
stdin; a token added to an existing file goes in with sops set --value-stdin,
which needs one of the operator's identities to open the file (a hardware
key asks for its PIN and a touch).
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

PROJECTS = ("cluster", "backup")
# ADR-0038: read (status, drift), write (every changing verb), failover (the
# servers' own, cluster project only).
KINDS = ("write", "read", "failover")
# 64 characters, as the hcloud CLI checks (internal/cmd/context/create.go:
# "must be exactly 64 characters long"); letters and digits, as every token
# in Hetzner's documentation.
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9]{64}")
RECIPIENT = re.compile(r"age1[0-9a-z]+")
RECIPIENT_LINE = re.compile(r"^#\s*(?:Recipient|public key):\s*(age1[0-9a-z]+)\s*$", re.I | re.M)


class Refused(Exception):
    pass


# The environment check_env located: its fields (mainbus_locate.FIELDS).
LOCATED = {}


def token_file(env):
    return f"environments/{env}/secrets/hcloud.sops.yaml"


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
    if not (((doc.get("all") or {}).get("vars") or {}).get("mainbus_env") or {}).get("hcloud"):
        raise Refused(f"environment {env} has no hcloud section: Hetzner tokens are for Hetzner Cloud "
                      "environments only (ADR-0038)")


def rules():
    return (yaml.safe_load(Path(".sops.yaml").read_text()) or {}).get("creation_rules") or []


def split(age):
    return [r.strip() for r in str(age or "").split(",") if r.strip()]


def token_rule(env):
    """The rule sops uses for the token file: the first whose path_regex
    matches it, as sops picks."""
    for rule in rules():
        if re.search(rule.get("path_regex", "^$"), token_file(env)):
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
    """The recipients the token file must be encrypted to, or Refused."""
    rule = token_rule(env)
    if rule is None:
        raise Refused(f".sops.yaml has no rule for {token_file(env)}: add one with the placeholder "
                      f"{placeholder(env)} (https://docs.hardstaq.com/mainbus/hcloud.html), then "
                      f"mainbus hcloud-operator-recipients -e {env}")
    recipients = split(rule.get("age"))
    if recipients == [placeholder(env)]:
        raise Refused(f".sops.yaml names no operator recipient for {token_file(env)} yet: "
                      f"mainbus hcloud-operator-recipients -e {env} (https://docs.hardstaq.com/mainbus/hcloud.html)")
    if not recipients or not all(RECIPIENT.fullmatch(r) for r in recipients):
        raise Refused(f"the .sops.yaml rule for {token_file(env)} must name age recipients only")
    if set(rule) - {"path_regex", "age"}:
        raise Refused(f"the .sops.yaml rule for {token_file(env)} takes path_regex and age only "
                      f"(every value encrypted), not {sorted(set(rule) - {'path_regex', 'age'})}")
    leaked = set(recipients) & environment_recipients(env)
    if leaked:
        raise Refused(f"the .sops.yaml rule for {token_file(env)} names an environment's recipient "
                      f"{sorted(leaked)}: the cluster could decrypt the tokens. Operator recipients only.")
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
    env = dict(os.environ)
    env.pop("SOPS_AGE_KEY", None)
    if identities:
        env["SOPS_AGE_KEY_FILE"] = identities_file()
    return subprocess.run([path, "--config", ".sops.yaml", *args], input=stdin, stdout=subprocess.PIPE,
                          stderr=None if identities else subprocess.PIPE, env=env, check=False)


def identities_file():
    path = os.environ.get("OPERATOR_IDENTITIES", "") or LOCATED.get("identities", "")
    if not (path and Path(path).is_file()):
        raise Refused(f"No operator identities at {path!r} (--operator-identities): "
                      f"https://docs.hardstaq.com/mainbus/hcloud.html")
    return path


def read_token(label):
    if sys.stdin.isatty():
        value = getpass.getpass(f"{label} (hidden): ")
    else:  # piped, e.g. from a password manager: one line
        value = sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    if not value:
        raise Refused("no token entered: nothing written")
    if not TOKEN_SHAPE.fullmatch(value):
        raise Refused(f"that is not a Hetzner Cloud API token ({len(value)} characters; a token is 64 "
                      "letters and digits, from the console: project, Security, API tokens): nothing written")
    print(f"  {len(value)} characters", file=sys.stderr)
    return value


def file_keys(path):
    doc = yaml.safe_load(Path(path).read_text()) or {}
    return doc, [k for k in doc if k != "sops"]


def file_recipients(doc):
    return sorted(a.get("recipient", "") for a in (doc.get("sops") or {}).get("age") or [])


def cmd_set(args):
    env, project, kind = args.env, args.project, args.kind
    check_env(env)
    if project not in PROJECTS:
        raise Refused(f"--project must be one of {', '.join(PROJECTS)}, got {project!r}")
    if kind not in KINDS or (kind == "failover" and project != "cluster"):
        raise Refused(f"--kind must be one of {', '.join(KINDS)} (failover for the cluster project only), got {kind!r}")
    key, path = f"{project}_{kind}", token_file(env)
    recipients = operator_recipients(env)
    exists = Path(path).is_file()
    if exists:
        doc, keys = file_keys(path)
        if file_recipients(doc) != sorted(recipients):
            raise Refused(f"{path} is encrypted to other recipients than .sops.yaml names now: "
                          f"re-encrypt it first (sops updatekeys {path})")
        if key in keys and not args.force:
            raise Refused(f"{path} holds {key} already: --force replaces it (a rotated token)")
        identities_file()  # refuse before prompting
    sops_bin()  # refuse before prompting
    print(f"Hetzner token {key} of {env} -> {path}, encrypted to the operator only. Not echoed.", file=sys.stderr)
    token = read_token(f"{project} project, {kind} token")
    if exists:
        p = sops("set", "--value-stdin", path, json.dumps([key]), stdin=json.dumps(token).encode(),
                 identities=True)
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        tmp = f"{path}.tmp"
        p = sops("encrypt", "--filename-override", path, "--input-type", "json", "--output-type", "yaml",
                 "/dev/stdin", stdin=json.dumps({key: token}).encode())
        if p.returncode == 0:
            Path(tmp).write_bytes(p.stdout)
            os.replace(tmp, path)
    if p.returncode != 0:
        why = p.stderr.decode(errors="replace").strip() if p.stderr else "its message is above"
        raise Refused(f"sops failed, nothing changed: {why}")
    doc, keys = file_keys(path)
    if key not in keys or file_recipients(doc) != sorted(recipients) or token in Path(path).read_text():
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
    rule = token_rule(env)
    current = split((rule or {}).get("age"))
    if rule is None:
        raise Refused(f".sops.yaml has no rule for {token_file(env)}: add one with the placeholder "
                      f"{placeholder(env)} (https://docs.hardstaq.com/mainbus/hcloud.html)")
    if current != [placeholder(env)] and not args.force:
        raise Refused(f".sops.yaml names {current} for {token_file(env)} already. --force replaces them; "
                      f"then re-encrypt the file to them (sops updatekeys {token_file(env)}) while the old "
                      "recipients can still open it")
    old = ",".join(current)
    if text.count(old) != 1:
        raise Refused(f"cannot find the rule's age value once in .sops.yaml: edit it by hand to {','.join(found)}")
    Path(".sops.yaml").write_text(text.replace(old, ",".join(found)))
    if split(token_rule(env).get("age")) != found:
        raise Refused(".sops.yaml did not take the recipients: check it")
    print(f"ok: .sops.yaml encrypts {token_file(env)} to {len(found)} operator recipient(s) from {path}. "
          "Commit .sops.yaml (public keys only).")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("set")
    p.add_argument("env")
    p.add_argument("project")
    p.add_argument("--kind", default="write")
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
