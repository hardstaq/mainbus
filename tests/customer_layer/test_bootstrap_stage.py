"""The customer repository's bootstrap, offline, against a fake Forgejo.
Part of mainbus test.

platform/forgejo/customer-objects/bootstrap.sh seeds the example customer
namespace c-example only where the installation's stage is lab (ADR-0027:
a customer's own installation starts with none). No committed environment
is pre or prod, so the render never sees the other branch; this runs the
script itself, with STAGE lab, pre, prod and empty, against a fake Forgejo
that keeps what it is sent, and proves:

- on lab the example's files are committed under namespaces/c-example/,
  in their own commit, next to the README files;
- on pre, prod or an empty stage nothing under namespaces/c-example/ is
  committed, and the run says the example was not seeded;
- the README files are committed on every stage;
- the branch is master: a new repository is created on
  master and nothing is renamed; an older installation, on main,
  gets master at main's commit, master as the default branch and main
  deleted, its files committed to master, and a second run changes no
  branch; a main that differs from master is kept, with a warning, never
  deleted;
- support/bootstrap.sh carries the same branch block, byte for byte;
- the CI runners' account mainbus-ci is created restricted and private, and
  joins no team: an organisation opts in by adding it to its Owners team
  itself;
- the backfill: team-access.yaml, made
  from the example's file, is created in each namespaces/c-*/ directory that
  lacks it, in one commit, and a file that exists, whatever it holds (the
  operator's file for a sensitive namespace: viewers only; the supported
  variant, and the Job never reads what a file holds, so any other content is
  left as it is too), is never rewritten.

The fake answers only what the script asks, in the compact JSON Forgejo
writes; it is no model of Forgejo's rules.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CO = ROOT / "platform/forgejo/customer-objects"
ADMIN = "forgejo-admin"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class Fake:
    """What the script created, by API path, and the commits it made."""

    def __init__(self):
        self.objects = {}
        self.commits = []
        self.team_id = 7
        self.deleted = []
        self.puts = []

    def listing(self, path):
        """GET .../contents/<dir>: the entries of a directory as Forgejo 15
        writes them (compact, name first, type before _links), from the files
        the script committed or the test put there; [] when there are none."""
        prefix = path + "/"
        seen = {}
        for k in sorted(self.objects):
            if k.startswith(prefix) and "/contents/" in k:
                name, _, rest = k[len(prefix):].partition("/")
                seen[name] = "dir" if rest else seen.get(name, "file")
        return [{"name": n, "path": prefix.split("/contents/", 1)[1] + n, "sha": "e" * 40, "last_commit_sha": "f" * 40,
                 "type": t, "size": 0, "url": "http://x/" + n, "_links": {"self": "http://x/" + n, "git": "", "html": ""}}
                for n, t in seen.items()]


def serve(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body=None):
            raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def path_only(self):
            return self.path.split("?", 1)[0].removeprefix("/api/v1")

        def login(self):
            auth = self.headers.get("Authorization", "")
            return base64.b64decode(auth.removeprefix("Basic ")).decode().split(":", 1)[0] if auth else ""

        def payload(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            p = self.path_only()
            if p == "/version":
                return self.reply(200, {"version": "15.0.10"})
            if p == "/user":
                return self.reply(200, {"id": 1, "login": self.login(), "is_admin": self.login() == ADMIN})
            if p.endswith("/teams/search"):
                teams = [v for k, v in fake.objects.items() if k.startswith("/teams/")]
                return self.reply(200, {"data": teams, "ok": True})
            if p in fake.objects:
                return self.reply(200, fake.objects[p])
            entries = fake.listing(p)
            if entries:
                return self.reply(200, entries)
            self.reply(404, {"message": "not found"})

        def do_POST(self):
            p, body = self.path_only(), self.payload()
            parts = p.strip("/").split("/")
            if p == "/orgs":
                fake.objects[f"/orgs/{body['username']}"] = body
            elif parts[0] == "orgs" and parts[-1] == "repos":
                fake.objects[f"/repos/{parts[1]}/{body['name']}"] = body
                # auto_init: the first commit, on the default branch.
                fake.objects[f"/repos/{parts[1]}/{body['name']}/branches/{body['default_branch']}"] = {
                    "name": body["default_branch"], "commit": {"id": "1" * 40}}
            elif parts[0] == "repos" and parts[-1] == "branches":
                old = fake.objects.get(f"{p}/{body['old_branch_name']}")
                if old is None:
                    return self.reply(404, {"message": "old branch not found"})
                fake.objects[f"{p}/{body['new_branch_name']}"] = {"name": body["new_branch_name"],
                                                                 "commit": dict(old["commit"])}
            elif p == "/admin/users":
                fake.objects[f"/users/{body['username']}"] = body
            elif p in ("/admin/quota/rules", "/admin/quota/groups"):
                fake.objects[f"{p}/{body['name']}"] = body
            elif parts[0] == "orgs" and parts[-1] == "teams":
                team = {"id": fake.team_id, "name": body["name"]} | body
                fake.objects[f"/teams/{fake.team_id}"] = team
                return self.reply(201, team)
            elif parts[0] == "repos" and parts[-1] == "contents":
                if f"/repos/{parts[1]}/{parts[2]}/branches/{body['branch']}" not in fake.objects:
                    return self.reply(404, {"message": "branch does not exist"})
                fake.commits.append(body)
                for f in body["files"]:
                    fake.objects[f"{p}/{f['path']}"] = {"sha": "0" * 40}
            else:
                return self.reply(404, {"message": f"fake: no POST {p}"})
            self.reply(201, {})

        def do_PATCH(self):
            p, body = self.path_only(), self.payload()
            if p in fake.objects:
                fake.objects[p] = fake.objects[p] | body
            self.reply(200, fake.objects.get(p, {}))

        def do_PUT(self):
            self.payload()
            fake.puts.append(self.path_only())
            self.reply(204)

        def do_DELETE(self):
            p = self.path_only()
            if "/branches/" in p:
                if fake.objects.pop(p, None) is None:
                    return self.reply(404, {"message": "branch not found"})
                fake.deleted.append(p)
            self.reply(204)

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run(stage, work, fake=None):
    """bootstrap.sh with STAGE=stage against fake, a new one by default:
    (rc, output, fake)."""
    fake = fake or Fake()
    server = serve(fake)
    try:
        # The script's scratch directory is /tmp/bootstrap in the Job (its
        # own emptyDir); here a directory of this run.
        script = (CO / "bootstrap.sh").read_text()
        check(script.count("\nTMP=/tmp/bootstrap\n") == 1, "bootstrap.sh keeps its scratch files in TMP=/tmp/bootstrap")
        copy = work / f"bootstrap-{stage or 'empty'}.sh"
        tmp = work / f"tmp-{stage or 'empty'}-{len(list(work.iterdir()))}"
        copy.write_text(script.replace("\nTMP=/tmp/bootstrap\n", f"\nTMP={tmp}\n"))
        secrets = {}
        for name, login in (("admin", ADMIN), ("bot", "mainbus-flux"), ("images", "mainbus-images"),
                            ("ui", "mainbus-ui"), ("ci", "mainbus-ci")):
            d = work / f"secret-{name}"
            d.mkdir(exist_ok=True)
            (d / "username").write_text(login)
            (d / "password").write_text("Password0" + name)
            secrets[name] = str(d)
        env = {"PATH": os.environ["PATH"], "FORGEJO_URL": f"http://127.0.0.1:{server.server_port}",
               "ORG": "mainbus-operator", "ORG_FULL_NAME": "MainBus operator", "ORG_DESCRIPTION": "Operator",
               "REPO": "customer-objects", "REPO_DESCRIPTION": "Customer namespaces", "DOMAIN": "example.test",
               "STAGE": stage, "EXAMPLE": "c-example", "ADMIN_DIR": secrets["admin"], "BOT_DIR": secrets["bot"],
               "IMAGES_DIR": secrets["images"], "UI_DIR": secrets["ui"], "CI_DIR": secrets["ci"],
               "IMAGES_TEAM": "images",
               "IMAGES_TEAM_DESCRIPTION": "Images", "QUOTA_GROUP": "mainbus-unlimited",
               "REPO_DIR": str(CO / "repo"), "EXAMPLE_DIR": str(CO / "example")}
        p = subprocess.run(["bash", str(copy)], env=env, capture_output=True, text=True, timeout=120, check=False)
        return p.returncode, p.stdout + p.stderr, fake
    finally:
        server.shutdown()
        server.server_close()


REPO = "/repos/mainbus-operator/customer-objects"


def old_installation(main_sha, master_sha=None):
    """A Forgejo as an installation of an older version left it:
    the repository on main, with the README files."""
    fake = Fake()
    fake.objects[REPO] = {"name": "customer-objects", "default_branch": "main", "private": True}
    fake.objects[f"{REPO}/branches/main"] = {"name": "main", "commit": {"id": main_sha}}
    if master_sha:
        fake.objects[f"{REPO}/branches/master"] = {"name": "master", "commit": {"id": master_sha}}
    return fake


def branch_cases(work):
    rc, out, fake = run("prod", work)
    check(rc == 0 and f"{REPO}/branches/master" in fake.objects and f"{REPO}/branches/main" not in fake.objects
          and fake.objects[REPO]["default_branch"] == "master" and not fake.deleted
          and "branch main: none" in out and "branch master: created" not in out,
          f"a new repository is created on master, nothing renamed {fake.deleted} {out[-300:]}")
    check(fake.commits and all(c["branch"] == "master" for c in fake.commits),
          f"a new repository: the files are committed to master {[c['branch'] for c in fake.commits]}")

    sha = "2" * 40
    rc, out, fake = run("prod", work, old_installation(sha))
    check(rc == 0 and fake.objects.get(f"{REPO}/branches/master", {}).get("commit", {}).get("id") == sha
          and fake.objects[REPO]["default_branch"] == "master" and fake.deleted == [f"{REPO}/branches/main"]
          and "branch master: created at main's commit 222222222222" in out
          and "branch main: deleted, master has its commit" in out,
          f"an installation on main: master at main's commit, the default, main deleted {fake.deleted} {out[-400:]}")
    check(fake.commits and all(c["branch"] == "master" for c in fake.commits),
          f"an installation on main: the files are committed to master {[c['branch'] for c in fake.commits]}")
    rc, out, fake = run("prod", work, fake)
    check(rc == 0 and fake.deleted == [f"{REPO}/branches/main"] and "branch main: none" in out
          and "default branch master, unchanged" in out and "branch master: created" not in out,
          f"a second run on the migrated repository changes no branch {out[-300:]}")

    rc, out, fake = run("prod", work, old_installation("3" * 40, "4" * 40))
    check(rc == 0 and f"{REPO}/branches/main" in fake.objects and not fake.deleted
          and "WARNING: branch main at 333333333333 differs from master at 444444444444: main kept" in out
          and fake.objects[REPO]["default_branch"] == "master",
          f"a main that differs from master is kept, said, never deleted {fake.deleted} {out[-300:]}")

    def block(path):
        s = path.read_text()
        start = s.index("# --- Branch ---")
        return s[start:s.index("\n# --- ", start + 1)]

    check(block(CO / "bootstrap.sh") == block(ROOT / "platform/forgejo/support/bootstrap.sh"),
          "the support repository's bootstrap has the same branch block, byte for byte")


CONTENTS = f"{REPO}/contents"
BASE_FILES = ("namespace.yaml", "quota.yaml", "limits.yaml", "access.yaml")


def installation_with(namespaces):
    """A repository as an installation before the groups left it, plus the
    given namespaces: {name: [files]}, each file already there."""
    fake = old_installation("1" * 40)
    fake.objects[f"{REPO}/branches/master"] = {"name": "master", "commit": {"id": "1" * 40}}
    fake.objects[REPO]["default_branch"] = "master"
    for name, names in namespaces.items():
        for f in names:
            fake.objects[f"{CONTENTS}/namespaces/{name}/{f}"] = {"sha": "d" * 40}
    return fake


def created(fake):
    """(path, operation, text) of every file the script committed."""
    return [(f["path"], f["operation"], base64.b64decode(f["content"]).decode() if "content" in f else "")
            for c in fake.commits for f in c["files"]]


def backfill_cases(work):
    """The backfill of team-access.yaml (with the customer groups): a
    namespace made before the groups gets the file; one that
    has it, in any form, is never touched, so an operator's file for a
    namespace no developer may enter survives every run of the Job."""
    template = (CO / "example/team-access.yaml").read_text()
    viewers = template.split("\n---\n")[1].replace("c-example", "c-hr").replace(
        "  name: customer-viewers-view\n", "  name: customer-viewers-view\n  annotations:\n"
        "    mainbus.hardstaq.com/developers: excluded\n")
    only_viewers = ("---\n# Developers are kept out of this namespace on purpose (the operator).\n"
                    + viewers)
    marker = "---\n# No team access here: the operator keeps developers and viewers out of this namespace.\n"
    fake = installation_with({
        "c-old": BASE_FILES,
        "c-old-2": BASE_FILES,
        "c-new": (*BASE_FILES, "team-access.yaml"),
        "c-hr": (*BASE_FILES, "team-access.yaml"),
        "c-vault": (*BASE_FILES, "team-access.yaml"),
    })
    # What the operator committed for the two sensitive namespaces.
    fake.objects[f"{CONTENTS}/namespaces/c-hr/team-access.yaml"] = {"sha": "a" * 40, "content": only_viewers}
    fake.objects[f"{CONTENTS}/namespaces/c-vault/team-access.yaml"] = {"sha": "b" * 40, "content": marker}
    fake.objects[f"{CONTENTS}/namespaces/not-a-customer/notes.yaml"] = {"sha": "c" * 40}
    rc, out, fake = run("prod", work, fake)
    got = created(fake)
    team = [(p, op, text) for p, op, text in got if p.endswith("/team-access.yaml")]
    check(rc == 0 and sorted(p for p, _, _ in team) == ["namespaces/c-old-2/team-access.yaml",
                                                        "namespaces/c-old/team-access.yaml"],
          f"backfill: team-access.yaml is added to the namespaces that lack it, and to no other {sorted(p for p, _, _ in team)}"
          f" {out[-300:] if rc else ''}")
    check(all(op == "create" for _, op, _ in team) and all(op == "create" for _, op, _ in got),
          f"backfill: every file is created, none updated or deleted {sorted({op for _, op, _ in got})}")
    for path, _, text in team:
        ns = path.split("/")[1]
        check(text == template.replace("c-example", ns) and f"namespace: {ns}\n" in text
              and text.count("c-example") == 0 and text.count(f"namespace: {ns}\n") == 2,
              f"backfill: {path} is the example's file for {ns}, edit for developers and view for viewers")
    check(len([c for c in fake.commits if any(f["path"].endswith("/team-access.yaml") for f in c["files"])]) == 1,
          "backfill: one commit for all of them")
    check(not [p for p, _, _ in got if "/c-hr/" in p or "/c-vault/" in p or "/c-new/" in p or "not-a-customer" in p],
          "backfill: a namespace with its own team-access.yaml (viewers only, or a marker with no binding), one that "
          "has the standard one, and a directory that is no customer namespace are left alone")
    check("team-access.yaml: c-old: to create" in out and "team-access.yaml: c-hr: present, untouched" in out
          and "team-access.yaml: c-vault: present, untouched" in out, f"backfill: the log says what it did {out[-600:]}")
    # A second run, on what the first left: nothing to add, nothing rewritten.
    before = len(fake.commits)
    rc, out, fake = run("prod", work, fake)
    again = [f["path"] for c in fake.commits[before:] for f in c["files"] if f["path"].endswith("/team-access.yaml")]
    check(rc == 0 and not again and "team-access.yaml: c-old: present, untouched" in out,
          f"backfill: a second run adds and rewrites no team-access.yaml {again}")
    # No namespaces directory at all (the repository's first run on a
    # customer installation before its README is pushed): nothing to do.
    rc, out, fake = run("prod", work, old_installation("2" * 40))
    check(rc == 0 and not [p for p, _, _ in created(fake) if p.endswith("/team-access.yaml")],
          f"backfill: no namespace, no team-access.yaml {out[-200:]}")


def main():
    work = Path(tempfile.mkdtemp(prefix="mainbus-bootstrap-test-"))
    example = sorted(f.name for f in (CO / "example").glob("*.yaml"))
    try:
        for stage in ("lab", "pre", "prod", ""):
            rc, out, fake = run(stage, work)
            committed = [f["path"] for c in fake.commits for f in c["files"]]
            seeded = sorted(p.removeprefix("namespaces/c-example/") for p in committed
                            if p.startswith("namespaces/c-example/"))
            check(rc == 0 and "done: " in out,
                  f"STAGE={stage!r}: the script runs to the end (rc {rc}) {'' if rc == 0 else out[-400:]}")
            check({"README.md", "namespaces/README.md"} <= set(committed),
                  f"STAGE={stage!r}: the README files are committed {committed}")
            ci_user = fake.objects.get("/users/mainbus-ci") or {}
            check(ci_user.get("restricted") is True and ci_user.get("visibility") == "private"
                  and "is_admin" not in ci_user and "admin" not in ci_user
                  and not [p for p in fake.puts if p.endswith("/members/mainbus-ci")]
                  and "account mainbus-ci: created" in out,
                  f"STAGE={stage!r}: the account mainbus-ci is created restricted and private, in no team "
                  f"{ci_user} {fake.puts}")
            if stage == "lab":
                check(seeded == example and any(c["message"] == "Example customer namespace c-example (lab only)"
                                                and all(f["path"].startswith("namespaces/c-example/")
                                                        for f in c["files"]) for c in fake.commits),
                      f"STAGE=lab: c-example is seeded, every example file in its own commit {seeded}")
            else:
                check(not seeded and f"example c-example: not seeded (stage {stage})" in out,
                      f"STAGE={stage!r}: nothing under namespaces/c-example/ is committed, and the run says so"
                      f" {committed}")
        branch_cases(work)
        backfill_cases(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} bootstrap check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
