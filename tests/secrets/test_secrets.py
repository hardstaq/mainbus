"""Offline tests of mainbus secret-new, secret-edit and secret-set
(scripts/secret.py, https://docs.hardstaq.com/mainbus/secrets.html), run through bin/mainbus. Part of
mainbus test.

Everything runs in a throwaway directory: a minimal copy of the repository
(.sops.yaml with one rule for the environment "test", a typed_secrets.yml),
a throwaway age key, fake editors that record how they were called, and a
private XDG_RUNTIME_DIR, so the real .sops.yaml, age keys and secrets are
never read. The commands run through this checkout's bin/mainbus.

The editor-order tests need nothing else. The sops tests need the pinned
sops and age-keygen in ~/.cache/mainbus/bin/<release> (mainbus tools); without them they
are skipped, and said so.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The pinned tools of the newest release, which mainbus test exports as
# MAINBUS_BIN (scripts/tools-bin.sh, also when run by hand).
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
SOPS, AGE_KEYGEN = BIN / "sops", BIN / "age-keygen"
FILE = "clusters/test/secrets/demo/demo-upstream.sops.yaml"
TOKEN = "s3cr3t-T0KEN-value-for-tests"


def cli_args(target, env_name, args):
    """`target -e env --flag value` from the VAR=value words the tests give,
    as make's forwards turned them into mainbus's flags: VAR=yes is --var,
    any other value --var value, ENV the environment."""
    words, env_name = [], env_name
    for a in args:
        var, _, val = a.partition("=")
        if var == "ENV":
            env_name = val
        elif val == "yes" and var in ("FORCE",):
            words.append("--" + var.lower().replace("_", "-"))
        else:
            words += ["--" + var.lower().replace("_", "-"), val]
    return [target, "-e", env_name, *words]
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


# A fake terminal editor. It logs its name and arguments (never the file's
# content), then acts on the last argument according to FAKE_EDIT:
#   skeleton  replace the skeleton line with a real key
#   rotate    change that key's value
#   noop      exit without changing anything
#   leak      like skeleton, and also drop a copy into $TMPDIR (a swap file
#             a careless editor might leave)
FAKE_EDITOR = r"""#!/usr/bin/env bash
file="${@: -1}"
printf '%s %s\n' "$(basename "$0")" "$*" >>"$FAKE_LOG"
case "$FAKE_EDIT" in
skeleton) sed -i "s/key: change-me/token: $FAKE_TOKEN/" "$file" ;;
rotate) sed -i "s/token: .*/token: rotated-$FAKE_TOKEN/" "$file" ;;
leak) cp "$file" "$TMPDIR/.swap-copy"; sed -i "s/key: change-me/token: $FAKE_TOKEN/" "$file" ;;
noop) ;;
esac
"""
# What EDITOR, VISUAL or SOPS_EDITOR point at: must never run.
WRONG_EDITOR = """#!/usr/bin/env bash
touch "$WRONG_MARKER"
"""


def write_exe(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def all_files(top):
    return [p for p in Path(top).rglob("*") if p.is_file() and not p.is_symlink()]


def contains(top, needle):
    return [str(p) for p in all_files(top) if needle.encode() in p.read_bytes()]


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-secret-test-"))
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.run_dir = self.dir / "run"
        self.run_dir.mkdir(mode=0o700)
        self.log = self.dir / "editor.log"
        self.marker = self.dir / "wrong-editor-ran"
        for name in ("nvim", "vim", "vi"):
            write_exe(self.dir / "editors-all" / name, FAKE_EDITOR)
        for name in ("vim", "vi"):
            write_exe(self.dir / "editors-novim" / name, FAKE_EDITOR)
        write_exe(self.dir / "editors-vi" / "vi", FAKE_EDITOR)
        (self.dir / "editors-none").mkdir()
        write_exe(self.dir / "wrong" / "wrong-editor", WRONG_EDITOR)

    def env(self, editors="editors-all", **extra):
        wrong = str(self.dir / "wrong" / "wrong-editor")
        env = dict(os.environ, FAKE_LOG=str(self.log), FAKE_TOKEN=TOKEN, WRONG_MARKER=str(self.marker),
                   MAINBUS_TEST_EDITOR_PATH=str(self.dir / editors), XDG_RUNTIME_DIR=str(self.run_dir),
                   EDITOR=wrong, VISUAL=wrong, SOPS_EDITOR=wrong,
                   # The throwaway repository is the registered one (scripts/mainbus_locate.py).
                   MAINBUS_REPOS=str(self.repo))
        for k in ("MAKEFLAGS", "MAINBUS_ENV", "MAINBUS_ENV_DIR", "MAINBUS_SECRETS_DIR"):
            env.pop(k, None)
        env.update(extra)
        return env

    def make(self, target, *args, stdin="", **env):
        """This checkout's mainbus, from the throwaway repository, as make's
        forwards ran it: VAR=value words become its flags (cli_args)."""
        return subprocess.run([str(ROOT / "bin/mainbus"), *cli_args(target, "test", args)], cwd=self.repo,
                              input=stdin, capture_output=True, text=True, env=self.env(**env), check=False)

    def tool(self, *args, **env):
        return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/secret.py"), *args],
                              capture_output=True, text=True, env=self.env(**env), check=False, cwd=self.repo)

    def make_repo(self):
        key = self.repo / "environments/test/.secrets/age.key"
        key.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([str(AGE_KEYGEN), "-o", str(key)], check=True, capture_output=True)
        recipient = subprocess.run([str(AGE_KEYGEN), "-y", str(key)], check=True, capture_output=True,
                                   text=True).stdout.strip()
        (self.repo / ".sops.yaml").write_text(
            "creation_rules:\n  - path_regex: ^clusters/test/.*\\.sops\\.yaml$\n"
            f"    encrypted_regex: ^(data|stringData)$\n    age: {recipient}\n")
        typed = self.repo / "environments/test/inventory/group_vars/hypervisor/typed_secrets.yml"
        typed.parent.mkdir(parents=True)
        # The release whose pinned tools are BIN: the CLI takes sops from
        # the environment's release (the resolver's bin_dir), never PATH.
        (self.repo / "environments/test/inventory/environment.yml").write_text(
            f"all:\n  vars:\n    mainbus_env:\n      release: {BIN.name}\n")
        typed.write_text("mainbus_typed_secrets:\n  - file: demo/demo-upstream.sops.yaml\n"
                         "    name: demo-upstream\n    namespace: demo\n    keys: [USERNAME, PASSWORD]\n")
        self.key = key

    def decrypt(self, file=FILE):
        out = subprocess.run([str(SOPS), "--config", ".sops.yaml", "decrypt", "--output-type", "json", file],
                             cwd=self.repo, capture_output=True, text=True, check=False,
                             env=dict(os.environ, SOPS_AGE_KEY_FILE=str(self.key)))
        import json
        return json.loads(out.stdout) if out.returncode == 0 else None


def test_editor_order(s):
    for editors, want in (("editors-all", "nvim"), ("editors-novim", "vim"), ("editors-vi", "vi")):
        r = s.tool("editor", editors=editors)
        first = r.stdout.split()[0] if r.stdout.split() else ""
        check(r.returncode == 0 and Path(first) == s.dir / editors / want,
              f"editor: {want} is chosen from {editors} (nvim, then vim, then vi)")
    r = s.tool("editor", editors="editors-all")
    check("-n -i NONE" in r.stdout and "noundofile" in r.stdout,
          "editor: nvim runs without swap, shada and undo file")
    r = s.tool("editor", editors="editors-none")
    check(r.returncode == 2 and "need nvim, vim or vi" in r.stderr and not r.stdout,
          "editor: none of nvim, vim, vi installed -> refused with what to install")
    check("wrong-editor" not in r.stdout, "editor: EDITOR, VISUAL and SOPS_EDITOR are not used")


def test_sops(s):
    s.make_repo()
    plain = s.repo / FILE

    # No editor at all: refused before any file is written.
    r = s.make("secret-new", f"FILE={FILE}", "NAMESPACE=demo", editors="editors-none")
    check(r.returncode != 0 and "need nvim, vim or vi" in r.stderr and not plain.exists(),
          "secret-new without nvim, vim or vi: refused, no skeleton written")

    # The caller's EDITOR, VISUAL and SOPS_EDITOR are ignored; nvim is used,
    # with the hardening options, and the edit lands.
    r = s.make("secret-new", f"FILE={FILE}", "NAMESPACE=demo", FAKE_EDIT="skeleton")
    doc = s.decrypt()
    log = s.log.read_text() if s.log.exists() else ""
    check(r.returncode == 0 and doc and doc["stringData"] == {"token": TOKEN}
          and doc["metadata"] == {"name": "demo-upstream", "namespace": "demo"},
          "secret-new with a blocking editor: the file decrypts to the edited Secret")
    check(not s.marker.exists() and log.startswith("nvim ") and "-n -i NONE" in log,
          "secret-new: EDITOR, VISUAL and SOPS_EDITOR ignored, nvim used with -n -i NONE")
    check(TOKEN not in plain.read_text() and "ENC[" in plain.read_text(), "secret-new: the value is encrypted")
    check(not all_files(s.run_dir), "secret-new: sops' private temporary directory is gone")
    check(TOKEN not in r.stdout + r.stderr, "secret-new: the value is never printed")

    # secret-edit: a change lands; no change is reported loudly.
    r = s.make("secret-edit", f"FILE={FILE}", FAKE_EDIT="rotate")
    doc = s.decrypt()
    check(r.returncode == 0 and doc["stringData"] == {"token": f"rotated-{TOKEN}"},
          "secret-edit with a blocking editor: the change reaches the file")
    before = plain.read_bytes()
    r = s.make("secret-edit", f"FILE={FILE}", FAKE_EDIT="noop")
    check(r.returncode != 0 and "No change reached" in r.stderr and plain.read_bytes() == before,
          "secret-edit where the editor returns without a change: fails loudly, file unchanged")
    plain.unlink()

    # secret-new where the editor returns without saving (what a detached
    # editor looks like to sops): fails, and the skeleton is not left.
    r = s.make("secret-new", f"FILE={FILE}", "NAMESPACE=demo", FAKE_EDIT="noop")
    check(r.returncode != 0 and "did not reach" in r.stderr and not plain.exists(),
          "secret-new where the edit does not reach the file: fails loudly, skeleton removed")

    # A copy left in TMPDIR is found, reported and removed.
    r = s.make("secret-new", f"FILE={FILE}", "NAMESPACE=demo", FAKE_EDIT="leak")
    check(r.returncode == 0 and "WARNING: files were left" in r.stderr and ".swap-copy" in r.stderr
          and not all_files(s.run_dir) and not contains(s.dir, TOKEN),
          "secret-new: a file left in sops' temporary directory is reported and shredded")
    plain.unlink()

    # secret-set, from the typed_secrets.yml declaration, values piped.
    r = s.make("secret-set", f"FILE={FILE}", stdin=f"user@example.test\n{TOKEN}\n")
    doc = s.decrypt()
    check(r.returncode == 0 and doc and doc["stringData"] == {"USERNAME": "user@example.test", "PASSWORD": TOKEN}
          and doc["metadata"] == {"name": "demo-upstream", "namespace": "demo"},
          "secret-set: namespace, name and keys from typed_secrets.yml, values from stdin")
    check(not contains(s.dir, TOKEN) and TOKEN not in r.stdout + r.stderr,
          "secret-set: the value appears in no file and no output (encrypted from stdin)")
    first = plain.read_bytes()
    r = s.make("secret-set", f"FILE={FILE}", stdin="x\ny\n")
    check(r.returncode != 0 and "--force" in r.stderr and plain.read_bytes() == first,
          "secret-set refuses to overwrite without --force")
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\nnew-token\n")
    check(r.returncode == 0 and s.decrypt()["stringData"]["PASSWORD"] == "new-token",
          "secret-set FORCE=yes replaces the values (rotation)")
    # A copy of the typed Secret in another namespace (copy: in the
    # generated secrets' declaration, as logs-store copies backup-store) is
    # written with it, and rewritten when it rotates.
    decl = s.repo / "environments/test/inventory/group_vars/hypervisor/generated_secrets.yml"
    decl.write_text("mainbus_generated_secrets:\n  - file: demo/demo-copy.sops.yaml\n    name: demo-copy\n"
                    "    namespace: demo-reader\n    data:\n"
                    "      PASSWORD: {copy: demo/demo-upstream/PASSWORD}\n      HOST: {value: relay.example.test}\n")
    copy = "clusters/test/secrets/demo/demo-copy.sops.yaml"
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\nrotated\n")
    doc = s.decrypt(copy)
    check(r.returncode == 0 and doc and doc["stringData"] == {"PASSWORD": "rotated", "HOST": "relay.example.test"}
          and doc["metadata"] == {"name": "demo-copy", "namespace": "demo-reader"}
          and s.decrypt()["stringData"]["PASSWORD"] == "rotated" and "rotated" not in r.stdout + r.stderr,
          "secret-set writes the declared copies of the Secret with the same values, in their own namespace")
    # A copy whose file holds values of its own (typed in by hand, as a
    # logs-store of another project): refused before any prompt, nothing
    # written, the source included.
    r = s.make("secret-set", f"FILE={copy}", "NAMESPACE=demo-reader", "FORCE=yes",
               "KEYS=PASSWORD HOST=relay.example.test", stdin="own-key\n")
    check(r.returncode == 0 and s.decrypt(copy)["stringData"]["PASSWORD"] == "own-key",
          "secret-set of the copy's own file gives it a value of its own")
    before = plain.read_bytes()
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\nrotated-2\n")
    check(r.returncode != 0 and "no copy of it any more" in r.stderr and plain.read_bytes() == before
          and s.decrypt(copy)["stringData"]["PASSWORD"] == "own-key" and "PASSWORD (hidden)" not in r.stderr
          and "characters" not in r.stderr,
          "secret-set refuses, before any prompt, while a copy holds values that are not the source's")
    # The environment types the copy's file in: a key of its own, left alone.
    typed = s.repo / "environments/test/inventory/group_vars/hypervisor/typed_secrets.yml"
    typed_before = typed.read_text()
    typed.write_text(typed_before + "  - file: demo/demo-copy.sops.yaml\n    name: demo-copy\n"
                     "    namespace: demo-reader\n    keys: [PASSWORD, HOST]\n")
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\nrotated-3\n")
    check(r.returncode == 0 and s.decrypt()["stringData"]["PASSWORD"] == "rotated-3"
          and s.decrypt(copy)["stringData"]["PASSWORD"] == "own-key" and "typed_secrets.yml" in r.stderr,
          "secret-set leaves a copy the environment types in alone, and says so")
    typed.write_text(typed_before)
    # Another file of the environment holds the copy's Secret already: two
    # Kustomizations would apply it, so nothing is written.
    (s.repo / copy).unlink()
    elsewhere = "clusters/test/secrets/reader/demo-copy.sops.yaml"
    r = s.make("secret-set", f"FILE={elsewhere}", "NAMESPACE=demo-reader", "KEYS=PASSWORD HOST=h", stdin="x\n")
    before = plain.read_bytes()
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\nrotated-4\n")
    check(r.returncode != 0 and f"{elsewhere} already holds the Secret demo-reader/demo-copy" in r.stderr
          and plain.read_bytes() == before and not (s.repo / copy).exists(),
          "secret-set refuses to write a copy whose Secret another file of the environment holds")
    (s.repo / elsewhere).unlink()
    decl.unlink()
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\nnew-token\n")
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", "KEYS=USERNAME", stdin="u\n")
    check(r.returncode != 0 and "declares" in r.stderr, "secret-set refuses keys other than the declared ones")
    r = s.make("secret-set", f"FILE={FILE}", "FORCE=yes", stdin="user@example.test\n\n")
    check(r.returncode != 0 and "no value for PASSWORD" in r.stderr and s.decrypt()["stringData"]["PASSWORD"]
          == "new-token", "secret-set refuses an empty value and leaves the file as it was")

    # Explicit shape, with a literal for a key that is not secret.
    other = "clusters/test/secrets/demo/other.sops.yaml"
    r = s.make("secret-set", f"FILE={other}", "NAMESPACE=demo", "KEYS=USER=me@example.test TOKEN", stdin="tok-2\n")
    doc = s.decrypt(other)
    check(r.returncode == 0 and doc["stringData"] == {"USER": "me@example.test", "TOKEN": "tok-2"},
          "secret-set with NAMESPACE and KEYS, KEY=literal not prompted")
    r = s.make("secret-set", "FILE=clusters/elsewhere/x.sops.yaml", "NAMESPACE=demo", "KEYS=A", stdin="a\n")
    check(r.returncode != 0 and "--file must be clusters/test/" in r.stderr, "secret-set refuses a --file outside the environment")
    # A --file of another environment that exists: refused, naming the -e it needs.
    (s.repo / "environments/other/inventory").mkdir(parents=True)
    (s.repo / "environments/other/inventory/environment.yml").write_text("---\n")
    r = s.make("secret-set", "FILE=clusters/other/secrets/demo/x.sops.yaml", "NAMESPACE=demo", "KEYS=A", stdin="a\n")
    check(r.returncode != 0 and "--file must be clusters/test/" in r.stderr and "-e other" in r.stderr
          and not (s.repo / "clusters/other").exists(),
          "secret-set refuses another environment's --file and names its -e")


def main():
    s = Scratch()
    try:
        test_editor_order(s)
        if SOPS.is_file() and AGE_KEYGEN.is_file():
            test_sops(s)
        else:
            print(f"SKIP sops tests: no pinned sops or age-keygen in {BIN} (mainbus tools)")
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} secret tool check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
