"""A new workstation: MainBus from fresh clones of the code and of an
environment repository, with a HOME of its own (https://docs.hardstaq.com/mainbus/new-workstation.html).
Part of mainbus test (suite fresh_clone).

The worry it answers: mainbus up works on a workstation in use, but maybe
only because something git does not carry is there (a .secrets left in a
checkout, ~/.cache/mainbus, ~/.config/mainbus, ~/.ssh/config, a Python uv
installed once, an exported variable). Everything here starts from git:

- The code: HEAD, plus what the index stages and the changes to files git
  tracks (`git add -u` on a copy of the index, no ref moved), so the suite
  runs on the code being changed, as every suite does. Never a file git
  does not track, ignored or not: an untracked file the code needs and
  nobody ran `git add` on fails here as it would on a new machine (the run
  names each one). Pushed to a bare repository in the test directory and
  cloned from there with git. Only a clean tree (mainbus release-tag refuses
  any other) or CI proves the commit itself; the run names each file that
  differs from HEAD.
- The environment repository: built from the clone's examples/ as
  https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository, says, with
  two environments, fresh (the libvirt sample) and hfresh (the hcloud
  sample); committed, pushed to a bare repository, cloned again. Its
  flux_sync.url and code.url are those bare repositories (file://), so
  the preflight's Git checks read them as Flux would, without GitHub.
- HOME, the XDG directories, TMPDIR and the lock directory are in the test
  directory; git reads no global or system config and looks for no
  repository above the test directory (GIT_CEILING_DIRECTORIES), and the
  setup fails when a directory above it holds a file upward discovery
  would read (.git, pyproject.toml, uv.toml, .python-version, ansible.cfg).
  OpenSSH reads ~/.ssh/config from the passwd entry, not from $HOME, so
  the test HOME cannot stand for it: the real ssh -G is run on the
  arguments Ansible gives ssh, after a -F of a hostile config, and their
  own -F /dev/null has to win. Every process gets an
  environment built from nothing (no variable of the caller's shell), and
  a PATH of one directory: links to uv and to the system tools listed in
  SYSTEM_TOOLS, plus the stubs this test names. No virsh, no docker, no
  kubectl, no python3 on it.
- Offline (the default): the run is in a network namespace of its own
  with only loopback (unshare; where the kernel refuses one, the run says
  so and goes on without it). Three caches are seeded instead of
  downloaded, each a pinned, checksummed input: the release's tool
  archives (copied into the test HOME's ~/.cache/mainbus/tools, so mainbus
  tools still checks, unpacks, installs and links them, and its chmod
  stays in the test directory), uv's cache and its Python installs
  (UV_OFFLINE=1: uv.lock's hashes and .python-version decide what is
  used; shared with the workstation, see below), and the Ansible
  collections (only those requirements.yml pins and the dependencies
  their MANIFEST.json declares, at those versions, copied into the clone's
  .collections; an extra one installed by hand is not copied, so a
  playbook that needs it fails here; ansible-galaxy's server is a dead
  address). Before the namespace, prepare_offline makes sure uv's caches
  hold .python-version's Python as a uv-managed install (the test's PATH
  has no system Python) and every wheel uv.lock pins for the hcloud
  extra: nothing is fetched where they are (the workstation), they are
  downloaded where they are not (a fresh CI runner), and the run says so.
  uv's cache is the workstation's own: a wheel this machine once built
  from an sdist with its own headers is reused, so a build dependency a
  new machine lacks shows only in FRESH_CLONE=online, which runs with the
  real network, every cache empty, everything downloaded: minutes more,
  not part of mainbus test, run before a release (https://docs.hardstaq.com/mainbus/new-workstation.html).
- FRESH_CLONE_REAL=yes (mainbus test-fresh-clone-envs, not part of mainbus
  test: it needs this workstation's repositories): instead of the
  synthetic environment repository, every repository of the
  workstation's registry is cloned from its HEAD next to the fresh code,
  registered in the test HOME, and its mainbus check (the render, offline,
  no key read) run there. Before that, by name only: a file of the real
  repository git neither tracks nor ignores fails (a fresh clone lacks
  it), and an ignored file outside .secrets/, uncommitted changes and
  commits not pushed (as of the last fetch; nothing is fetched) are named.

Then the documented steps, in order, each refusal checked before the
input it asks for is given: bin/mainbus without uv; without the pinned
Rust its run frame is built with (cli/, ADR-0043); with the frame built
here, without the registry; mainbus check without the tools; mainbus up
without the collections; mainbus
deps, mainbus tools, repo add, mainbus check (the render of every cluster);
mainbus secrets-init of both environments with throwaway age keys; a second
clone of the environment repository standing for a new workstation's
checkout (its HOME and code are the first's), where secrets-init refuses
the lost age key and changes nothing; with the age key alone restored and
no node answering it makes a new root CA key, RKE2 token and SSH key (the
hazard https://docs.hardstaq.com/mainbus/new-workstation.html warns of, checked to happen); with all of
tier 1 restored (https://docs.hardstaq.com/mainbus/operator-secrets.html) it leaves each of those files
byte for byte as it was; the Hetzner token ceremony with a throwaway operator identity in
the place of the hardware key's (refused without the identity, without the
recipients, without the tokens); mainbus reserve and mainbus node-image on the
stub Hetzner API (tests/hcloud_stub) and the stub ssh programs; mainbus up's
preflight, refused for the typed secret and a deploy key that does not
read its repository, then passed; and mainbus up on through the nodes'
creation on the stub, until the first SSH connection of 20-nodes.yml to a
node, which a stub ssh refuses and logs; the real ssh -G on each logged
argument list and on backup_store.yml's arguments takes no User or
ProxyJump from a hostile config. On libvirt: preflight.yml run directly
with uv run ansible-playbook (not through bin/mainbus or mainbus up), its
groups workstation, environment, secrets, flux, image and cluster, on a
stub virsh and /dev/kvm, refused for the typed secret and the deploy key,
then passed.

Throughout: no output and no Ansible log names the real HOME, no step
ends in a Python traceback, and the workstation's registry, tools, state
and logs are unchanged.

It cannot prove: that the downloads work and that every sdist builds on a
new machine (FRESH_CLONE=online does), real Hetzner, a real hardware key
(its age plugin, pcscd), GitHub's deploy keys over SSH, docker and
BuildKit, libvirt and KVM, the libvirt extra's build (libvirt-python is
an sdist: gcc, pkgconf, the libvirt headers) and bin/mainbus's libvirt
path (mainbus up on libvirt goes on to 00-hypervisor.yml, which would touch
this machine's libvirt), prepare-workstation.sh, another distribution,
nor anything after the first SSH to a node.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/bin"))
import under_test  # noqa: E402

REAL_HOME = Path(os.environ.get("HOME") or Path.home())
ONLINE = os.environ.get("FRESH_CLONE") == "online"
KEEP = os.environ.get("FRESH_CLONE_KEEP") == "yes"
REAL = os.environ.get("FRESH_CLONE_REAL") == "yes"
# Tier 1 of an environment's .secrets
# (https://docs.hardstaq.com/mainbus/operator-secrets.html): what a new
# workstation restores from the backup.
TIER1 = ("age.key", "mainbus-ca.crt", "mainbus-ca.key.age", "rke2-token", "id_ed25519", "id_ed25519.pub")
# What mainbus secrets-init makes again when only the age key is restored and
# no node or backup store answers
# (https://docs.hardstaq.com/mainbus/new-workstation.html).
REMADE_WITHOUT_TIER1 = {"mainbus-ca.key.age", "rke2-token", "id_ed25519"}
# Files that tools read from a directory or any directory above it.
UPWARD = (".git", "pyproject.toml", "uv.toml", ".python-version", "ansible.cfg")
# The system tools a run may call from PATH
# (https://docs.hardstaq.com/mainbus/new-workstation.html): the preflight's
# preflight_system_tools, the shell tools bin/mainbus, the scripts and
# Ansible's local runs use, and the archive tools of mainbus tools. Nothing
# else of /usr/bin is on PATH.
SYSTEM_TOOLS = """
bash sh env git ssh ssh-keygen openssl curl tar gzip xz unzip sha256sum base64 timeout
cat cp mv rm mkdir rmdir ln ls chmod touch sed awk grep find xargs sort uniq head tail cut tr
wc date dirname basename readlink realpath mktemp id uname flock dd stat tee sleep install
diff cmp nproc printf true false test expr seq getent hostname od comm cc
""".split()
ENV, HENV = "fresh", "hfresh"
ENV_REPO = "mainbus-env-fresh"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg, flush=True)


def out(p):
    return p.stdout + p.stderr


def tail(p, n=25):
    return "\n".join(out(p).splitlines()[-n:])


def write_exe(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def in_network_namespace():
    """Re-runs this script in a network namespace with loopback only, as the
    same user; once. False where the kernel refuses it (said so)."""
    if ONLINE or os.environ.get("FRESH_CLONE_NETNS"):
        return bool(os.environ.get("FRESH_CLONE_NETNS"))
    unshare = shutil.which("unshare")
    ip = shutil.which("ip")
    if unshare and ip:
        # Root in an outer namespace only to bring loopback up, then this
        # user again in an inner one: files are this user's, id says so.
        uid, gid = os.getuid(), os.getgid()
        inner = [unshare, "--user", f"--map-user={uid}", f"--map-group={gid}", "--"]
        outer = [unshare, "--user", "--map-root-user", "--net", "--", "sh", "-c", 'ip link set lo up && exec "$@"', "sh"]
        probe = subprocess.run([*outer, *inner, "true"], capture_output=True, text=True, check=False)
        if probe.returncode == 0:
            env = dict(os.environ, FRESH_CLONE_NETNS="1")
            os.execve(unshare, [*outer, *inner, sys.executable, *sys.argv], env)
        print(f"NOTE no network namespace here ({probe.stderr.strip() or probe.returncode}): offline by the "
              "seeded caches and the stubs only, the network is not cut", flush=True)
    else:
        print("NOTE no unshare or ip here: offline by the seeded caches and the stubs only", flush=True)
    return False


class Fresh:
    """The test directory T: T/home (HOME), T/w (the clones, side by side as
    on the workstation), T/remotes (the bare repositories), T/path (PATH)."""

    def __init__(self):
        tools_cache = REAL_HOME / ".cache/mainbus/tools"
        base = Path(tempfile.gettempdir())
        # mainbus tools unpacks over a gigabyte (Rust, Go): on the disk of the
        # tools' cache when /tmp is another filesystem (a tmpfs, in RAM).
        # That is inside the real HOME: GIT_CEILING_DIRECTORIES and the
        # check of the directories above (upward_leaks) keep it out.
        if tools_cache.is_dir() and base.stat().st_dev != tools_cache.stat().st_dev:
            base = tools_cache.parent.parent
        self.t = Path(tempfile.mkdtemp(prefix="mainbus-fresh-clone-", dir=base))
        self.home = self.t / "home"
        self.w = self.t / "w"
        self.remotes = self.t / "remotes"
        self.path = self.t / "path"
        self.stubs = self.t / "stubs"
        for d in (self.home, self.w, self.remotes, self.path, self.stubs, self.t / "run", self.t / "lock",
                  self.t / "tmp"):
            d.mkdir(mode=0o700, parents=True)
        self.code = self.w / "mainbus"
        self.envrepo = self.w / ENV_REPO
        self.code_remote = self.remotes / "mainbus.git"
        self.env_remote = self.remotes / f"{ENV_REPO}.git"
        self.uv = shutil.which("uv") or str(REAL_HOME / ".local/bin/uv")
        self.uv_cache = Path(os.environ.get("UV_CACHE_DIR") or REAL_HOME / ".cache/uv")
        self.uv_python = Path(os.environ.get("UV_PYTHON_INSTALL_DIR") or REAL_HOME / ".local/share/uv/python")
        if ONLINE:
            self.uv_cache, self.uv_python = self.t / "uv-cache", self.t / "uv-python"
        self.outputs = []

    def env(self, path=None, **extra):
        e = {
            "HOME": str(self.home), "USER": os.environ.get("USER", "mainbus"),
            "LOGNAME": os.environ.get("LOGNAME", "mainbus"), "LANG": "C.UTF-8", "TERM": "dumb",
            "PATH": str(path or self.path),
            "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_STATE_HOME": str(self.home / ".local/state"), "XDG_DATA_HOME": str(self.home / ".local/share"),
            "XDG_RUNTIME_DIR": str(self.t / "run"), "TMPDIR": str(self.t / "tmp"),
            "MAINBUS_LOCK_DIR": str(self.t / "lock"),
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(self.t),
            "ANSIBLE_NO_TARGET_SYSLOG": "True",
            "UV_CACHE_DIR": str(self.uv_cache), "UV_PYTHON_INSTALL_DIR": str(self.uv_python),
            "UV_NO_PROGRESS": "1",
        }
        if not ONLINE:
            e.update(UV_OFFLINE="1", ANSIBLE_GALAXY_SERVER="http://127.0.0.1:9")
        e.update(extra)
        return e

    def run(self, argv, cwd=None, stdin="", timeout=1200, path=None, **extra):
        p = subprocess.run([str(a) for a in argv], cwd=cwd or self.code, input=stdin, capture_output=True,
                           text=True, env=self.env(path, **extra), timeout=timeout, check=False)
        self.outputs.append((" ".join(str(a) for a in argv), out(p)))
        return p

    def git(self, *args, cwd):
        return self.run(["git", "-c", "user.name=fresh", "-c", "user.email=fresh@example.invalid",
                         "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=master", *args], cwd=cwd)

    def mainbus(self, *args, **extra):
        return self.run([self.code / "bin/mainbus", *args], **extra)

    def check_repo(self, repo=None, **extra):
        """mainbus check of an environment repository, from it, as its docs
        run it (https://docs.hardstaq.com/mainbus/environments.html#checking-an-environment-repository)."""
        return self.run([self.code / "bin/mainbus", "check", "--repo", ".", "--all"], cwd=repo or self.envrepo,
                        **extra)

    def cleanup(self):
        if KEEP:
            print(f"kept {self.t}")
        else:
            shutil.rmtree(self.t, ignore_errors=True)


def link_path(f):
    """PATH: uv and the listed system tools, nothing from the caller's HOME."""
    system = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep)
                             if d and not Path(d).resolve().is_relative_to(REAL_HOME))
    missing = []
    for tool in SYSTEM_TOOLS:
        where = shutil.which(tool, path=system)
        if where:
            (f.path / tool).symlink_to(where)
        else:
            missing.append(tool)
    check(not missing, f"setup: every listed system tool is on this machine {missing or ''}")
    (f.path / "uv").symlink_to(f.uv)


def upward_leaks(f):
    """The test directory may be inside the real HOME (Fresh): nothing above
    it that git, uv or Ansible would find by walking up."""
    found = [str(d / n) for d in f.t.parents for n in UPWARD if (d / n).exists()]
    check(not found, f"setup: no directory above the test directory holds a file upward discovery reads {found or ''}")


def snapshot_code(f):
    """The code as git would commit it: HEAD, what the index stages, and the
    changes to tracked files (`git add -u` on a copy of the index, no ref
    moved). Never an untracked file: those are named, and stay out."""
    index = f.t / "index"
    env = dict(f.env(), GIT_INDEX_FILE=str(index), PATH=os.environ["PATH"])
    git = ["git", "-C", str(ROOT)]

    def lines(*args):
        return subprocess.run([*git, *args], capture_output=True, text=True, check=True).stdout.split("\0")

    real_index = Path(subprocess.run([*git, "rev-parse", "--path-format=absolute", "--git-path", "index"],
                                     capture_output=True, text=True, check=True).stdout.strip())
    shutil.copy2(real_index, index)
    subprocess.run([*git, "add", "-u"], env=env, check=True)
    tree = subprocess.run([*git, "write-tree"], env=env, capture_output=True, text=True, check=True).stdout.strip()
    commit = subprocess.run([*git, "-c", "user.name=fresh", "-c", "user.email=fresh@example.invalid",
                             "commit-tree", tree, "-p", "HEAD", "-m", "fresh clone snapshot"],
                            env=env, capture_output=True, text=True, check=True).stdout.strip()
    changed = [n for n in lines("diff", "-z", "--name-only", "HEAD", commit) if n]
    untracked = [n for n in lines("ls-files", "-z", "--others", "--exclude-standard") if n]
    print(f"the code: {'HEAD' if not changed else f'HEAD plus {len(changed)} uncommitted change(s): ' + ', '.join(changed)}"
          f" ({commit[:12]})", flush=True)
    if untracked:
        print(f"NOTE not in the clone, git does not track them (git add them if the code needs them): "
              f"{', '.join(untracked)}", flush=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(f.code_remote)], env=env, check=True)
    subprocess.run([*git, "push", "-q", "--no-verify", str(f.code_remote), f"{commit}:refs/heads/master"],
                   env=env, check=True)


def clone_code(f):
    p = f.git("clone", "-q", f"file://{f.code_remote}", str(f.code), cwd=f.w)
    check(p.returncode == 0 and (f.code / "bin/mainbus").is_file(), f"clone: the code from git {tail(p)}")
    ignored = [n for n in (".venv", ".collections", "environments", "tests/render/out", "rust/target")
               if (f.code / n).exists()]
    check(not ignored, f"clone: nothing the checkout ignores came along {ignored or ''}")


def build_env_repo(f):
    """The environment repository, as
    https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository,
    steps 1 to 6, from the clone's examples/."""
    build = f.t / "build" / ENV_REPO
    ex = f.code / "examples"
    (build / "environments").mkdir(parents=True)
    (build / "clusters").mkdir()
    for name in (".gitignore", ".yamllint", ".sops.yaml", "README.md", ".github"):
        src = ex / name
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, build / name)
    rules = []
    for env, sample in ((ENV, "libvirt-sample"), (HENV, "hcloud-sample")):
        shutil.copytree(ex / "environments" / sample, build / "environments" / env)
        shutil.copytree(ex / "clusters" / sample, build / "clusters" / env)
        (build / "environments" / env / "inventory/provider.yml").unlink(missing_ok=True)
        path = build / "environments" / env / "inventory/environment.yml"
        text = path.read_text()
        for a, b in (("ssh://git@github.com/example/mainbus-env-sample.git", f"file://{f.env_remote}"),
                     ("ssh://git@github.com/hardstaq/mainbus.git", f"file://{f.code_remote}")):
            assert a in text, (path, a)
            text = text.replace(a, b)
        path.write_text(text)
        rules.append({"path_regex": f"^clusters/{env}/.*\\.sops\\.yaml$", "encrypted_regex": "^(data|stringData)$",
                      "age": f"PLACEHOLDER_AGE_RECIPIENT_{env}"})
    rules.append({"path_regex": f"^environments/{HENV}/secrets/hcloud\\.sops\\.yaml$",
                  "age": f"PLACEHOLDER_OPERATOR_RECIPIENT_{HENV}"})
    (build / ".sops.yaml").write_text(yaml.safe_dump({"creation_rules": rules}, sort_keys=False))
    (build / "README.md").write_text("# mainbus-env-fresh\n\nA throwaway environment repository of "
                                     "tests/fresh_clone. `git clean -xfd` deletes the age keys.\n")
    f.git("init", "-q", "-b", "master", cwd=build)
    f.git("remote", "add", "origin", f"file://{f.env_remote}", cwd=build)
    f.git("add", "-A", cwd=build)
    p = f.git("commit", "-q", "-m", "environments fresh and hfresh", cwd=build)
    check(p.returncode == 0, f"env repository: built from the template and committed {tail(p)}")
    f.run(["git", "init", "-q", "--bare", "-b", "master", f.env_remote], cwd=f.t)
    p = f.git("push", "-q", "origin", "master", cwd=build)
    check(p.returncode == 0, f"env repository: pushed {tail(p)}")
    p = f.git("clone", "-q", f"file://{f.env_remote}", str(f.envrepo), cwd=f.w)
    check(p.returncode == 0, f"env repository: cloned fresh next to the code {tail(p)}")


def push_env(f, what):
    f.git("add", "-A", cwd=f.envrepo)
    f.git("commit", "-q", "-m", what, cwd=f.envrepo)
    p = f.git("push", "-q", "origin", "master", cwd=f.envrepo)
    check(p.returncode == 0, f"env repository: {what} committed and pushed {tail(p)}")


def seed_caches(f):
    """Offline: the release's tool archives, pinned by sha256, where mainbus
    tools downloads them; mainbus tools checks each against its pin."""
    release_files = sorted((f.code / "releases").glob("v*.yaml"))
    seeded, missing = 0, []
    for rel in release_files:
        tools = (yaml.safe_load(rel.read_text()).get("toolchain") or {}).get("workstation") or {}
        for name, t in tools.items():
            src = REAL_HOME / ".cache/mainbus/tools" / f"{name}-{t['version']}" / t["url"].rsplit("/", 1)[1]
            dst = f.home / ".cache/mainbus/tools" / f"{name}-{t['version']}" / src.name
            if dst.exists():
                continue
            if not src.is_file():
                missing.append(f"{name} {t['version']}")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            # A copy, not a hardlink: mainbus tools' get_url sets the mode of
            # the file it finds, which would be the workstation's inode.
            shutil.copy2(src, dst)
            seeded += 1
    return seeded, missing


def seed_collections(f):
    """The collections requirements.yml pins and the dependencies their
    MANIFEST.json declares (what ansible-galaxy installs for it), from this
    checkout's .collections (mainbus deps), each pinned one at its version.
    Only those: one installed there by hand is not copied, so a playbook
    that needs it fails here as on a new machine (mainbus deps does not
    --force, it keeps what it finds)."""
    want = {c["name"]: c["version"] for c in yaml.safe_load((f.code / "requirements.yml").read_text())["collections"]}
    # mainbus deps-lint's output, not a file of the repository (so no suite path).
    src = ROOT.joinpath(".collections", "ansible_collections")
    if not src.is_dir():
        check(False, f"setup: this checkout has the collections to seed ({src}: mainbus deps-lint)")
        return
    have, deps = {}, {}
    for info in src.glob("*.info/GALAXY.yml"):
        doc = yaml.safe_load(info.read_text())
        name = f"{doc['namespace']}.{doc['name']}"
        have[name] = (doc["version"], info.parent.name)
        manifest = src / doc["namespace"] / doc["name"] / "MANIFEST.json"
        deps[name] = sorted(json.loads(manifest.read_text())["collection_info"].get("dependencies") or {}) \
            if manifest.is_file() else []
    wrong = {n: (have.get(n) or (None,))[0] for n, v in want.items() if (have.get(n) or (None,))[0] != v}
    check(not wrong, f"setup: this checkout's .collections hold requirements.yml's versions {wrong or ''}")
    closure, todo = set(), list(want)
    while todo:
        name = todo.pop()
        if name not in closure:
            closure.add(name)
            todo.extend(deps.get(name, []))
    missing = sorted(closure - set(have))
    check(not missing, f"setup: this checkout's .collections hold every dependency of the pinned ones {missing or ''}")
    dst = f.code / ".collections/ansible_collections"
    for name in sorted(closure & set(have)):
        ns, coll = name.split(".", 1)
        shutil.copytree(src / ns / coll, dst / ns / coll, symlinks=True)
        shutil.copytree(src / have[name][1], dst / have[name][1], symlinks=True)
    extra = sorted(set(have) - closure)
    if extra:
        print(f"     (not seeded, neither pinned nor a pinned one's dependency: {', '.join(extra)})", flush=True)
    copied = {f"{i.parent.name.split('-')[0]}" for i in dst.glob("*.info/GALAXY.yml")}
    check(copied == closure, f"setup: the clone's .collections are exactly the pinned ones and their dependencies "
                             f"{sorted(copied ^ closure) or ''}")


# >>> the steps >>>

def before_anything(f):
    no_uv = f.t / "path-no-uv"
    no_uv.mkdir()
    for tool in f.path.iterdir():
        if tool.name != "uv":
            (no_uv / tool.name).symlink_to(tool.resolve())
    p = f.mainbus("envs", path=no_uv)
    check(p.returncode != 0 and "needs uv" in out(p) and "https://docs.hardstaq.com/mainbus/new-workstation.html" in out(p),
          f"no uv: bin/mainbus names uv and the page that says how to install it {tail(p, 3)}")
    p = f.mainbus("deps", path=no_uv)
    check(p.returncode != 0 and "needs uv" in out(p) and "https://docs.hardstaq.com/mainbus/new-workstation.html" in out(p),
          f"no uv: bin/mainbus deps names uv and the page that says how to install it {tail(p, 3)}")

    # bin/mainbus builds the CLI (cli/) with the pinned Rust, which bin/mainbus
    # deps installs first: before that, any other command says so. The frame's own refusals below run the
    # one built here (MAINBUS_CLI_BIN); mainbus up after mainbus tools builds the
    # clone's own.
    p = f.mainbus("up", ENV)
    check(p.returncode != 0 and "no pinned Rust" in out(p) and "bin/mainbus deps first" in out(p)
          and not (f.code / "cli/target").exists(),
          f"no tools: bin/mainbus up names bin/mainbus deps, nothing built {tail(p, 3)}")
    built = under_test.env()
    p = f.mainbus("up", ENV, **built)
    check(p.returncode != 0 and "No such environment" in out(p) and "mainbus repo add" in out(p),
          f"no registry: mainbus up names mainbus repo add {tail(p, 3)}")
    venv_python = f.code / ".venv/bin/python"
    p = f.run([venv_python, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"])
    pinned = (f.code / ".python-version").read_text().strip() if (f.code / ".python-version").is_file() else None
    check(pinned is not None and p.stdout.strip() == pinned,
          f"python: the clone's .venv is the Python .python-version pins ({p.stdout.strip()} vs {pinned})")

    p = f.mainbus("repo", "add", f.envrepo)
    check(p.returncode == 0 and (f.home / ".config/mainbus/repos").read_text().strip() == str(f.envrepo),
          f"repo add: the env repository registered in the test HOME's ~/.config/mainbus/repos {tail(p, 3)}")
    p = f.mainbus("envs")
    check(p.returncode == 0 and all(re.search(rf"^\*?\s*{e}\s", out(p), re.M) for e in (ENV, HENV)),
          f"envs: both environments listed {tail(p, 4)}")

    p = f.check_repo()
    check(p.returncode != 0 and "mainbus tools" in out(p),
          f"no tools: mainbus check names mainbus tools {tail(p, 3)}")
    p = f.mainbus("up", ENV, **under_test.env())
    check(p.returncode != 0 and "mainbus deps" in out(p), f"no collections: mainbus up names mainbus deps {tail(p, 3)}")


def deps_and_tools(f, envs=(HENV,)):
    if not ONLINE:
        seed_collections(f)
        seeded, missing = seed_caches(f)
        check(not missing, f"setup: the release's tool archives are in this machine's ~/.cache/mainbus/tools "
                           f"to seed (mainbus tools --release newest) {missing or ''}")
    start = time.monotonic()
    p = f.mainbus("deps", "--extras", "hcloud")
    check(p.returncode == 0, f"bin/mainbus deps --extras hcloud in the clone {tail(p)}")
    bin_dirs = []
    for env in envs:
        # The code's bin/mainbus with the environment by name, as the docs run it.
        p = f.mainbus("tools", "-e", env)
        bin_dir = f.mainbus("locate", env, "--field", "bin_dir").stdout.strip()
        check(p.returncode == 0 and bin_dir and Path(bin_dir).is_relative_to(f.home)
              and all(os.access(Path(bin_dir, t), os.X_OK) for t in ("sops", "age", "age-keygen", "kubectl")),
              f"mainbus tools -e {env}: the pinned tools into the test HOME's {bin_dir} {tail(p)}")
        bin_dirs.append(Path(bin_dir))
    print(f"     (deps and tools: {time.monotonic() - start:.0f} s)", flush=True)
    return bin_dirs[0]


def check_and_render(f):
    p = f.check_repo()
    text = out(p)
    check(p.returncode == 0, f"mainbus check: mainbus check --all of the fresh env repository passes {tail(p)}")
    for env in (ENV, HENV):
        check(re.search(rf"\b{env}\b.*render", text, re.I | re.S) is not None,
              f"mainbus check: rendered {env}")


def secrets_init(f, bin_dir):
    for env in (ENV, HENV):
        p = f.mainbus("secrets-init", "-e", env)
        sops = yaml.safe_load((f.envrepo / ".sops.yaml").read_text())
        rule = next(r for r in sops["creation_rules"] if r["path_regex"].startswith(f"^clusters/{env}/"))
        key = f.envrepo / f"environments/{env}/.secrets/age.key"
        pub = f.run([bin_dir / "age-keygen", "-y", key]).stdout.strip() if key.is_file() else ""
        secrets = list((f.envrepo / f"clusters/{env}/secrets").rglob("*.sops.yaml"))
        check(p.returncode == 0 and pub and rule["age"] == pub and secrets,
              f"mainbus secrets-init -e {env}: a new age key, its recipient in .sops.yaml, "
              f"{len(secrets)} generated secrets {tail(p)}")
        plain = [str(s) for s in secrets if "ENC[" not in s.read_text()]
        check(not plain, f"mainbus secrets-init -e {env}: every generated secret encrypted {plain or ''}")
        keys = sorted(x.name for x in (f.envrepo / f"environments/{env}/.secrets").iterdir())
        check({"flux-deploy-key", "flux-code-key", "id_ed25519", "rke2-token"} <= set(keys),
              f"mainbus secrets-init -e {env}: the keys in the env repository's .secrets {keys}")
    status = f.git("status", "--porcelain", "--ignored", cwd=f.envrepo).stdout
    check(".secrets" not in "".join(ln for ln in status.splitlines() if not ln.startswith("!!")),
          "env repository: git sees no file of .secrets")
    push_env(f, "secrets-init of fresh and hfresh")


def new_workstation_age_key(f):
    """A second clone of the pushed env repository: the new workstation's
    checkout (its HOME and code are the first's: only the env checkout is
    new). Its .sops.yaml names the age keys, which git does not carry. The
    first checkout's .secrets is the backup; no file of it is printed."""
    original = f.envrepo / f"environments/{ENV}/.secrets"
    missing = [n for n in TIER1 if not (original / n).is_file()]
    check(not missing, f"new workstation: the first checkout has all of tier 1 to restore {missing or ''}")
    second = f.w / "second" / ENV_REPO
    second.parent.mkdir()
    (f.w / "second" / "mainbus").symlink_to(f.code)
    registry = f.home / ".config/mainbus/repos"
    before = registry.read_text()
    registry.write_text(f"{second}\n")

    def fresh_clone():
        shutil.rmtree(second, ignore_errors=True)
        f.git("clone", "-q", f"file://{f.env_remote}", str(second), cwd=f.w)
        return (second / ".sops.yaml").read_text()

    def restore(names):
        secrets = second / f"environments/{ENV}/.secrets"
        secrets.mkdir(mode=0o700, parents=True, exist_ok=True)
        for n in names:
            shutil.copy2(original / n, secrets / n)
            (secrets / n).chmod(0o600)
        return secrets

    try:
        sops_before = fresh_clone()
        p = f.mainbus("secrets-init", "-e", ENV)
        check(p.returncode != 0 and "is missing, but .sops.yaml already encrypts" in out(p)
              and "Restore the key from your backup" in out(p)
              and not (second / f"environments/{ENV}/.secrets/age.key").exists()
              and (second / ".sops.yaml").read_text() == sops_before,
              f"new workstation: secrets-init refuses the lost age key, names the backup, changes nothing {tail(p, 6)}")

        # The hazard: the age key alone, and no node or backup store answers.
        secrets = restore(["age.key"])
        p = f.mainbus("secrets-init", "-e", ENV)
        remade = {n for n in REMADE_WITHOUT_TIER1
                  if not (secrets / n).is_file() or (secrets / n).read_bytes() != (original / n).read_bytes()}
        check(p.returncode == 0 and remade == REMADE_WITHOUT_TIER1,
              f"new workstation, the hazard: with the age key alone secrets-init makes a new "
              f"{', '.join(sorted(REMADE_WITHOUT_TIER1))} (new: {sorted(remade)}) {tail(p, 4)}")

        # As https://docs.hardstaq.com/mainbus/operator-secrets.html
        # says: all of tier 1.
        sops_before = fresh_clone()
        secrets = restore(TIER1)
        p = f.mainbus("secrets-init", "-e", ENV)
        changed = [n for n in TIER1 if (secrets / n).read_bytes() != (original / n).read_bytes()]
        check(p.returncode == 0 and not changed and (second / ".sops.yaml").read_text() == sops_before,
              f"new workstation: with tier 1 restored secrets-init passes and leaves each file of it as it was, "
              f".sops.yaml unchanged {changed or ''} {tail(p)}")
        status = f.git("status", "--porcelain", cwd=second).stdout
        check(status == "", f"new workstation: no committed secret was regenerated {status.splitlines()[:5]}")
    finally:
        registry.write_text(before)


class StubStore:
    """tests/object_store/stub_s3.py as a process: Hetzner Object Storage
    with the backup bucket of hfresh (the hcloud sample's) in the backup
    project, each typed key of its project."""

    def __init__(self, f):
        sample = yaml.safe_load((f.code / "examples/environments/hcloud-sample/inventory/environment.yml")
                                .read_text())["all"]["vars"]["mainbus_env"]
        self.backup, self.logs = sample["backup_store"]["bucket"], sample["logs"]["bucket"]
        self.state = f.t / "stub-s3.json"
        self.state.write_text(json.dumps({
            "region": sample["backup_store"]["region"],
            "keys": {"THROWAWAYKEYID": {"secret": "throwaway-secret", "project": "backup"},
                     "THROWAWAYLOGSKEYID": {"secret": "throwaway-logs-secret", "project": "cluster"}},
            "buckets": {self.backup: {"project": "backup", "lock_enabled": False, "lock": None, "objects": {}}}}))
        self.proc = subprocess.Popen([str(f.code / ".venv/bin/python"), str(f.code / "tests/object_store/stub_s3.py"),
                                      str(self.state)], env=f.env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True)
        self.url = self.proc.stdout.readline().strip()

    def buckets(self):
        return json.loads(self.state.read_text())["buckets"]

    def stop(self):
        self.proc.terminate()
        self.proc.wait(timeout=30)


class StubAPI:
    def __init__(self, f, write, read):
        self.state = f.t / "stub.json"
        self.proc = subprocess.Popen([str(f.code / ".venv/bin/python"), str(f.code / "tests/hcloud_stub/serve.py"),
                                      str(self.state)], env=f.env(STUB_TOKEN=write, STUB_READ_TOKEN=read,
                                                                  STUB_LIFETIME="1800"),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(300):
            if self.state.is_file() and self.state.read_text().strip():
                break
            time.sleep(0.1)
        s = json.loads(self.state.read_text())
        self.url, self.control = s["url"], s["control"]

    def get(self, path):
        with urllib.request.urlopen(self.control + path, timeout=10) as r:
            return json.loads(r.read())

    def stop(self):
        try:
            urllib.request.urlopen(urllib.request.Request(self.control + "/quit", data=b"{}", method="POST"),
                                   timeout=5)
        except OSError:
            pass
        self.proc.wait(timeout=30)


def token():
    import secrets
    import string
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(64))


def hcloud(f, bin_dir):
    write, read = token(), token()
    identities = f.home / ".config/mainbus/operator-identities.txt"
    p = f.mainbus("reserve", "-e", HENV)
    check(p.returncode != 0 and f"mainbus hcloud-token-set -e {HENV} --project cluster" in out(p),
          f"hcloud: mainbus reserve without tokens names mainbus hcloud-token-set {tail(p, 3)}")
    p = f.mainbus("hcloud-operator-recipients", "-e", HENV)
    check(p.returncode != 0 and str(identities) in out(p),
          f"hcloud: the recipients without an operator identity name its path {tail(p, 3)}")
    p = f.mainbus("hcloud-token-set", "-e", HENV, "--project", "cluster", stdin=write + "\n")
    check(p.returncode != 0 and f"mainbus hcloud-operator-recipients -e {HENV}" in out(p),
          f"hcloud: token-set before the recipients names mainbus hcloud-operator-recipients {tail(p, 3)}")
    # The hardware key's identity stub in the place its age plugin writes it
    # (https://docs.hardstaq.com/mainbus/hcloud.html#the-token-ceremony): a
    # throwaway age identity here.
    identities.parent.mkdir(parents=True, exist_ok=True)
    f.run([bin_dir / "age-keygen", "-o", identities])
    p = f.mainbus("hcloud-operator-recipients", "-e", HENV)
    check(p.returncode == 0, f"hcloud: mainbus hcloud-operator-recipients with the operator's identity {tail(p, 3)}")
    for kind, value in (("write", write), ("failover", write)):
        p = f.mainbus("hcloud-token-set", "-e", HENV, "--project", "cluster", "--kind", kind, stdin=value + "\n")
        check(p.returncode == 0, f"hcloud: mainbus hcloud-token-set --project cluster --kind {kind} {tail(p, 3)}")
    moved = identities.with_suffix(".away")
    identities.rename(moved)
    p = f.mainbus("reserve", "-e", HENV)
    check(p.returncode != 0 and f"No operator identities at {identities}" in out(p),
          f"hcloud: mainbus reserve without the hardware key's identity names its path {tail(p, 3)}")
    moved.rename(identities)
    push_env(f, "the operator's recipients and the hfresh tokens")

    stub = StubAPI(f, write, read)
    store = StubStore(f)
    ssh_log, scripts, ssh_dir = f.t / "ssh.log", f.t / "scripts", f.t / "ssh"
    scripts.mkdir()
    ssh_dir.mkdir()
    write_exe(f.stubs / "nodes-ssh", f'#!/bin/bash\nexec "{f.code}/.venv/bin/python" '
                                      f'"{f.code}/tests/hcloud_nodes/stub_ssh.py" "$@"\n')
    # Ansible's own SSH to a node (20-nodes.yml): refused, every call's
    # arguments logged, one file each, NUL-separated (ssh_argv_checks).
    calls = f.t / "ansible-ssh"
    calls.mkdir()
    write_exe(f.stubs / "ansible-ssh", f'#!/bin/bash\nprintf "%s\\0" "$@" >"$(mktemp "{calls}/call.XXXXXX")"\n'
                                       'echo "ssh: connect to host: Connection refused (stub)" >&2\nexit 255\n')
    write_exe(f.stubs / "kubectl-down", "#!/bin/bash\necho 'dial tcp: connection refused (stub)' >&2\nexit 1\n")
    stub_env = dict(STUB_CONTROL=stub.control, STUB_SSH_LOG=str(ssh_log), STUB_SSH_SCRIPTS=str(scripts),
                    STUB_SSH_DIR=str(ssh_dir), STUB_SSH_NODE_DOWN="", MAINBUS_KUBECTL=str(f.stubs / "kubectl-down"))
    extra = {"hcloud_reserve_endpoint": stub.url, "hcloud_image_endpoint": stub.url,
             "hcloud_nodes_endpoint": stub.url, "hcloud_image_ssh": str(f.code / "tests/hcloud_image/stub-ssh"),
             "hcloud_image_ssh_delay": 0, "hcloud_image_poll_delay": 0, "hcloud_image_api_delay": 0,
             "hcloud_nodes_ssh": str(f.stubs / "nodes-ssh"), "hcloud_nodes_ssh_retries": 2,
             "hcloud_nodes_ssh_delay": 0,
             # No docker and no cluster here: the image group and the
             # cluster's own checks on stubs.
             "preflight_docker_check": "true", "preflight_kubectl": str(f.stubs / "kubectl-down"),
             "ansible_ssh_executable": str(f.stubs / "ansible-ssh"),
             # Hetzner Object Storage: the stub store (tests/object_store).
             "object_store_endpoint": store.url}
    ev = ["-e", json.dumps(extra)]
    try:
        p = f.mainbus("reserve", HENV, *ev, **stub_env)
        provider = f.envrepo / f"environments/{HENV}/inventory/provider.yml"
        check(p.returncode == 0 and provider.is_file(), f"hcloud: mainbus reserve on the stub API wrote provider.yml {tail(p)}")
        vpn = yaml.safe_load(provider.read_text())["all"]["vars"]["mainbus_provider_addresses"]["vpn"]
        env_file = f.envrepo / f"environments/{HENV}/inventory/environment.yml"
        env_file.write_text(env_file.read_text().replace("endpoint: 203.0.113.20:51821", f"endpoint: {vpn}:51821"))
        p = f.mainbus("node-image", HENV, *ev, **stub_env)
        check(p.returncode == 0, f"hcloud: mainbus node-image on the stub API and stub ssh {tail(p)}")
        push_env(f, "provider.yml and vpn.endpoint of hfresh")

        mark = stub.get("/log?since=0")["length"]
        p = f.mainbus("up", HENV, *ev, **stub_env)
        writes = [r for r in stub.get(f"/log?since={mark}")["log"] if r["method"] != "GET"]
        check(p.returncode != 0 and f"mainbus secret-set -e {HENV} --file " in out(p) and "mail-relay-upstream" in out(p)
              and "backup/backup-store.sops.yaml" in out(p) and "monitoring/logs-store.sops.yaml" in out(p)
              and "Nothing was changed" in out(p) and not writes,
              f"hcloud: mainbus up's preflight names the typed secrets' mainbus secret-set, no write {tail(p, 8)}")
        typed = f"clusters/{HENV}/secrets/mail-relay/mail-relay-upstream.sops.yaml"
        p = f.mainbus("secret-set", "-e", HENV, "--file", typed, stdin="relay@example.invalid\nthrowaway\n")
        check(p.returncode == 0, f"hcloud: mainbus secret-set of the typed secret {tail(p, 3)}")
        # On hcloud the backup store's key is typed too (Hetzner issues it,
        # https://docs.hardstaq.com/mainbus/backups.html#the-store).
        store_key = f"clusters/{HENV}/secrets/backup/backup-store.sops.yaml"
        p = f.mainbus("secret-set", "-e", HENV, "--file", store_key, stdin="THROWAWAYKEYID\nthrowaway-secret\n")
        check(p.returncode == 0, f"hcloud: mainbus secret-set of the backup store's typed key {tail(p, 3)}")
        # And Loki's, of the cluster project, never a copy of backup-store
        # there (https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets).
        logs = f"clusters/{HENV}/secrets/monitoring/logs-store.sops.yaml"
        p = f.mainbus("secret-set", "-e", HENV, "--file", logs, stdin="THROWAWAYLOGSKEYID\nthrowaway-logs-secret\n")
        check(p.returncode == 0, f"hcloud: mainbus secret-set of the logs bucket's typed key {tail(p, 3)}")
        push_env(f, "the typed secrets of hfresh")

        # A deploy key the code's repository does not take: here its
        # repository gone for one run, as Flux's read would fail.
        away = f.code_remote.with_suffix(".away")
        f.code_remote.rename(away)
        try:
            p = f.mainbus("up", HENV, *ev, **stub_env)
        finally:
            away.rename(f.code_remote)
        hint = f"flux-code-key.pub as a deploy key of file://{f.code_remote}"
        check(p.returncode != 0 and "Flux cannot read" in out(p) and hint in out(p) and "Nothing was changed" in out(p),
              f"hcloud: the code's deploy key not taken: the preflight names the key to add {tail(p, 8)}")

        p = f.mainbus("up", HENV, *ev, **stub_env)
        objects = stub.get("/objects")
        ssh_calls = [c.read_text().rstrip("\0").split("\0") for c in sorted(calls.iterdir())]
        check(len(objects.get("servers", [])) == 3,
              f"hcloud: mainbus up passed its preflight and created the three nodes on the stub {tail(p, 12)}")
        log = Path(re.search(r"^Ansible log: (.*)$", out(p), re.M)[1]).read_text()
        first = log.find("UNREACHABLE!")
        check(p.returncode != 0 and ssh_calls and first > log.find("PLAY [Prepare the nodes]") > 0,
              f"hcloud: mainbus up stops at the first SSH to a node (20-nodes.yml), which no stub serves {tail(p, 6)}")
        buckets = store.buckets()
        check(buckets.get(store.logs, {}).get("project") == "cluster" and buckets[store.backup]["project"] == "backup"
              and len(buckets) == 2,
              f"hcloud: mainbus up created the logs bucket in the cluster project, with logs-store, before the nodes "
              f"{ {n: b['project'] for n, b in buckets.items()} }")
        ssh_argv_checks(f, ssh_calls)
    finally:
        stub.stop()
        store.stop()


def ssh_argv_checks(f, ssh_calls):
    """A workstation's ssh_config must not steer MainBus's SSH. OpenSSH reads
    ~/.ssh/config from the passwd entry's home, never $HOME, so the test
    HOME cannot hold it: the real ssh -G resolves each argument list after
    a -F of a hostile config, and only the arguments' own -F /dev/null (the
    last -F wins) keeps its User and ProxyJump out."""
    hostile = f.t / "hostile-ssh-config"
    hostile.write_text("Host *\n  User nobody\n  ProxyJump nobody@192.0.2.1\n")

    def leaks(argv):
        p = f.run(["ssh", "-G", "-F", hostile, *argv])
        conf = dict(ln.split(" ", 1) for ln in p.stdout.splitlines() if " " in ln)
        return p.returncode != 0 or conf.get("user") == "nobody" or conf.get("proxyjump", "none") != "none"

    check(ssh_calls and all("-F" in c and c[c.index("-F") + 1] == "/dev/null" for c in ssh_calls),
          f"hcloud: Ansible's SSH to the nodes carries -F /dev/null {ssh_calls[:1]}")
    bad = [c for c in ssh_calls if leaks(c)]
    check(ssh_calls and not bad, f"hcloud: ssh -G on Ansible's arguments for the nodes takes nothing of a hostile "
                                 f"ssh_config ({len(ssh_calls)} call(s)) {bad[:1]}")
    # The backup store (libvirt only, never reached here): its arguments as
    # group_vars/backup_store.yml writes them, the one variable in them set.
    common = yaml.safe_load((f.code / "ansible/inventory/group_vars/backup_store.yml").read_text())["ansible_ssh_common_args"]
    argv = [*shlex.split(re.sub(r"\{\{\s*mainbus_known_hosts\s*\}\}", str(f.t / "known_hosts"), common)),
            "-o", "User=root", "192.0.2.10"]
    check("{{" not in " ".join(argv) and not leaks(argv),
          f"backup store: ssh -G on group_vars/backup_store.yml's arguments takes nothing of a hostile ssh_config {argv}")


def libvirt_preflight(f):
    """On libvirt only preflight.yml (which up.yml runs first), from the
    clone, run directly with uv run ansible-playbook and MAINBUS_ENV and
    MAINBUS_CODE_DIR set here: not through bin/mainbus or mainbus up, whose
    next play (00-hypervisor.yml) would touch this machine's libvirt, and
    without the libvirt extra (libvirt-python, an sdist). Its groups
    workstation, environment, secrets, flux, image and cluster; not running
    (it needs libvirt) nor hcloud. A stub virsh (on PATH for this run only)
    and /dev/kvm."""
    write_exe(f.stubs / "virsh", "#!/bin/bash\ncase \"$*\" in *' version') echo 'Compiled against library: "
                                 "libvirt 11.0.0' ;; *) exit 0 ;; esac\n")
    (f.t / "kvm").write_text("")
    extra = {"preflight_checks": ["workstation", "environment", "secrets", "flux", "image", "cluster"],
             "hypervisor_check_kvm_device": str(f.t / "kvm"), "env_secrets_virsh": str(f.stubs / "virsh"),
             "preflight_docker_check": "true", "preflight_kubectl": str(f.stubs / "kubectl-down")}
    inventory = f.mainbus("locate", ENV, "--field", "inventory").stdout.strip()

    def preflight():
        return f.run(["uv", "run", "--quiet", "ansible-playbook", "-i", "ansible/inventory", "-i", inventory,
                      "ansible/playbooks/preflight.yml", "-e", json.dumps(extra)], path=f"{f.path}:{f.stubs}",
                     MAINBUS_ENV=ENV, MAINBUS_CODE_DIR=str(f.code))

    p = preflight()
    check(p.returncode != 0 and f"mainbus secret-set -e {ENV} --file " in out(p) and "Nothing was changed" in out(p),
          f"libvirt: preflight.yml names the typed secret's mainbus secret-set {tail(p, 8)}")
    typed = f"clusters/{ENV}/secrets/mail-relay/mail-relay-upstream.sops.yaml"
    p = f.mainbus("secret-set", "-e", ENV, "--file", typed, stdin="relay@example.invalid\nthrowaway\n")
    check(p.returncode == 0, f"libvirt: mainbus secret-set of the typed secret {tail(p, 3)}")
    push_env(f, "the typed secret of fresh")
    away = f.env_remote.with_suffix(".away")
    f.env_remote.rename(away)
    try:
        p = preflight()
    finally:
        away.rename(f.env_remote)
    hint = f"flux-deploy-key.pub as a deploy key of file://{f.env_remote}"
    check(p.returncode != 0 and "Flux cannot read" in out(p) and hint in out(p) and "Nothing was changed" in out(p),
          f"libvirt: the env repository's deploy key not taken: preflight.yml names the key to add {tail(p, 8)}")
    p = preflight()
    check(p.returncode == 0, f"libvirt: preflight.yml (its six groups, run directly) passes {tail(p, 12)}")


def prepare_offline():
    """Before the network namespace, in the caller's own environment: what
    the offline run takes from uv's caches. .python-version's Python as a
    uv-managed install (the run's PATH has no system Python, so a runner
    whose own python3 satisfied mainbus deps-lint has none), and every wheel
    uv.lock pins with the hcloud extra (mainbus deps-lint syncs without it).
    Where both are there (the workstation) nothing is fetched; where not
    (a fresh CI runner) they are downloaded here, said so, and the run
    itself stays offline."""
    ver = (ROOT / ".python-version").read_text().strip()
    env = dict(os.environ, UV_NO_PROGRESS="1",
               UV_CACHE_DIR=os.environ.get("UV_CACHE_DIR") or str(REAL_HOME / ".cache/uv"),
               UV_PYTHON_INSTALL_DIR=os.environ.get("UV_PYTHON_INSTALL_DIR") or str(REAL_HOME / ".local/share/uv/python"))
    uv = shutil.which("uv") or str(REAL_HOME / ".local/bin/uv")

    def uv_run(*args, offline, **extra):
        e = dict(env, **extra)
        if offline:
            e["UV_OFFLINE"] = "1"
        else:
            e.pop("UV_OFFLINE", None)
        return subprocess.run([uv, *args], cwd=ROOT, env=e, capture_output=True, text=True, check=False)

    p = uv_run("python", "find", "--managed-python", ver, offline=True)
    if p.returncode != 0:
        print(f"NOTE no uv-managed Python {ver} in {env['UV_PYTHON_INSTALL_DIR']}: uv python install {ver}, "
              "online, before the offline run", flush=True)
        p = uv_run("python", "install", ver, offline=False)
        check(p.returncode == 0, f"setup: uv python install {ver} {tail(p, 4)}")
    with tempfile.TemporaryDirectory(prefix="mainbus-fresh-clone-warm-") as warm:
        sync = ("sync", "--frozen", "--no-install-project", "--extra", "hcloud", "--managed-python", "--python", ver)
        p = uv_run(*sync, offline=True, UV_PROJECT_ENVIRONMENT=warm)
        if p.returncode != 0:
            print("NOTE uv's cache lacks wheels uv.lock pins (the hcloud extra): uv sync into a throwaway "
                  "environment, online, before the offline run", flush=True)
            p = uv_run(*sync, offline=False, UV_PROJECT_ENVIRONMENT=warm)
            check(p.returncode == 0, f"setup: uv.lock's wheels into uv's cache {tail(p, 4)}")


def real_env_repos(f):
    """FRESH_CLONE_REAL=yes: every repository of the workstation's registry,
    cloned from its HEAD next to the fresh code, registered in the test
    HOME, and its mainbus check run there (the render offline, throwaway keys,
    no key of the environment read). What git does not carry is looked at
    by name only, never opened."""
    registry = REAL_HOME / ".config/mainbus/repos"
    repos = [Path(ln.strip()) for ln in (registry.read_text().splitlines() if registry.is_file() else [])
             if ln.strip() and not ln.strip().startswith("#")]
    check(repos, f"real: the workstation's registry names environment repositories ({registry})")
    clones, envs = [], []
    for repo in repos:
        name = repo.name

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)

        untracked = [n for n in git("ls-files", "-z", "--others", "--exclude-standard").stdout.split("\0") if n]
        check(not untracked, f"real {name}: no file git neither tracks nor ignores (a fresh clone has none of them; "
                             f"commit or ignore it) {untracked or ''}")
        ignored = [n for n in git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
                   .stdout.split("\0") if n and not re.search(r"(^|/)\.secrets(/|$)", n)]
        if ignored:
            print(f"NOTE real {name}: ignored outside .secrets/, not in a fresh clone: {', '.join(ignored)}", flush=True)
        dirty = [ln[3:] for ln in git("status", "--porcelain", "--untracked-files=no").stdout.splitlines()]
        if dirty:
            print(f"NOTE real {name}: uncommitted changes, not in the clone (it takes HEAD): {', '.join(dirty)}",
                  flush=True)
        ahead = git("rev-list", "--count", "@{upstream}..HEAD")
        if ahead.returncode != 0:
            print(f"NOTE real {name}: no upstream branch: a new machine clones origin, not this HEAD", flush=True)
        elif ahead.stdout.strip() != "0":
            print(f"NOTE real {name}: {ahead.stdout.strip()} commit(s) not pushed as of the last fetch (nothing is "
                  "fetched here): a new machine clones origin, not this HEAD", flush=True)
        clone = f.w / name
        p = f.git("clone", "-q", "--no-hardlinks", f"file://{repo}", str(clone), cwd=f.w)
        head = git("rev-parse", "HEAD").stdout.strip()
        f.git("checkout", "-q", "--detach", head, cwd=clone)
        # Its origin as the real one's (the resolver checks it is flux_sync.url).
        f.git("remote", "set-url", "origin", git("remote", "get-url", "origin").stdout.strip(), cwd=clone)
        secrets = [str(s.relative_to(clone)) for s in clone.glob("environments/*/.secrets")]
        check(p.returncode == 0 and not secrets, f"real {name}: cloned from its HEAD ({head[:12]}), no .secrets came "
                                                 f"along {secrets or ''} {tail(p)}")
        clones.append(clone)
        envs += sorted(e.parent.parent.name for e in clone.glob("environments/*/inventory/environment.yml"))
    for clone in clones:
        p = f.mainbus("repo", "add", clone)
        check(p.returncode == 0, f"real {clone.name}: registered in the test HOME {tail(p, 3)}")
    setup_failed = len(failures)
    deps_and_tools(f, envs)
    if len(failures) != setup_failed:
        return
    for clone in clones:
        p = f.check_repo(clone)
        check(p.returncode == 0, f"real {clone.name}: mainbus check of the fresh clone passes {tail(p)}")


def throughout(f, watched_before):
    home = str(REAL_HOME)
    allowed = [str(f.t), str(f.uv_cache), str(f.uv_python)]
    logs = list((f.home / ".local/state").rglob("*.log"))
    texts = f.outputs + [(str(x), x.read_text(errors="replace")) for x in logs]
    named = []
    for what, text in texts:
        for a in allowed:
            text = text.replace(a, "")
        if home + "/" in text or text.endswith(home):
            named.append(what)
    check(not named, f"throughout: no output or log names the real HOME {named[:3]}")
    tracebacks = [w for w, t in f.outputs if "Traceback (most recent call last)" in t]
    check(not tracebacks, f"throughout: no step ended in a Python traceback {tracebacks[:3]}")
    if not REAL:
        check(logs, f"throughout: bin/mainbus's Ansible logs went to the test HOME ({len(logs)})")
    after = watched()
    changed = sorted(k for k in set(after) | set(watched_before) if after.get(k) != watched_before.get(k))
    check(not changed, f"throughout: the workstation's registry and tools unchanged {changed[:5]}")
    ours = [x.name for x in (REAL_HOME / ".local/state/mainbus/logs").glob("*.log")
            if x.name.startswith((f"{ENV}-", f"{HENV}-"))]
    check(not ours, f"throughout: no log of this test in the workstation's ~/.local/state/mainbus {ours[:3]}")


def watched():
    """The workstation's registry and tools (its logs may change under a
    run of an environment's meanwhile: they are checked by name above)."""
    paths = [REAL_HOME / ".config/mainbus", REAL_HOME / ".cache/mainbus/bin"]
    seen = {}
    for p in paths:
        if p.exists():
            for x in [p, *p.rglob("*")]:
                st = x.lstat()
                seen[str(x)] = (st.st_mtime_ns, st.st_size)
    return seen


def main():
    if not ONLINE and not os.environ.get("FRESH_CLONE_NETNS"):
        prepare_offline()
    netns = in_network_namespace()
    what = "fresh clone of the registry's repositories" if REAL else "fresh clone"
    print(f"{what}: {'online, every cache empty' if ONLINE else 'offline'}"
          f"{', in a network namespace of its own' if netns else ''}", flush=True)
    before = watched()
    f = Fresh()
    start = time.monotonic()
    try:
        upward_leaks(f)
        link_path(f)
        snapshot_code(f)
        clone_code(f)
        if REAL:
            real_env_repos(f)
        else:
            build_env_repo(f)
            before_anything(f)
            setup_failed = len(failures)
            bin_dir = deps_and_tools(f)
            if len(failures) == setup_failed:
                check_and_render(f)
                secrets_init(f, bin_dir)
                new_workstation_age_key(f)
                hcloud(f, bin_dir)
                libvirt_preflight(f)
        throughout(f, before)
    finally:
        print(f"fresh clone: {time.monotonic() - start:.0f} s", flush=True)
        f.cleanup()
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)
    print("\nall passed")

if __name__ == "__main__":
    main()
