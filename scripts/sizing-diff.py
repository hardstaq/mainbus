"""What Flux would apply differently for an environment between two code
refs, offline (ADR-0044): the effective builds of tests/render/effective.py
for the environment's clusters/<env>, its layout and every Kustomization on
platform/, with this checkout (or --head) against --base, diffed object by
object.

    sizing-diff.py --repo DIR [--env ENV ...] --base REF [--head REF] [--flux-values FILE]

--repo is an environment repository (or examples/); --env limits it to some
of its environments (default: every one with a release). --base and --head
are refs of this checkout's Git repository, extracted with git archive
(platform/ and layouts/ only); without --head the working tree is used as
it is. The environment's values are its ConfigMap mainbus-environment as
this checkout renders it (tests/render/render.yml with throwaway keys, as
mainbus check does; an hcloud environment needs its provider.yml), or the
file --flux-values names (with one --env). Both refs are substituted with
those values: a key only the newer code writes (a sizing override) is
unused by the older one, and a ${v:=default} needs no key.

Prints each environment's differing objects as a unified diff, or that there
is none. Exit 0 when nothing differs, 1 when something does, 2 when a
build, a render or the arguments fail. Reads no cluster and no secret.
"""

import argparse
import difflib
import importlib.util
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

CODE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE_DIR / "tests/render"))
from effective import EffectiveError, configmap_values, effective  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fail(msg):
    print(f"sizing-diff: {msg}", file=sys.stderr)
    sys.exit(2)


def extract(ref, dest):
    """platform/ and layouts/ of this repository at ref, into dest."""
    r = subprocess.run(["git", "-C", str(CODE_DIR), "archive", "--format=tar", ref, "platform", "layouts"],
                       capture_output=True)
    if r.returncode != 0:
        fail(f"git archive {ref}: {r.stderr.decode(errors='replace').strip()}")
    Path(dest).mkdir(parents=True, exist_ok=True)
    archive = Path(dest) / "code.tar"
    archive.write_bytes(r.stdout)
    with tarfile.open(archive) as t:
        t.extractall(dest, filter="data")
    archive.unlink()
    return Path(dest)


def objects(text):
    """{kind/namespace/name: object} of a canonical build."""
    out = {}
    for line in text.splitlines():
        if line.strip():
            o = json.loads(line)
            m = o.get("metadata") or {}
            out[f"{o.get('kind')}/{m.get('namespace') or '-'}/{m.get('name')}"] = o
    return out


def diff(env, base, head):
    """The unified diff lines between two effective build sets."""
    lines = []
    for name in sorted(set(base) | set(head)):
        b, h = objects(base.get(name, "")), objects(head.get(name, ""))
        for key in sorted(set(b) | set(h)):
            if b.get(key) == h.get(key):
                continue
            bt = yaml.safe_dump(b[key], sort_keys=True).splitlines() if key in b else []
            ht = yaml.safe_dump(h[key], sort_keys=True).splitlines() if key in h else []
            lines += difflib.unified_diff(bt, ht, f"base {env}/{name} {key}", f"head {env}/{name} {key}", lineterm="")
    return lines


def main():
    cli = argparse.ArgumentParser(description="The effective diff of environments between two code refs.")
    cli.add_argument("--repo", required=True, help="the environment repository (or examples/)")
    cli.add_argument("--env", action="append", default=[], help="an environment of it (default: every one)")
    cli.add_argument("--base", required=True, help="the code ref to compare with, as git names it")
    cli.add_argument("--head", help="the code ref to compare (default: this working tree)")
    cli.add_argument("--flux-values", help="the ConfigMap mainbus-environment to substitute with (one --env)")
    args = cli.parse_args()
    repo = Path(args.repo).resolve()
    if not (repo / "environments").is_dir():
        fail(f"{repo} has no environments/: name an environment repository")
    envs = args.env or sorted(p.name for p in (repo / "environments").iterdir()
                              if (p / "inventory/environment.yml").is_file())
    if args.flux_values and len(envs) != 1:
        fail("--flux-values is one environment's ConfigMap: name that environment with --env")
    check = load("mainbus_check", CODE_DIR / "scripts/mainbus_check.py")
    changed = False
    with tempfile.TemporaryDirectory(prefix="sizing-diff-") as tmp:
        tmp = Path(tmp)
        base_root = extract(args.base, tmp / "base")
        head_root = extract(args.head, tmp / "head") if args.head else CODE_DIR
        for env in envs:
            e = (yaml.safe_load((repo / "environments" / env / "inventory/environment.yml").read_text())
                 or {}).get("all", {}).get("vars", {}).get("mainbus_env") or {}
            if not e.get("release"):
                print(f"== {env}: no release, no platform: nothing to compare")
                continue
            if args.flux_values:
                values = configmap_values(args.flux_values)
            else:
                out = tmp / f"render-{env}"
                r = check.render(repo / "environments" / env, out)
                if r.returncode != 0:
                    fail(f"{env}: tests/render/render.yml failed:\n{check.tail(r)}")
                values = configmap_values(out / "mainbus-environment.yaml")
            try:
                base = effective(repo, env, values, code_root=base_root)
                head = effective(repo, env, values, code_root=head_root)
            except EffectiveError as e:
                fail(f"{env}: {e}")
            lines = diff(env, base, head)
            head_name = args.head or "the working tree"
            if lines:
                changed = True
                print(f"== {env}: what Flux applies differs between {args.base} and {head_name}")
                print("\n".join(lines))
            else:
                print(f"== {env}: no difference between {args.base} and {head_name} "
                      f"({len(head)} builds: clusters/{env}, platform and every Kustomization on platform/)")
    sys.exit(1 if changed else 0)


if __name__ == "__main__":
    main()
