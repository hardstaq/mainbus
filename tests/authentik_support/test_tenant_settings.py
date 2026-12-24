"""The tenant settings Job's script, offline, against a fake authentik.
Part of mainbus test.

platform/authentik/support/tenant_settings.py signs in with the token of
its own service account (platform/authentik/blueprints/tenant-settings.yaml).
On a new installation the worker applies that blueprint some time after
authentik answers ready, so the token may be refused at first. This proves:

- a refused token (401, then 403 while the role is not yet given) is waited
  for, and the run then sets the settings;
- a second run against settings already right changes nothing;
- a token still refused at the end of the wait fails the run;
- the token never appears in the output.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "platform/authentik/support/tenant_settings.py"
TOKEN = "fake-token-0123456789"
LINKS = [{"name": "Support", "href": "https://git.example.test/mainbus-support/support"},
         {"name": "Mail", "href": "mailto:support@example.test"}]
BASE_URL = "https://auth.example.test"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class Fake:
    """authentik's settings endpoint: refuses the first `refusals` calls
    (401s, then 403s), then serves and patches `settings`. Since authentik
    2026.11 the base URL is never empty once authentik runs (it refuses to
    start without one, the HelmRelease seeds it from AUTHENTIK_WEB__BASE_URL)
    and the API refuses an empty one (authentik/admin/api/settings.py), so
    the fake starts with another address, not with an empty one."""

    def __init__(self, refusals):
        self.refusals = list(refusals)
        self.settings = {"footer_links": [], "impersonation": True, "base_url": "https://seeded.example.test"}
        self.patches = []
        self.auth_seen = set()


def serve(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def accepted(self):
            """False, after answering, while the token is still refused."""
            fake.auth_seen.add(self.headers.get("Authorization"))
            if fake.refusals:
                self.reply(fake.refusals.pop(0), {"detail": "refused"})
                return False
            return True

        def do_GET(self):
            if self.path == "/-/health/ready/":
                return self.reply(200, {})
            if self.path != "/api/v3/admin/settings/":
                return self.reply(404, {})
            if self.accepted():
                self.reply(200, fake.settings)

        def do_PATCH(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body.get("base_url", "x") == "":
                return self.reply(400, {"base_url": ["This field may not be blank."]})
            if self.accepted():
                fake.patches.append(body)
                fake.settings.update(body)
                self.reply(200, fake.settings)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run(fake, tmp, wait="60", base_url=BASE_URL):
    srv = serve(fake)
    try:
        tok = Path(tmp) / "token"
        tok.write_text(TOKEN + "\n")
        env = dict(os.environ, AUTHENTIK_URL=f"http://127.0.0.1:{srv.server_address[1]}", TOKEN_FILE=str(tok),
                   FOOTER_LINKS=json.dumps(LINKS), BASE_URL=base_url, WAIT_SECONDS=wait)
        p = subprocess.run([sys.executable, "-I", str(SCRIPT)], env=env, capture_output=True, text=True,
                           timeout=120, check=False)
        return p.returncode, p.stdout + p.stderr
    finally:
        srv.shutdown()


with tempfile.TemporaryDirectory() as tmp:
    fake = Fake([401, 403])
    rc, out = run(fake, tmp)
    check(rc == 0 and fake.patches == [{"footer_links": LINKS, "impersonation": False, "base_url": BASE_URL}],
          f"a token refused at first (401, then 403) is waited for, then the settings are set (rc {rc})")
    check("not accepted yet" in out, "the wait for the token is logged")
    check(fake.auth_seen == {f"Bearer {TOKEN}"}, "every call carries the mounted token")
    check(TOKEN not in out, "the token never appears in the output")

    fake.patches.clear()
    rc, out = run(fake, tmp)
    check(rc == 0 and fake.patches == [] and "done: 0 change(s)" in out,
          "a second run against settings already right changes nothing")

    # A base URL changed by hand in the admin interface is set back, alone.
    fake.patches.clear()
    fake.settings["base_url"] = "https://elsewhere.example.test"
    rc, out = run(fake, tmp)
    check(rc == 0 and fake.patches == [{"base_url": BASE_URL}] and "done: 1 change(s)" in out,
          "a base URL changed by hand is set back, and nothing else is patched")

    # authentik's base URL rule (admin/models.py, DomainlessURLValidator:
    # http or https; required since 2026.11) and its normalization
    # (admin/utils.py: no trailing slash): anything else fails before any
    # request.
    for bad in ("", "auth.example.test", "ftp://auth.example.test", "https://auth.example.test/"):
        fake.patches.clear()
        rc, out = run(fake, tmp, base_url=bad)
        check(rc == 1 and fake.patches == [] and "BASE_URL" in out,
              f"BASE_URL {bad!r} fails the run without a change")

    fake = Fake([403] * 1000)
    rc, out = run(fake, tmp, wait="3")
    check(rc == 1 and fake.patches == [] and "ERROR" in out and TOKEN not in out,
          "a token still refused when the wait ends fails the run, without the token in the output")

print(f"tenant settings script: {len(failures)} failed")
sys.exit(1 if failures else 0)
