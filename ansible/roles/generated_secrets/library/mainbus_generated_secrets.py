#!/usr/bin/python
# -*- coding: utf-8 -*-
"""Create the SOPS-encrypted Secrets an environment declares, once.

Part of `mainbus secrets-init` (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets). Reads the
declaration mainbus_generated_secrets, and for every file that does not exist
yet renders the Secret in memory, pipes it through the pinned sops and writes
only the ciphertext. Existing files are never rewritten or rotated, and read
only as the source of a copy (below).

Each entry's `file` is relative to the environment's secrets directory,
clusters/<environment>/secrets/, as <component>/<name>.sops.yaml: the same
declaration works for any environment, and the module resolves it for the one
it runs for (secret_path).

Files whose values depend on each other (a template that reuses another
file's value) form a group. A group is generated together or not at all: if
some of its files exist and others do not, the module fails instead of
creating a file whose shared value would not match.

A file may copy another Secret's values instead (copy: <namespace>/<name>/<key>,
every key of the entry but literals, from one Secret): the same value in
another namespace, where a workload cannot read across. Generated together
with its source when neither exists; copied from the source's file, which
the run decrypts with the environment's age key, when the source exists or
is typed in. A copy of a typed Secret not typed yet waits (the result's
waiting): the next run, once it is typed, writes it. Never rewritten
afterwards: `mainbus secret-set` of the source rewrites its copies
(scripts/secret.py), anything else means deleting the copy and running
again.

A file the environment declares in typed_secrets.yml is never generated, even
when the shared declaration has it (without_typed): the typed declaration
wins. A file the provider must issue (required_typed: on hcloud the backup
store's key and Loki's logs-store, which Hetzner Object Storage issues per
project) fails the run while it is not typed, before anything is written.

A file is never created for a Secret another file of the environment
already holds (duplicates): two Flux Kustomizations would apply the same
Secret, each over the other. The metadata of a SOPS file is not encrypted,
so the run reads it from every file under clusters/<env>/secrets/ without
decrypting (held).

The pure functions (validate, without_typed, secret_path, plan, duplicates, resolve, render) take no
Ansible state,
so tests/render/validate.py imports them to check the declaration offline.
"""

from __future__ import annotations

import base64
import os
import re
import secrets as rnd
import string
import subprocess
import tempfile

import yaml
from ansible.module_utils.basic import AnsibleModule

DOCUMENTATION = r"""
module: mainbus_generated_secrets
short_description: Create missing SOPS-encrypted Secrets from a declaration
description:
  - Renders each declared Secret whose file is missing, encrypts it with sops
    from stdin and writes the ciphertext. Never touches an existing file.
options:
  root: {description: Repository root., type: path, required: true}
  environment: {description: Environment name; files resolve under clusters/<environment>/secrets/., type: str, required: true}
  secrets: {description: The declaration (mainbus_generated_secrets); each file is relative to clusters/<environment>/secrets/., type: list, elements: dict, required: true}
  sops: {description: Path of the pinned sops binary., type: path, required: true}
  sops_config: {description: Path of .sops.yaml., type: path, required: true}
  typed: {description: Files the environment declares in typed_secrets.yml (mainbus_typed_secrets); never generated, even when the declaration has them., type: list, elements: str, default: []}
  required_typed: {description: Files that must be typed in on this provider, each with why; the run fails while one is declared here but not typed., type: dict, default: {}}
  age_key: {description: The environment's age key, to read the source of a copy that exists already., type: path, default: ""}
"""

ENTRY_KEYS = {"file", "name", "namespace", "type", "labels", "data"}
GENERATORS = {"password", "hex", "base64", "base64url"}


def argon2id(text):
    """Argon2id PHC string of text, with a fresh random salt.

    The parameters are those of `vaultwarden hash` (its default "bitwarden"
    preset): 64 MiB of memory, 3 iterations, 4 lanes, 32-byte salt and
    output. The PHC string carries them, so a verifier reads them from it.
    cryptography is a dependency of ansible-core, so it is always present
    where this module runs (the controller's Python)."""
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

    kdf = Argon2id(salt=rnd.token_bytes(32), length=32, iterations=3, lanes=4, memory_cost=65540)
    return kdf.derive_phc_encoded(text.encode())


# A template may name one of these to store a one-way hash of its expansion
# instead of the expansion itself (for software that takes a hash, such as
# Vaultwarden's ADMIN_TOKEN). The clear value stays in the key it refers to.
HASHES = {"argon2id": argon2id}
# Secret names are DNS subdomains; keep to the label subset used everywhere.
NAME = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
KEY = re.compile(r"^[-._a-zA-Z0-9]+$")
# An entry's file, relative to clusters/<environment>/secrets/. A component
# directory and a file name, both names: no "..", no "/" at the start, no
# deeper directories, so it cannot leave the environment's secrets directory.
FILE = re.compile(NAME + r"/(" + NAME + r")\.sops\.yaml")
REF = re.compile(r"\$\{(" + NAME + r")/(" + NAME + r")/([-._a-zA-Z0-9]+)\}")
# A copy names one key of another Secret: <namespace>/<name>/<key>.
COPY = re.compile(r"(" + NAME + r")/(" + NAME + r")/([-._a-zA-Z0-9]+)")
ALNUM = string.ascii_letters + string.digits


def entry_id(entry):
    return f"{entry.get('namespace')}/{entry.get('name')}"


def secrets_dir(environment):
    """The directory every file of an environment's declaration is relative to."""
    return f"clusters/{environment}/secrets"


def secret_path(entry, environment):
    """The entry's file, relative to the repository root, for an environment.
    Only meaningful for a declaration that validate() accepts."""
    return f"{secrets_dir(environment)}/{entry['file']}"


def validate_file(f, name, environment):
    """Problems with an entry's file: <component>/<name>.sops.yaml under
    clusters/<environment>/secrets/, nothing else."""
    base = secrets_dir(environment)
    if not f.endswith(".sops.yaml"):
        return [f"file {f} must end in .sops.yaml"]
    if f.startswith("clusters/"):
        return [f"file {f} carries the environment's path; files are relative to {base}/ "
                f"(clusters/<environment>/secrets/), so write <component>/<name>.sops.yaml, "
                f"for example {f.split('/secrets/', 1)[-1]}"]
    if f.startswith("/"):
        return [f"file {f} is absolute; it must be <component>/<name>.sops.yaml, relative to {base}/"]
    if ".." in f.split("/"):
        return [f"file {f} contains '..'; it must stay inside {base}/"]
    m = FILE.fullmatch(f)
    if not m:
        return [f"file {f} must be <component>/<name>.sops.yaml (lower-case names, one directory), "
                f"relative to {base}/"]
    if m.group(1) != name:
        return [f"file {f} must be named after the Secret ({name}.sops.yaml)"]
    return []


def refs(template):
    """(id, key) pairs a template refers to, in order."""
    return [(f"{m.group(1)}/{m.group(2)}", m.group(3)) for m in REF.finditer(template)]


def copy_ref(spec):
    """(id, key) a copy spec names, or None for any other spec."""
    m = COPY.fullmatch(spec["copy"]) if isinstance(spec, dict) and isinstance(spec.get("copy"), str) else None
    return (f"{m.group(1)}/{m.group(2)}", m.group(3)) if m else None


def links(spec):
    """(id, key) pairs a spec takes its value from: a template's references
    or a copy's source."""
    if not isinstance(spec, dict):
        return []
    if isinstance(spec.get("template"), str):
        return refs(spec["template"])
    return [copy_ref(spec)] if copy_ref(spec) else []


def copy_source(entry):
    """The id of the Secret an entry copies from, or None when it copies
    nothing (validate() allows one source per entry)."""
    ids = {rid for spec in (entry.get("data") or {}).values() if copy_ref(spec) for rid, _ in [copy_ref(spec)]}
    return next(iter(ids)) if len(ids) == 1 else None


def validate(declaration, environment):
    """Every problem in the declaration, as readable messages."""
    errors = []
    if not isinstance(declaration, list):
        return ["mainbus_generated_secrets must be a list"]
    ids, files = {}, set()
    for i, e in enumerate(declaration):
        where = f"entry {i}"
        if not isinstance(e, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        where = f"entry {i} ({entry_id(e)})"
        unknown = set(e) - ENTRY_KEYS
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)}")
        for k in ("file", "name", "namespace", "data"):
            if k not in e:
                errors.append(f"{where}: missing {k}")
        name, ns, f = e.get("name"), e.get("namespace"), e.get("file")
        for label, v in (("name", name), ("namespace", ns)):
            if v is not None and not (isinstance(v, str) and re.fullmatch(NAME, v)):
                errors.append(f"{where}: {label} {v!r} is not a valid Kubernetes name")
        if f is not None and not isinstance(f, str):
            errors.append(f"{where}: file must be a string")
        if isinstance(f, str):
            errors += [f"{where}: {msg}" for msg in validate_file(f, name, environment)]
            if f in files:
                errors.append(f"{where}: file {f} is declared twice")
            files.add(f)
        if entry_id(e) in ids:
            errors.append(f"{where}: Secret {entry_id(e)} is declared twice")
        ids[entry_id(e)] = e
        if "type" in e and not isinstance(e["type"], str):
            errors.append(f"{where}: type must be a string")
        labels = e.get("labels", {})
        if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                   for k, v in labels.items()):
            errors.append(f"{where}: labels must map strings to strings (quote \"true\")")
        data = e.get("data")
        if data is not None and (not isinstance(data, dict) or not data):
            errors.append(f"{where}: data must be a non-empty mapping")
            continue
        for key, spec in (data or {}).items():
            errors += [f"{where}, key {key}: {msg}" for msg in validate_spec(key, spec)]
    # References point at declared keys, and templates do not loop. A copy
    # copies every key of its entry but literals, from one Secret that is
    # no copy itself.
    for e in declaration:
        if not isinstance(e, dict) or not isinstance(e.get("data"), dict):
            continue
        for key, spec in e["data"].items():
            for rid, rkey in links(spec):
                target = ids.get(rid)
                if target is None or not isinstance(target.get("data"), dict) or rkey not in target["data"]:
                    errors.append(f"{entry_id(e)}, key {key}: refers to ${{{rid}/{rkey}}}, which is not declared")
                elif copy_ref(spec) and any(copy_ref(t) for t in target["data"].values()):
                    errors.append(f"{entry_id(e)}, key {key}: copies {rid}, which is a copy itself; copy its source")
        specs = [v for v in e["data"].values() if isinstance(v, dict)]
        if any(copy_ref(v) for v in specs):
            if not all(copy_ref(v) or "value" in v for v in specs):
                errors.append(f"{entry_id(e)}: an entry that copies copies every key but literals (value)")
            elif copy_source(e) is None:
                errors.append(f"{entry_id(e)}: copies from more than one Secret; copy from one")
            elif copy_source(e) == entry_id(e):
                errors.append(f"{entry_id(e)}: copies from itself")
    if not errors:
        try:
            resolve(declaration, lambda spec: "x")
        except ValueError as ex:
            errors.append(str(ex))
    return errors


def validate_spec(key, spec):
    if not KEY.match(str(key)):
        return [f"{key!r} is not a valid Secret key"]
    if not isinstance(spec, dict) or len(set(spec) & {"value", "generate", "template", "copy"}) != 1:
        return ["needs exactly one of value (a literal that is not secret), generate, template, copy"]
    if "copy" in spec:
        if set(spec) != {"copy"} or not copy_ref(spec):
            return ["copy must be <namespace>/<name>/<key> of another declared Secret, alone"]
    elif "value" in spec:
        if set(spec) != {"value"} or not isinstance(spec["value"], str):
            return ["value must be a string, alone"]
    elif "template" in spec:
        if set(spec) - {"template", "hash"} or not isinstance(spec["template"], str):
            return ["template must be a string, alone or with hash"]
        if "hash" in spec and spec["hash"] not in HASHES:
            return [f"hash must be one of {sorted(HASHES)}"]
        if not refs(spec["template"]):
            return ["template refers to nothing; use value for a literal"]
        if "${" in REF.sub("", spec["template"]):
            return ["template has a ${...} that is not ${<namespace>/<name>/<key>}"]
    else:
        g = spec["generate"]
        if g not in GENERATORS:
            return [f"generate must be one of {sorted(GENERATORS)}"]
        size = "length" if g == "password" else "bytes"
        if set(spec) - {"generate", size}:
            return [f"generate: {g} takes only {size}"]
        n = spec.get(size, 32)
        if not isinstance(n, int) or isinstance(n, bool) or not 16 <= n <= 256:
            return [f"{size} must be an integer from 16 to 256"]
    return []


def generate(spec):
    """A fresh random value for a generate spec (secrets module, CSPRNG)."""
    g = spec["generate"]
    if g == "password":
        # Letters and digits only: safe in URLs, INI files, shells and YAML.
        return "".join(rnd.choice(ALNUM) for _ in range(spec.get("length", 32)))
    raw = rnd.token_bytes(spec.get("bytes", 32))
    if g == "hex":
        return raw.hex()
    if g == "base64":
        return base64.b64encode(raw).decode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def resolve(entries, gen=generate, read=None):
    """{id: {key: value}} for the given entries: literals, fresh values, then
    templates, each reference replaced by the value it names (and hashed, if
    the template asks for it), and copies, the value they name. A copy whose
    source is not among the entries takes it from read(id), the source's
    stringData (decrypted from its file)."""
    values, templates = {}, {}
    for e in entries:
        vals = values.setdefault(entry_id(e), {})
        for key, spec in e["data"].items():
            if "value" in spec:
                vals[key] = spec["value"]
            elif "generate" in spec:
                vals[key] = gen(spec)
            else:
                templates[(entry_id(e), key)] = spec

    read_cache = {}

    def expand(node, stack):
        if node in stack:
            chain = " -> ".join(f"{i}/{k}" for i, k in (*stack, node))
            raise ValueError(f"templates refer to each other in a loop: {chain}")
        rid, rkey = node
        if rkey in values.get(rid, {}):
            return values[rid][rkey]
        if node not in templates:
            if read is None or rid in values:
                raise ValueError(f"${{{rid}/{rkey}}} is not part of this group")
            if rid not in read_cache:
                read_cache[rid] = read(rid) or {}
            if rkey not in read_cache[rid]:
                raise ValueError(f"{rid} has no key {rkey} to copy")
            return read_cache[rid][rkey]
        spec = templates[node]
        if "copy" in spec:
            out = expand(copy_ref(spec), (*stack, node))
            values[rid][rkey] = out
            return out
        out = REF.sub(lambda m: expand((f"{m.group(1)}/{m.group(2)}", m.group(3)), (*stack, node)),
                      spec["template"])
        if "hash" in spec:
            out = HASHES[spec["hash"]](out)
        values[rid][rkey] = out
        return out

    for node in templates:
        expand(node, ())
    return values


def groups(entries):
    """Entries linked by references, transitively: each group is generated
    as a whole."""
    parent = {entry_id(e): entry_id(e) for e in entries}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in entries:
        for spec in e["data"].values():
            for rid, _ in links(spec):
                if rid in parent:
                    parent[find(entry_id(e))] = find(rid)
    out = {}
    for e in entries:
        out.setdefault(find(entry_id(e)), []).append(e)
    return list(out.values())


def plan(entries, environment, exists, full=None):
    """(to_create, existing, errors, waiting): which groups to generate,
    given a predicate telling whether a file (relative to the repository
    root) exists. Files in existing, errors and waiting are relative to the
    root. full: the declaration before without_typed (default entries),
    where the source of a copy of a typed Secret is found.

    A copy whose source file exists, or whose source is typed in, is a
    group of its own, copied from that file (resolve's read); while a typed
    source does not exist yet the copy waits."""
    create, present, errors, waiting = [], [], [], []
    kept = {entry_id(e) for e in entries}
    source_of = {entry_id(e): e for e in (full if full is not None else entries)}
    linked = []
    for e in entries:
        src = copy_source(e)
        if src is None or (src in kept and not exists(secret_path(source_of[src], environment))):
            linked.append(e)
            continue
        f = secret_path(e, environment)
        if exists(f):
            present.append(f)
        elif exists(secret_path(source_of[src], environment)):
            create.append([e])
        else:
            waiting.append(f)
    for group in groups(linked):
        paths = [secret_path(e, environment) for e in group]
        have = [f for f in paths if exists(f)]
        missing = [f for f in paths if not exists(f)]
        if not missing:
            present += have
        elif not have:
            create.append(group)
        else:
            errors.append(
                "These files share generated values, but only some exist. Missing: "
                + ", ".join(missing) + ". Existing: " + ", ".join(have) + ". Generating only the missing "
                "ones would give them values that do not match. Either delete the existing ones too, if "
                "nothing uses them yet, and run again so the group is generated together; or create the "
                "missing ones by hand (mainbus secret-new), copying the shared values from "
                "`sops decrypt` of the existing ones. See https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets.")
    return create, present, errors, waiting


def duplicates(create, environment, held):
    """Errors for the groups to create whose Secret (namespace/name) a file
    other than its own already holds. held: {(namespace, name): {file}} of
    the files that exist, relative to the repository root."""
    errors = []
    for e in (e for g in create for e in g):
        f = secret_path(e, environment)
        others = sorted(set(held.get((e["namespace"], e["name"]), ())) - {f})
        if others:
            errors.append(f"{f} would hold the Secret {entry_id(e)}, which {', '.join(others)} already holds: two"
                          " Flux Kustomizations would apply it, each over the other. Keep one file: declare the"
                          " existing one in typed_secrets.yml at the declared path (a value of its own), or delete"
                          " it so the run writes the declared one; nothing written.")
    return errors


def held_secrets(root, environment):
    """{(namespace, name): {file}} of the SOPS files under the environment's
    secrets directory, from their metadata, which SOPS leaves in clear."""
    held = {}
    top = os.path.join(root, secrets_dir(environment))
    for dirpath, _dirs, names in os.walk(top):
        for n in sorted(names):
            if not n.endswith(".sops.yaml"):
                continue
            path = os.path.join(dirpath, n)
            try:
                with open(path, encoding="utf-8") as fh:
                    meta = (yaml.safe_load(fh) or {}).get("metadata") or {}
            except (OSError, yaml.YAMLError, AttributeError):
                continue
            if isinstance(meta, dict) and meta.get("name") and meta.get("namespace"):
                held.setdefault((meta["namespace"], meta["name"]), set()).add(os.path.relpath(path, root))
    return held


def without_typed(declaration, typed, required=None):
    """(entries, errors): the declaration without the entries whose file the
    environment types in (typed_secrets.yml), which a run never generates:
    a typed declaration wins over the shared generated one. errors: a file
    of required (file: why) that is not typed, so a run would generate
    random values where the provider issues the real ones, and a template
    left referring to a typed entry, whose value a run cannot read."""
    typed = set(typed or [])
    required = required or {}
    gone = {entry_id(e) for e in declaration if e.get("file") in typed}
    kept = [e for e in declaration if e.get("file") not in typed]
    errors = [f"{f} must be typed in, never generated: {why} Declare it in the environment's"
              f" typed_secrets.yml (environments/<env>/inventory/group_vars/hypervisor/) and write it"
              f" with mainbus secret-set --file clusters/<env>/secrets/{f} (https://docs.hardstaq.com/mainbus/secrets.html#adding-a-secret)."
              for f, why in sorted(required.items()) if f not in typed]
    for e in kept:
        for key, spec in (e.get("data") or {}).items():
            if isinstance(spec, dict) and isinstance(spec.get("template"), str):
                errors += [f"{entry_id(e)}, key {key}: refers to ${{{rid}/{rkey}}}, which typed_secrets.yml"
                           " declares, so it is typed in and cannot be read here"
                           for rid, rkey in refs(spec["template"]) if rid in gone]
    return kept, errors


def render(entry, vals):
    """The Secret manifest, as YAML text. Only ever held in memory."""
    meta = {"name": entry["name"], "namespace": entry["namespace"]}
    if entry.get("labels"):
        meta["labels"] = dict(entry["labels"])
    doc = {"apiVersion": "v1", "kind": "Secret", "metadata": meta, "type": entry.get("type", "Opaque"),
           "stringData": {k: vals[k] for k in entry["data"]}}
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)


def encrypted(text):
    doc = yaml.safe_load(text)
    return (isinstance(doc, dict) and isinstance(doc.get("sops"), dict) and "mac" in doc["sops"]
            and all(isinstance(v, str) and v.startswith("ENC[") for v in (doc.get("stringData") or {}).values()))


def main():
    module = AnsibleModule(
        argument_spec={
            "root": {"type": "path", "required": True},
            "environment": {"type": "str", "required": True},
            "secrets": {"type": "list", "elements": "dict", "required": True},
            "sops": {"type": "path", "required": True},
            "sops_config": {"type": "path", "required": True},
            "typed": {"type": "list", "elements": "str", "default": []},
            "required_typed": {"type": "dict", "default": {}},
            "age_key": {"type": "path", "default": ""},
        },
        supports_check_mode=True,
    )
    p = module.params
    root, declaration, env = p["root"], p["secrets"], p["environment"]

    errors = validate(declaration, env)
    if errors:
        module.fail_json(msg="mainbus_generated_secrets is invalid: " + "; ".join(errors))
    full = declaration
    declaration, errors = without_typed(declaration, p["typed"], p["required_typed"])
    if errors:
        module.fail_json(msg=" ".join(errors))

    create, present, errors, waiting = plan(declaration, env, lambda f: os.path.lexists(os.path.join(root, f)),
                                            full)
    if not errors:
        errors = duplicates(create, env, held_secrets(root, env))
    if errors:
        module.fail_json(msg=" ".join(errors), existing=present)

    new = [secret_path(e, env) for g in create for e in g]
    if module.check_mode or not create:
        module.exit_json(changed=bool(create), created=new, existing=present, waiting=waiting)

    if not os.access(p["sops"], os.X_OK):
        module.fail_json(msg=f"No pinned sops at {p['sops']}: run `mainbus tools` (or `mainbus secrets-init`).")

    by_id = {entry_id(e): e for e in full}

    def read(rid):
        """The stringData of a copy's source, decrypted in memory only."""
        f = secret_path(by_id[rid], env)
        proc = subprocess.run([p["sops"], "decrypt", f], capture_output=True, cwd=root, check=False,
                              env={**os.environ, "SOPS_AGE_KEY_FILE": p["age_key"]})
        if proc.returncode != 0:
            module.fail_json(msg=f"sops could not decrypt {f}, the source of a copy (nothing written for the"
                                 " copy): " + proc.stderr.decode().strip(), created=written)
        return (yaml.safe_load(proc.stdout) or {}).get("stringData") or {}

    written = []
    for group in create:
        # Encrypt the whole group before writing any of it, so a sops failure
        # never leaves half a group behind.
        try:
            values = resolve(group, read=read)
        except ValueError as ex:
            module.fail_json(msg=f"{ex} (nothing written for {', '.join(secret_path(e, env) for e in group)})",
                             created=written)
        ciphertexts = []
        for e in group:
            f = secret_path(e, env)
            proc = subprocess.run(
                [p["sops"], "--config", p["sops_config"], "encrypt", "--filename-override", f,
                 "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
                input=render(e, values[entry_id(e)]).encode(), capture_output=True, cwd=root, check=False)
            out = proc.stdout.decode()
            if proc.returncode != 0 or not encrypted(out):
                module.fail_json(msg=f"sops could not encrypt {f} (nothing written for its group): "
                                     + proc.stderr.decode().strip(), created=written)
            ciphertexts.append((f, out))
        for f, out in ciphertexts:
            path = os.path.join(root, f)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".generated-")
            try:
                with os.fdopen(fd, "w") as fh:
                    fh.write(out)
                os.chmod(tmp, 0o644)
                # link() refuses to replace: a file that appeared meanwhile wins.
                os.link(tmp, path)
            except FileExistsError:
                module.fail_json(msg=f"{f} appeared while generating; nothing overwritten", created=written)
            finally:
                os.unlink(tmp)
            written.append(f)
    module.exit_json(changed=True, created=written, existing=present, waiting=waiting)


if __name__ == "__main__":
    main()
