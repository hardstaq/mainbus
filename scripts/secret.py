"""The mainbus secret-new, secret-edit and secret-set targets (https://docs.hardstaq.com/mainbus/secrets.html).

    secret.py editor                          print the editor the targets use
    secret.py new  FILE NAMESPACE             skeleton through a pipe, then sops edit
    secret.py edit FILE                       sops edit of an existing file
    secret.py set  FILE [--namespace NS] [--name NAME] [--keys "K1 K2=literal"] [--force]
                                              values from hidden prompts, encrypted
                                              from stdin: no plaintext on disk

`set` also rewrites the copies of the Secret it writes: the entries of the
generated secrets' declaration (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets) whose
keys copy from it (copy: <namespace>/<name>/<key>), such as logs-store, the
backup store's key in Loki's namespace. A typed value and its copies never
differ, a rotation included. Not a copy the environment types in itself
(typed_secrets.yml declares its file: a key of its own, which set leaves
alone), and nothing at all, before any prompt, while a copy's file holds
values that are not the source's (typed in by hand) or another file of the
environment already holds the same Secret (two Flux Kustomizations would
apply it, each over the other).

Run by mainbus with MAINBUS_ENV (its -e, never a default), SOPS and AGE_KEY
in the environment. It works in the environment's data root, which
bin/mainbus locate names (its environment repository): FILE is relative to
it.

Why the editor is fixed (the incident in https://docs.hardstaq.com/mainbus/secrets.html): `sops edit` writes
the plaintext to a temporary file, runs the editor and, once the editor
exits, compares the file. An editor that returns at once (a GUI editor
launched in the background) makes sops see no change and delete the file
while the editor still has it open; the editor then saves the plaintext
anew, wherever it likes, with its own permissions. So the targets use only
nvim, vim or vi, in that order, which block in the terminal, and ignore the
caller's EDITOR, VISUAL and SOPS_EDITOR. The editor is passed to sops as
SOPS_EDITOR for that one call (sops 3.13.3 cmd/sops/edit.go: SOPS_EDITOR,
else EDITOR, split with shlex), so the operator's EDITOR stays as it is. vim
and nvim run without swap file, without shada/viminfo, without undo file and
without backup copies: nothing of the buffer is written outside the file
sops reads back.

sops creates its temporary directory with os.MkdirTemp("", ""), that is under
$TMPDIR. The targets point TMPDIR at a fresh private directory (mode 0700,
under $XDG_RUNTIME_DIR, a per-user tmpfs, when there is one), check after
sops exits that nothing is left in it, overwrite and delete whatever is,
and remove it.
"""

import argparse
import getpass
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

# The resolver (scripts/mainbus_locate.py,
# https://docs.hardstaq.com/mainbus/environments.html): run with python
# -I, so its directory is put on the path by hand.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mainbus_locate  # noqa: E402

SKELETON_KEY, SKELETON_VALUE = "key", "change-me"
# In order of preference. vi gets no options: it may be nvi or busybox.
HARDENED = ["-n", "-i", "NONE", "-c", "set noundofile nobackup nowritebackup"]
EDITORS = [("nvim", HARDENED), ("vim", HARDENED), ("vi", [])]
# Kubernetes Secret keys.
KEY_NAME = re.compile(r"[-._a-zA-Z0-9]+")
# sops exit code when the file did not change (cmd/sops/codes).
SOPS_UNCHANGED = 200


class Refused(Exception):
    pass


def env_name():
    env = os.environ.get("MAINBUS_ENV", "")
    if not env:
        raise Refused("no environment: mainbus secret-... -e <name>")
    return env


def enter_data_root():
    """The environment's data root becomes the working directory: its
    .sops.yaml, clusters/ and environments/ are there."""
    try:
        os.chdir(mainbus_locate.locate(env_name(), live=True)["data_root"])
    except mainbus_locate.Refused as e:
        raise Refused(str(e)) from e


def sops_base():
    sops, key = os.environ.get("SOPS", ""), os.environ.get("AGE_KEY", "")
    if not (sops and os.access(sops, os.X_OK) and key and Path(key).is_file()):
        raise Refused(f"No pinned sops or no age key for {env_name()}: mainbus secrets-init")
    return [sops, "--config", ".sops.yaml"]


def sops_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("EDITOR", "VISUAL", "SOPS_EDITOR")}
    env["SOPS_AGE_KEY_FILE"] = os.environ["AGE_KEY"]
    env.update(extra)
    return env


def resolve_editor():
    """The editor command for sops, or Refused. MAINBUS_TEST_EDITOR_PATH
    replaces PATH for this lookup only (tests): it never adds an editor."""
    path = os.environ.get("MAINBUS_TEST_EDITOR_PATH", os.environ.get("PATH", ""))
    for name, options in EDITORS:
        found = shutil.which(name, path=path)
        if found:
            return shlex.join([found, *options])
    raise Refused(
        "No terminal editor for the secret targets: they need nvim, vim or vi (tried in that order) "
        "and ignore EDITOR, VISUAL and SOPS_EDITOR. Install one (sudo pacman -S vim, or "
        "scripts/prepare-workstation.sh) and retry. https://docs.hardstaq.com/mainbus/secrets.html explains why.")


def check_file(file, must_exist):
    env = env_name()
    if not (file.startswith(f"clusters/{env}/") and file.endswith(".sops.yaml")) or ".." in Path(file).parts:
        # --file of another environment while -e is the default or a typo:
        # name the -e it needs, never act on another environment.
        parts = Path(file).parts
        other = parts[1] if len(parts) > 2 and parts[0] == "clusters" and parts[1] != env else ""
        hint = (f" (it is environment {other}'s: -e {other})"
                if other and Path("environments", other, "inventory", "environment.yml").is_file() else "")
        raise Refused(f"--file must be clusters/{env}/<path>/<name>.sops.yaml, got {file!r}{hint}")
    if must_exist and not Path(file).is_file():
        raise Refused(f"{file} does not exist: mainbus secret-new or mainbus secret-set")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def decrypt(file):
    """The decrypted Secret as a dict, or Refused. Never printed."""
    p = subprocess.run([*sops_base(), "decrypt", "--output-type", "json", file],
                       capture_output=True, env=sops_env(), check=False)
    if p.returncode != 0:
        raise Refused(f"{file} does not decrypt: {p.stderr.decode(errors='replace').strip()}")
    return json.loads(p.stdout)


def secret_keys(doc):
    return [*(doc.get("data") or {}), *(doc.get("stringData") or {})]


def shred_tree(top):
    """Overwrites and deletes every file under top; returns their paths."""
    found = []
    for root, dirs, files in os.walk(top, topdown=False):
        for f in files:
            p = os.path.join(root, f)
            found.append(p)
            try:
                if not os.path.islink(p) and stat.S_ISREG(os.lstat(p).st_mode):
                    size = os.path.getsize(p)
                    with open(p, "r+b") as fh:
                        fh.write(b"\0" * size)
                        fh.flush()
                        os.fsync(fh.fileno())
            finally:
                os.unlink(p)
        for d in dirs:
            os.rmdir(os.path.join(root, d))
    return found


def private_tmpdir():
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not (base and os.path.isdir(base) and os.access(base, os.W_OK)):
        base = None
    return tempfile.mkdtemp(prefix="mainbus-sops-", dir=base)


def sops_edit(file):
    """Runs sops edit with the fixed editor in a private TMPDIR. Returns sops'
    exit code; warns about (and removes) anything left behind."""
    editor = resolve_editor()
    tmp = private_tmpdir()
    print(f"Editing {file} with {editor.split()[0]} (sops decrypts into {tmp}, removed afterwards).",
          file=sys.stderr)
    try:
        rc = subprocess.run([*sops_base(), "edit", file], env=sops_env(SOPS_EDITOR=editor, TMPDIR=tmp),
                            check=False).returncode
    finally:
        left = shred_tree(tmp)
        os.rmdir(tmp)
    if left:
        print("WARNING: files were left in sops' private temporary directory after the edit; they were "
              "overwritten and deleted:\n  " + "\n  ".join(left), file=sys.stderr)
    return rc


def cmd_editor(_args):
    print(resolve_editor())


def cmd_new(args):
    file, ns = args.file, args.namespace
    check_file(file, must_exist=False)
    if not ns:
        raise Refused("--namespace is required")
    if os.path.exists(file):
        raise Refused(f"{file} exists: mainbus secret-edit --file {file}, or mainbus secret-set --file {file} --force")
    resolve_editor()  # refuse before anything is written
    name = Path(file).name.removesuffix(".sops.yaml")
    skeleton = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns},
                "type": "Opaque", "stringData": {SKELETON_KEY: SKELETON_VALUE}}
    encrypt_to(file, skeleton)
    before = sha256(file)
    try:
        rc = sops_edit(file)
    except BaseException:
        if sha256(file) == before:
            os.unlink(file)  # an untouched skeleton is never left behind
        raise
    if sha256(file) == before:
        os.unlink(file)
        raise Refused(
            f"The edit did not reach {file} (sops exit {rc}: the editor exited without a saved change). "
            "The skeleton was removed; nothing is left to commit. Run mainbus secret-new again, or use "
            "mainbus secret-set, which needs no editor.")
    if rc != 0:
        raise Refused(f"sops edit failed (exit {rc}); {file} was changed, check it with mainbus secret-edit")
    doc = decrypt(file)
    if (doc.get("stringData") or {}).get(SKELETON_KEY) == SKELETON_VALUE:
        raise Refused(f"The edit did not reach {file}: it still holds the skeleton's "
                      f"'{SKELETON_KEY}: {SKELETON_VALUE}'. Fix it with mainbus secret-edit --file {file}.")
    keys = secret_keys(doc)
    if not keys:
        raise Refused(f"{file} has no key in data or stringData: mainbus secret-edit --file {file}")
    print(f"ok: {file} decrypts and holds {', '.join(keys)}. git add it, commit and push.")


def cmd_edit(args):
    file = args.file
    check_file(file, must_exist=True)
    before = sha256(file)
    rc = sops_edit(file)
    if sha256(file) == before:
        raise Refused(f"No change reached {file} (sops exit {rc}). If you saved a change, it is not in the "
                      "file: edit again, or replace the values with mainbus secret-set --force.")
    if rc != 0:
        raise Refused(f"sops edit failed (exit {rc})")
    keys = secret_keys(decrypt(file))
    if not keys:
        raise Refused(f"{file} has no key in data or stringData")
    print(f"ok: {file} decrypts and holds {', '.join(keys)}. git add it, commit and push.")


def typed_declaration(file):
    """The typed_secrets.yml entry for file in the environment, if any."""
    import yaml  # the project's environment (uv run); only needed here

    env = env_name()
    for f in sorted(Path("environments", env, "inventory").rglob("typed_secrets.yml")):
        for t in (yaml.safe_load(f.read_text()) or {}).get("mainbus_typed_secrets", []):
            if f"clusters/{env}/secrets/{t['file']}" == file:
                return t
    return None


def parse_keys(spec):
    keys = {}
    for item in spec.split():
        name, sep, literal = item.partition("=")
        if not KEY_NAME.fullmatch(name):
            raise Refused(f"invalid key name {name!r} (letters, digits, '-', '_', '.')")
        if name in keys:
            raise Refused(f"key {name} given twice")
        keys[name] = literal if sep else None
    if not keys:
        raise Refused('--keys is required, e.g. --keys "RELAYHOST_USERNAME=me@example.com RELAYHOST_PASSWORD"')
    return keys


def read_value(key):
    if sys.stdin.isatty():
        value = getpass.getpass(f"{key} (hidden): ")
    else:  # piped, e.g. from a password manager: one line per key
        value = sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    if not value:
        raise Refused(f"no value for {key}: nothing written")
    if any(ord(c) < 32 and c != "\t" for c in value):
        raise Refused(f"the value for {key} contains control characters: nothing written")
    print(f"  {key}: {len(value)} characters", file=sys.stderr)
    return value


def encrypt_to(file, doc):
    """Encrypts doc from stdin to file (through file.tmp, ciphertext only)."""
    Path(file).parent.mkdir(parents=True, exist_ok=True)
    tmp = f"{file}.tmp"
    with open(tmp, "wb") as out:
        p = subprocess.run([*sops_base(), "encrypt", "--filename-override", file, "--input-type", "json",
                            "--output-type", "yaml", "/dev/stdin"],
                           input=json.dumps(doc).encode(), stdout=out, stderr=subprocess.PIPE,
                           env=sops_env(), check=False)
    if p.returncode != 0:
        os.unlink(tmp)
        raise Refused(f"sops encrypt failed: {p.stderr.decode(errors='replace').strip()}")
    os.replace(tmp, file)


CODE_ROOT = Path(__file__).resolve().parents[1]
SHARED_GENERATED = CODE_ROOT / "ansible/inventory/group_vars/hypervisor/generated_secrets.yml"


def generated_declaration():
    """mainbus_generated_secrets as mainbus secrets-init sees it for the
    environment: its own copy in its inventory's group_vars/hypervisor/,
    else the code's shared one."""
    import yaml  # the project's environment (uv run); only needed here

    for f in sorted(Path("environments", env_name(), "inventory", "group_vars", "hypervisor").glob("*.yml")):
        doc = yaml.safe_load(f.read_text()) or {}
        if "mainbus_generated_secrets" in doc:
            return doc["mainbus_generated_secrets"] or []
    return (yaml.safe_load(SHARED_GENERATED.read_text()) or {}).get("mainbus_generated_secrets") or []


def copies_of(namespace, name):
    """The declared entries whose keys copy from the Secret namespace/name."""
    prefix = f"{namespace}/{name}/"
    return [e for e in generated_declaration()
            if any(isinstance(v, dict) and str(v.get("copy", "")).startswith(prefix)
                   for v in (e.get("data") or {}).values())]


def secrets_held():
    """{(namespace, name): {file, ...}} of every SOPS file in the
    environment's clusters/<env>/secrets/: the metadata is not encrypted
    (encrypted_regex: data and stringData only), so nothing is decrypted."""
    import yaml  # the project's environment (uv run); only needed here

    held = {}
    for f in sorted(Path("clusters", env_name(), "secrets").rglob("*.sops.yaml")):
        try:
            meta = (yaml.safe_load(f.read_text()) or {}).get("metadata") or {}
        except (yaml.YAMLError, AttributeError):
            continue
        if meta.get("name") and meta.get("namespace"):
            held.setdefault((meta["namespace"], meta["name"]), set()).add(str(f))
    return held


def refuse_duplicate(held, namespace, name, file):
    """Refused when a file other than file already holds namespace/name."""
    others = sorted(held.get((namespace, name), set()) - {file})
    if others:
        raise Refused(f"{', '.join(others)} already holds the Secret {namespace}/{name}, which {file} would hold"
                      " too: two Flux Kustomizations would apply it, each over the other. Keep one file (delete"
                      " the other, or declare that one in typed_secrets.yml); nothing written")


def plan_copies(file, namespace, name):
    """The copies of namespace/name that set rewrites, checked before any
    prompt: a copy the environment types in is left alone (said so), and
    set refuses while a copy's file holds values that are not the source's,
    or another file holds the copy's Secret."""
    held = secrets_held()
    refuse_duplicate(held, namespace, name, file)
    planned, old = [], None
    for e in copies_of(namespace, name):
        f = f"clusters/{env_name()}/secrets/{e['file']}"
        if typed_declaration(f):
            print(f"note: {f} is declared in typed_secrets.yml, a key of its own: not rewritten as a copy of"
                  f" {namespace}/{name} (mainbus secret-set it on its own)", file=sys.stderr)
            continue
        refuse_duplicate(held, e["namespace"], e["name"], f)
        if os.path.exists(f):
            if old is None:
                old = (decrypt(file).get("stringData") or {}) if os.path.exists(file) else {}
            have = decrypt(f).get("stringData") or {}
            copied = {k: v["copy"].split("/", 2)[2] for k, v in e["data"].items() if "copy" in v}
            if any(k not in have or src not in old or have[k] != old[src] for k, src in copied.items()):
                raise Refused(f"{f} holds values that are not those of {file}, so it is no copy of it any more"
                              " (a key of its own?): declare it in typed_secrets.yml to keep it, or delete it to"
                              " have it copied; nothing written")
        planned.append(e)
    return planned


def write_copies(namespace, name, data, planned):
    """Writes the planned copies of namespace/name with the values just
    written."""
    for e in planned:
        f = f"clusters/{env_name()}/secrets/{e['file']}"
        vals = {}
        for k, v in e["data"].items():
            if "value" in v:
                vals[k] = v["value"]
            else:
                src = v["copy"].split("/", 2)[2]
                if src not in data:
                    raise Refused(f"{f} copies {v['copy']}, which {namespace}/{name} does not hold: nothing"
                                  " written for it")
                vals[k] = data[src]
        meta = {"name": e["name"], "namespace": e["namespace"]}
        if e.get("labels"):
            meta["labels"] = dict(e["labels"])
        doc = {"apiVersion": "v1", "kind": "Secret", "metadata": meta, "type": e.get("type", "Opaque"),
               "stringData": vals}
        encrypt_to(f, doc)
        back = decrypt(f)
        if back.get("stringData") != vals or back.get("metadata") != meta:
            raise Refused(f"{f} does not decrypt to the copied values: check it with mainbus secret-edit")
        print(f"ok: {f}, its copy in {e['namespace']}, encrypted with {', '.join(vals)}. git add it too.")


def cmd_set(args):
    file = args.file
    check_file(file, must_exist=False)
    decl = typed_declaration(file)
    ns = args.namespace or (decl or {}).get("namespace")
    name = args.name or (decl or {}).get("name") or Path(file).name.removesuffix(".sops.yaml")
    if not ns:
        raise Refused("--namespace is required (or declare the file in typed_secrets.yml)")
    if Path(file).name != f"{name}.sops.yaml":
        raise Refused(f"the file must be named after the Secret: {name}.sops.yaml")
    keys = parse_keys(args.keys) if args.keys else {k: None for k in (decl or {}).get("keys", [])}
    if not keys:
        raise Refused('--keys is required, e.g. --keys "USERNAME=me@example.com PASSWORD"')
    if decl and set(keys) != set(decl["keys"]):
        raise Refused(f"typed_secrets.yml declares {file} with keys {decl['keys']}, not {sorted(keys)}")
    if os.path.exists(file) and not args.force:
        raise Refused(f"{file} exists: --force replaces every value in it")
    sops_base()  # refuse before prompting
    planned = plan_copies(file, ns, name)
    print(f"Secret {ns}/{name} -> {file}. Values are not echoed.", file=sys.stderr)
    data = {k: (v if v is not None else read_value(k)) for k, v in keys.items()}
    doc = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns},
           "type": "Opaque", "stringData": data}
    encrypt_to(file, doc)
    back = decrypt(file)
    if back.get("stringData") != data or back.get("metadata") != doc["metadata"]:
        raise Refused(f"{file} does not decrypt to what was entered: check it with mainbus secret-edit")
    print(f"ok: {file} encrypted with {', '.join(data)}. git add it, commit and push.")
    write_copies(ns, name, data, planned)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("editor").set_defaults(fn=cmd_editor)
    p = sub.add_parser("new")
    p.add_argument("file")
    p.add_argument("namespace", nargs="?", default="")
    p.set_defaults(fn=cmd_new)
    p = sub.add_parser("edit")
    p.add_argument("file")
    p.set_defaults(fn=cmd_edit)
    p = sub.add_parser("set")
    p.add_argument("file")
    p.add_argument("--namespace", default="")
    p.add_argument("--name", default="")
    p.add_argument("--keys", default="")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_set)
    args = ap.parse_args()
    try:
        if args.cmd != "editor":
            enter_data_root()
        args.fn(args)
    except Refused as e:
        print(f"{Path(sys.argv[0]).name}: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\ninterrupted: nothing written", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
