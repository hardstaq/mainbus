"""The Ansible collections: requirements.yml pins each to a commit of its Git
repository and names every dependency, what is installed is that, and
scripts/collections.sh (run on a stub uv) installs only when it has to."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
failures = []


def check(ok, what):
    print(f"{'ok  ' if ok else 'FAIL'} {what}")
    if not ok:
        failures.append(what)


text = (ROOT / "requirements.yml").read_text()
pins = yaml.safe_load(text)["collections"]
# The release in the comment after each commit.
releases = dict(re.findall(r"- name: (\S+)\n(?:    .*\n)*?    version: [0-9a-f]{40}  # (\S+)\n", text))
names = {c["name"] for c in pins}
check(all(c.get("type") == "git" and re.fullmatch(r"[0-9a-f]{40}", str(c["version"]))
          and re.fullmatch(r"https://github\.com/ansible-collections/[\w.]+\.git", c["source"])
          and re.fullmatch(r"\d+\.\d+\.\d+", releases.get(c["name"], "")) for c in pins),
      "every collection comes from its Git repository at a full commit, its release named")

manifests = {}
for c in pins:
    f = ROOT.joinpath(".collections", "ansible_collections", *c["name"].split("."), "MANIFEST.json")
    manifests[c["name"]] = json.loads(f.read_text())["collection_info"] if f.is_file() else {}
wrong = {c["name"]: manifests[c["name"]].get("version") for c in pins
         if manifests[c["name"]].get("version") != releases.get(c["name"])}
check(not wrong, f"the installed collections are the named releases {wrong or ''}")
unnamed = {d for m in manifests.values() for d in m.get("dependencies") or {}} - names
check(not unnamed, f"requirements.yml names every dependency, which --no-deps does not install {unnamed or ''}")
users = [p for p in ("bin/mainbus", "cli/src/targets/mod.rs") if "scripts/collections.sh" not in (ROOT / p).read_text()
         or "ansible-galaxy" in (ROOT / p).read_text()]
check(not users, f"bin/mainbus and the CLI install them through scripts/collections.sh alone {users or ''}")

lint = yaml.safe_load((ROOT / ".ansible-lint").read_text())
check(lint.get("offline") is True, "ansible-lint installs no collection of its own (offline), it would ask Galaxy")

with tempfile.TemporaryDirectory(prefix="mainbus-collections-") as tmp:
    t = Path(tmp)
    (t / "scripts").mkdir()
    (t / "bin").mkdir()
    shutil.copy2(ROOT / "scripts/collections.sh", t / "scripts")
    shutil.copy2(ROOT / "requirements.yml", t)
    uv = t / "bin/uv"
    uv.write_text("""#!/usr/bin/env bash
echo "$*" >> calls
[[ -e fail ]] && exit 7
sleep 0.3
sed -n 's/^  - name: //p' requirements.yml | while read -r n; do
  mkdir -p ".collections/ansible_collections/${n/.//}"
  echo '{}' > ".collections/ansible_collections/${n/.//}/MANIFEST.json"
done
""")
    uv.chmod(0o755)

    def run():
        r = subprocess.run([t / "scripts/collections.sh"], cwd="/", capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{t / 'bin'}:{os.environ['PATH']}"})
        calls = (t / "calls").read_text().splitlines() if (t / "calls").exists() else []
        return r.returncode, calls

    (t / "fail").touch()
    rc, calls = run()
    check(rc == 7 and len(calls) == 1 and not (t / ".collections/requirements.yml").exists(),
          "a failed installation fails the command and is not taken for done")
    (t / "fail").unlink()
    rc, calls = run()
    check(rc == 0 and len(calls) == 2 and calls[1] == "run ansible-galaxy collection install -r requirements.yml "
          "-p .collections --no-deps --force", f"the next run installs, without asking Galaxy for dependencies {calls}")
    rc, calls = run()
    check(rc == 0 and len(calls) == 2, "with all of them installed nothing runs, so nothing needs the network")
    shutil.rmtree(t / ".collections/ansible_collections/hetzner")
    rc, calls = run()
    check(rc == 0 and len(calls) == 3, "a missing collection is installed again")
    f = t / "requirements.yml"
    f.write_text(f.read_text().replace("129c528d", "029c528d"))
    rc, calls = run()
    check(rc == 0 and len(calls) == 4, "a moved commit is installed")
    shutil.rmtree(t / ".collections")
    env = {**os.environ, "PATH": f"{t / 'bin'}:{os.environ['PATH']}"}
    both = [subprocess.Popen([t / "scripts/collections.sh"], env=env) for _ in range(3)]
    check([p.wait() for p in both] == [0, 0, 0] and len((t / "calls").read_text().splitlines()) == 5,
          "three at once install once, one after the other")

print("\nall passed" if not failures else f"\n{len(failures)} failed")
sys.exit(1 if failures else 0)
