"""Proves in local Docker that mainbus kubeconfig signs a person in with the device code
grant (RFC 8628) at authentik, on the image the release file pins (2026.11.1) with every
blueprint of this checkout, and that no device code yields a token
without the person's consent click, every time (ADR-0017). No
cluster, no installation, no lab is touched.

    uv run python tests/cluster_access/device_code_live.py [--keep]

Needs docker, the images the newest release file pins (pulled when missing) and the pinned
Rust: the CLI is the suites' debug build (tests/bin/under_test.py), bin/mainbus runs it
through MAINBUS_CLI_BIN, since a release build never reads MAINBUS_KUBECONFIG_AUTHENTIK or
MAINBUS_KUBECONFIG_UI (TEST_HOOKS). Not part of mainbus test, like its siblings
tests/customer_layer/authentik_groups_live.py and authentik_upgrade_live.py, whose
scratch stack it reuses; the expected output is kept in
tests/cluster_access/device_code_live.expected. Run it before a release that changes
authentik's version, the blueprint kubernetes.yaml or device-code.yaml, or the verb
(https://docs.hardstaq.com/mainbus/cluster-access.html#a-kubeconfig-from-any-browser-mainbus-kubeconfig).

What it runs (the containers are named authentik-devicecode-proof-<part> and removed at the
end unless --keep; the people it makes exist only in the scratch database; their passwords
are scratch values and no token is printed, only claims):

  - every blueprint applies, with the device code flow on the default brand; the client
    kubernetes-device has the device code grant alone, kubelogin's kubernetes no longer has
    it, and both authorize through mainbus-cluster-authorization, whose one stage is a consent
    stage in mode always_require;
  - the consent, never remembered: a person signed in once opens a device code's complete URL
    (https://auth.<domain>/device?code=...) three times in a row, three codes: each time the
    flow stops at the consent, with the warning, the token endpoint answers
    authorization_pending until the click, and the ID token only after it; the same with the
    code typed at /device; a code asked for with offline_access gives no refresh token, and
    the client kubernetes gets no device code at all;
  - the real CLI (bin/mainbus kubeconfig -e devproof), its environment a scratch
    repository registered through MAINBUS_REPOS (environment.yml, an administrator
    kubeconfig with a client certificate that must not be copied, mainbus-ca), authentik
    at its loopback port (MAINBUS_KUBECONFIG_AUTHENTIK, the tests' only way past
    https://auth.<domain>);
  - a person of the customer, signed out, opens the complete URL as a browser would
    (authentik's flow executor, its cookies and CSRF header), signs in, reaches the consent
    and waits: the CLI keeps polling and writes nothing; after the click it writes the file:
    its mode, the cluster of the administrator's kubeconfig, nothing of its client
    certificate, a token with aud kubernetes-device, the per-application issuer, exp 24 hours
    after iat, the groups claim, and what the CLI says;
  - the operator, signed out, opens the bare URL and types the code, and consents: the
    groups claim holds mainbus-admins (the operator's own, claims.yaml);
  - the file kubectl reads (the pinned kubectl, `config view`, offline);
  - a customer without the environment repository: a copy of the built binary alone, in a
    directory of its own, PATH /usr/bin:/bin, `kubeconfig --domain scratch.test`, the MainBus
    UI's /kubectl/cluster from a stand-in on a loopback port (MAINBUS_KUBECONFIG_UI; the
    real UI needs an https issuer, which this scratch authentik is not): the file has the
    document's cluster and the person's token of the document's issuer; a document whose
    issuer is another host is refused before any device code; the operator's token with
    --domain is refused after the sign-in and nothing is written;
  - no overwrite without --force, and --force replaces it;
  - a code that expires before the sign-in (its expiry moved back in the database): the
    CLI says so and writes nothing;
  - kubelogin's grant still works, through the same consent: the authorization code with
    PKCE at kubelogin's loopback redirect URI, then the refresh token, each ID token 24 hours;
  - scripts/authentik_revoke_kubernetes_tokens.py, the one-time upgrade step, through ak shell:
    it deletes the refresh and access tokens of kubernetes, kubelogin's latest refresh token
    is then refused, and a second run finds nothing.
"""

import argparse
import base64
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/customer_layer"))
sys.path.insert(0, str(ROOT / "tests/bin"))
import authentik_groups_live as g  # noqa: E402 (the scratch stack and the checks)
import authentik_upgrade_live as u  # noqa: E402 (every blueprint, with its Flux values)
import under_test  # noqa: E402 (the CLI's debug build, which reads the test variables)
from newest_release import NAME as RELEASE  # noqa: E402 (g puts tests/ on the path)

check = g.check
ENV = "devproof"
GRANT = "urn:ietf:params:oauth:grant-type:device_code"
KUBECTL = Path.home() / f".cache/mainbus/bin/{RELEASE}/kubectl"
# A CA and a client certificate in the scratch administrator kubeconfig: placeholders, the CLI
# only checks the CA is a PEM certificate and must never copy the client's.
CA_PEM = b"-----BEGIN CERTIFICATE-----\nMIIBscratchclusterca\n-----END CERTIFICATE-----\n"
CLIENT_MARK = "c2NyYXRjaC1hZG1pbi1jbGllbnQtY2VydA"

PEOPLE = '''
import json
from authentik.core.models import Group, User
from authentik.stages.password.models import PasswordDevice
for name, groups in (("dev1", ["customer-developers"]), ("op1", ["mainbus-admins"])):
    u, _ = User.objects.get_or_create(username=name, defaults={"name": name})
    PasswordDevice.set_password(u, "scratch-pw-" + name, signal=False)
    for gr in groups:
        Group.objects.get(name=gr).users.add(u)
print("OUT " + json.dumps({n: sorted(x.name for x in User.objects.get(username=n).groups.all())
                           for n in ("dev1", "op1")}))
'''

SETUP = '''
import json
from authentik.brands.models import Brand
from authentik.flows.models import FlowStageBinding
from authentik.providers.oauth2.models import OAuth2Provider
p = OAuth2Provider.objects.get(client_id="kubernetes-device")
k = OAuth2Provider.objects.get(client_id="kubernetes")
b = Brand.objects.get(domain="authentik-default")
from authentik.providers.oauth2.models import ScopeMapping
from authentik.stages.consent.models import ConsentStage
bindings = list(FlowStageBinding.objects.filter(target=p.authorization_flow).order_by("order"))
stages = [x.stage.name for x in bindings]
modes = [c.mode for c in ConsentStage.objects.filter(pk__in=[x.stage.pk for x in bindings])]
scopes = sorted(m.scope_name for m in ScopeMapping.objects.filter(pk__in=p.property_mappings.values("pk")))
print("OUT " + json.dumps({"grants": p.grant_types, "access_token_validity": p.access_token_validity,
                           "access_code_validity": p.access_code_validity,
                           "scopes": scopes,
                           "flow": p.authorization_flow.slug, "kubelogin_flow": k.authorization_flow.slug,
                           "stages": stages, "modes": modes,
                           "kubelogin_grants": k.grant_types,
                           "kubelogin_refresh_token_validity": k.refresh_token_validity,
                           "device_flow": b.flow_device_code.slug if b.flow_device_code else None,
                           "authentication": b.flow_device_code.authentication if b.flow_device_code else None,
                           "title": b.branding_title}))
'''

EXPIRE = '''
import json
from datetime import timedelta
from django.utils.timezone import now
from authentik.providers.oauth2.models import DeviceToken
n = DeviceToken.objects.filter(user_code=CODE).update(expires=now() - timedelta(seconds=1))
print("OUT " + json.dumps({"expired": n}))
'''


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Browser:
    """A browser as far as authentik's flows go: cookies, redirects, the flow executor's API
    (what authentik's flow interface calls), its CSRF header."""

    def __init__(self, base, consent=True):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), NoRedirect)
        self.trail = []
        # consent False: visit() stops at the consent stage and returns "ak-stage-consent",
        # its challenge in self.consent_challenge; approve() clicks it and goes on.
        self.consent = consent
        self.consent_challenge = None
        self.paused = None

    def req(self, method, path, body=None):
        url = path if path.startswith("http") else self.base + path
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        csrf = [c.value for c in self.jar if c.name == "authentik_csrf"]
        if csrf:
            headers["X-authentik-CSRF"] = csrf[0]
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, method=method, data=data, headers=headers)
        try:
            with self.op.open(r, timeout=30) as resp:
                return resp.status, resp.headers, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode()

    @staticmethod
    def local(url):
        return urllib.parse.urlparse(url)._replace(scheme="", netloc="").geturl()

    def visit(self, location, user, password, code=None):
        """Follows redirects and answers each flow's challenges until the device code's finish stage,
        or a redirect outside authentik (kubelogin's loopback URI), which is returned; or, with
        consent False, until the consent stage."""
        self.creds = (user, password, code)
        return self._go(location)

    def approve(self):
        """Clicks the consent the last visit stopped at, then goes on as visit() does."""
        slug, api, ch = self.paused
        self.paused = None
        st, h, text = self.req("POST", api, {"component": "ak-stage-consent", "token": ch["token"]})
        return self._go(None, (slug, api, st, h, text))

    def _go(self, location, resume=None):
        user, password, code = self.creds
        for _ in range(40):
            if resume:
                slug, api, st, h, text = resume
                resume = None
                while st in (301, 302) and "/api/v3/flows/executor/" in h["Location"]:
                    st, h, text = self.req("GET", h["Location"])
                if st >= 400:
                    raise SystemExit(f"flow {slug}: the consent answered {st}: {text[:300]}")
                location = self._flow(slug, api, text)
                if location.startswith("ak-"):
                    return location
                continue
            if location.startswith("http://localhost:"):
                return location
            if not location.startswith("/if/flow/"):
                st, h, _ = self.req("GET", location)
                self.trail.append(f"GET {location.split('?')[0]} {st}")
                if st not in (301, 302):
                    raise SystemExit(f"{location}: {st}, no redirect")
                loc = h["Location"]
                location = loc if loc.startswith("http://localhost:") else self.local(loc)
                continue
            p = urllib.parse.urlparse(location)
            slug = p.path.split("/")[3]
            api = f"/api/v3/flows/executor/{slug}/?query={urllib.parse.quote(p.query)}"
            st, h, text = self.req("GET", api)
            location = self._flow(slug, api, text)
            if location.startswith("ak-"):
                return location
        raise SystemExit("the flow did not end")

    def _flow(self, slug, api, text):
        """Answers one flow's challenges: the next location, or the component it ends (or stops) at."""
        user, password, code = self.creds
        while True:
            ch = json.loads(text)
            comp = ch.get("component")
            self.trail.append(f"flow {slug}: {comp}")
            if comp == "ak-stage-identification":
                body = {"component": comp, "uid_field": user}
            elif comp == "ak-stage-password":
                body = {"component": comp, "password": password}
            elif comp == "ak-provider-oauth2-device-code":
                body = {"component": comp, "code": code}
            elif comp == "ak-stage-consent":
                self.consent_challenge = ch
                if not self.consent:
                    self.paused = (slug, api, ch)
                    return comp
                body = {"component": comp, "token": ch["token"]}
            elif comp == "ak-provider-oauth2-device-code-finish":
                return comp
            elif comp == "xak-flow-redirect":
                return ch["to"] if ch["to"].startswith("http://localhost:") else self.local(ch["to"])
            else:
                raise SystemExit(f"flow {slug}: unexpected challenge {comp}: {str(ch)[:300]}")
            st, h, text = self.req("POST", api, body)
            while st in (301, 302) and "/api/v3/flows/executor/" in h["Location"]:
                st, h, text = self.req("GET", h["Location"])
            if st >= 400:
                raise SystemExit(f"flow {slug}: {comp} answered {st}: {text[:300]}")


def claims(jwt):
    p = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


def post_form(base, path, form):
    r = urllib.request.Request(base + path, data=urllib.parse.urlencode(form).encode(), method="POST")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def scratch_env(tmp):
    """A scratch environment repository with the .secrets mainbus up leaves behind."""
    repo = tmp / "env-repo"
    env_dir = repo / "environments" / ENV
    (env_dir / "inventory").mkdir(parents=True)
    (env_dir / ".secrets").mkdir()
    (env_dir / "inventory/environment.yml").write_text(
        f"all:\n  vars:\n    mainbus_env:\n      name: {ENV}\n      domain: scratch.test\n      stage: lab\n")
    admin = env_dir / ".secrets/kubeconfig"
    ca = base64.b64encode(CA_PEM).decode()
    admin.write_text(
        "apiVersion: v1\nclusters:\n- cluster:\n"
        f"    certificate-authority-data: {ca}\n    server: https://10.17.3.10:6443\n  name: mainbus-{ENV}\n"
        f"contexts:\n- context:\n    cluster: mainbus-{ENV}\n    user: mainbus-{ENV}\n  name: mainbus-{ENV}\n"
        f"current-context: mainbus-{ENV}\nkind: Config\npreferences: {{}}\nusers:\n- name: mainbus-{ENV}\n"
        f"  user:\n    client-certificate-data: {CLIENT_MARK}\n    client-key-data: {CLIENT_MARK}\n")
    admin.chmod(0o600)
    (env_dir / ".secrets/mainbus-ca.crt").write_bytes(CA_PEM)
    return repo, admin, ca


def ui_stand_in(issuer):
    """The MainBus UI's public /kubectl/cluster on a loopback port, the document as
    rust/src/ui/kubectl.rs builds it (its own tests pin it), with this issuer. The UI itself
    does not run here: it needs an https issuer, and this authentik is loopback http."""
    doc = json.dumps({"installation": ENV, "server": "https://10.17.3.10:6443",
                      "certificate_authority": CA_PEM.decode(), "issuer": issuer,
                      "client_id": "kubernetes-device"}).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path == "/kubectl/cluster"
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(doc) if ok else 0))
            self.end_headers()
            if ok:
                self.wfile.write(doc)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class Cli:
    """bin/mainbus kubeconfig -e, started; or, with ui, a copy of the binary alone run as a
    customer runs it, --domain scratch.test, nothing of MainBus around it: no checkout, no
    repository, PATH /usr/bin:/bin. Its output read line by line."""

    def __init__(self, base, repo, cwd, *args, ui=None, binary=None):
        if ui:
            env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "MAINBUS_KUBECONFIG_AUTHENTIK": base,
                   "MAINBUS_KUBECONFIG_UI": ui}
            cmd = [str(binary), "kubeconfig", "--domain", "scratch.test", *args]
        else:
            env = {k: v for k, v in os.environ.items() if k not in ("KUBECONFIG", "MAINBUS_ENV")}
            env.update({"MAINBUS_REPOS": str(repo), "MAINBUS_KUBECONFIG_AUTHENTIK": base,
                        "MAINBUS_CONFIG": str(cwd / "no-config.toml"), **under_test.env()})
            cmd = [str(ROOT / "bin/mainbus"), "kubeconfig", "-e", ENV, *args]
        self.p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.lines = []

    def until(self, prefix):
        for line in self.p.stdout:
            self.lines.append(line.rstrip("\n"))
            if line.strip().startswith(prefix):
                return line.strip()
        raise SystemExit(f"the CLI ended before '{prefix}': {self.lines} {self.p.stderr.read()[-800:]}")

    def code_and_urls(self):
        uri = self.until("open ").split()[-1]
        code = self.until("and type ").split()[-1]
        self.until("or open this")
        complete = self.until("http")
        return code, uri, complete

    def finish(self, timeout=120):
        out, err = self.p.communicate(timeout=timeout)
        self.lines += out.splitlines()
        return self.p.returncode, "\n".join(self.lines), err


WARNING = ("you are authorizing a device or command line to act as you in Kubernetes. Approve only if you "
           "started it yourself, on your own device. If someone sent you this link, do not continue.")


def consent_says(ch, user, app="Kubernetes API (device code)"):
    """The consent stage shows the warning (the flow's title) and the application's line."""
    title = (ch or {}).get("flow_info", {}).get("title", "")
    return title == f"{user}, {WARNING}" and ch.get("header_text") == f"You're about to sign into {app}."


def device_sign_in(st, base, repo, cwd, user, typed, out_args=(), before=None, **domain):
    cli = Cli(base, repo, cwd, *out_args, **domain)
    code, uri, complete = cli.code_and_urls()
    check(code.isdigit() and uri == f"{base}/device" and complete == f"{base}/device?code={code}",
          f"[{user}] the CLI shows the verification URL, the user code and the complete URL")
    b = Browser(base, consent=False)
    if typed:
        end = b.visit("/device", user, f"scratch-pw-{user}", code=code)
    else:
        end = b.visit(Browser.local(complete), user, f"scratch-pw-{user}")
    check(end == "ak-stage-consent" and consent_says(b.consent_challenge, user),
          f"[{user}] signed out, {'the bare URL and the code typed' if typed else 'the complete URL'}: the sign-in "
          "flow, then the consent, with the warning")
    # The CLI polls every 5 seconds: two polls and more, still authorization_pending.
    time.sleep(12)
    out = cwd / f"mainbus-{ENV}.kubeconfig"
    check(cli.p.poll() is None and (out.read_text() if out.exists() else None) == before,
          f"[{user}] 12 seconds at the consent, not clicked: the CLI still waits and has written nothing")
    end = b.approve()
    print("     " + " -> ".join(b.trail))
    check(end == "ak-provider-oauth2-device-code-finish", f"[{user}] the click: the device code's finish stage")
    return cli.finish()


def device_code(base, scope="openid profile email", client="kubernetes-device"):
    s, d = post_form(base, "/application/o/device/", {"client_id": client, "scope": scope})
    return s, d


def token(base, d, client="kubernetes-device"):
    return post_form(base, "/application/o/token/", {"grant_type": GRANT, "device_code": d.get("device_code", ""),
                                                     "client_id": client})


def consent_every_time(base):
    """A person signs in with a first code (0), then, signed in, three device codes in a row by
    the complete URL, then one typed; each pending until the click."""
    b = Browser(base, consent=False)
    for i, typed in ((0, False), (1, False), (2, False), (3, False), (4, True)):
        s, d = device_code(base)
        if s != 200:
            check(False, f"[dev1, signed in] device code {i}: {s} {d}")
            continue
        how = "the code typed at /device" if typed else "the complete URL"
        if typed:
            end = b.visit("/device", "dev1", "scratch-pw-dev1", code=d["user_code"])
        else:
            end = b.visit(Browser.local(d["verification_uri_complete"]), "dev1", "scratch-pw-dev1")
        asked = any("ak-stage-identification" in t or "ak-stage-password" in t for t in b.trail)
        who = "[dev1, signed out, signs in]" if i == 0 else "[dev1, signed in]"
        s1, t1 = token(base, d)
        check(end == "ak-stage-consent" and asked == (i == 0) and consent_says(b.consent_challenge, "dev1")
              and s1 == 400 and t1.get("error") == "authorization_pending",
              f"{who} code {i}, {how}: {'the sign-in, then' if i == 0 else 'no sign-in asked,'} the flow stops at "
              f"the consent with the warning, and the token endpoint answers authorization_pending "
              f"({s1} {t1.get('error')})")
        end = b.approve()
        s2, t2 = token(base, d)
        c = claims(t2["id_token"]) if s2 == 200 else {}
        check(end == "ak-provider-oauth2-device-code-finish" and s2 == 200 and c.get("aud") == "kubernetes-device"
              and "refresh_token" not in t2,
              f"{who} code {i}: after the click, the ID token of kubernetes-device, no refresh token "
              f"({' -> '.join(b.trail)})")
        b.trail.clear()
    # offline_access asked for: authentik keeps only the scopes the provider maps, so none.
    s, d = device_code(base, "openid profile email offline_access")
    end = b.visit(Browser.local(d.get("verification_uri_complete", "/device")), "dev1", "scratch-pw-dev1")
    if end == "ak-stage-consent":
        end = b.approve()
    s2, t2 = token(base, d)
    check(s == 200 and s2 == 200 and "id_token" in t2 and "refresh_token" not in t2
          and "offline_access" not in t2.get("scope", ""),
          f"offline_access asked for on kubernetes-device: an ID token, NO refresh token (scope {t2.get('scope')!r}, "
          f"keys {sorted(t2)})")
    # kubelogin's client has no device code grant any more.
    s, d = device_code(base, client="kubernetes")
    check(s != 200 and "device_code" not in d,
          f"the client kubernetes (kubelogin's) gets no device code ({s} {d.get('error')})")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    ak_image, pg_image = g.releases()
    env = [x for k, v in u.SECRETS.items() for x in ("-e", f"{k}={v}")]
    st = g.Stack("proof", ak_image, pg_image, prefix="authentik-devicecode", blueprints=u.blueprint_files(None),
                 names=u.blueprint_names(None), text=u.all_text, extra_env=env)
    tmp = Path(tempfile.mkdtemp(prefix="mainbus-devicecode-"))
    try:
        print(f"== authentik {u.tag(ak_image)}, every blueprint of this checkout ({len(st.blueprints)})", flush=True)
        st.start(None)
        st.wait_blueprints()
        check(True, "every blueprint applied (MainBus - Device code among them)")
        s = st.ak_shell(SETUP)
        check(s["grants"] == [GRANT] and s["kubelogin_grants"] == ["authorization_code", "refresh_token"],
              f"the provider kubernetes-device has the device code grant alone ({s['grants']}), kubelogin's "
              f"kubernetes its two without it ({s['kubelogin_grants']})")
        check(s["access_token_validity"] == "hours=24" and s["access_code_validity"] == "minutes=10"
              and "offline_access" not in s["scopes"] and s["kubelogin_refresh_token_validity"] == "days=30",
              f"kubernetes-device: its access token (hence ID token) lives 24 hours, a code 10 minutes, no "
              f"offline_access among its scopes ({s['scopes']}); kubelogin keeps its 30-day refresh token")
        check(s["flow"] == "mainbus-cluster-authorization" and s["kubelogin_flow"] == s["flow"]
              and s["stages"] == ["mainbus-cluster-consent"] and s["modes"] == ["always_require"],
              f"both authorize through mainbus-cluster-authorization, one consent stage, always_require ({s['flow']}, "
              f"{s['stages']}, {s['modes']})")
        check(s["device_flow"] == "mainbus-device-code" and s["authentication"] == "require_authenticated"
              and s["title"] == "MainBus",
              f"the default brand's device code flow is mainbus-device-code, for people signed in, and the brand "
              f"keeps its branding ({s})")
        people = st.ak_shell(PEOPLE)
        check(people == {"dev1": ["customer-developers"], "op1": ["mainbus-admins"]},
              "a customer's developer dev1 and the operator op1, with passwords")
        base = f"http://127.0.0.1:{st.port}"

        print("== The consent, every time, for a person signed in", flush=True)
        consent_every_time(base)

        repo, admin, ca = scratch_env(tmp)
        work = tmp / "work"
        work.mkdir()

        print("== A customer's developer, the complete URL", flush=True)
        rc, out, err = device_sign_in(st, base, repo, work, "dev1", typed=False)
        f = work / f"mainbus-{ENV}.kubeconfig"
        check(rc == 0 and f.is_file(), f"[dev1] the CLI wrote {f.name} in the current directory (exit {rc})")
        if rc != 0:
            print(err[-1500:])
        check(f.stat().st_mode & 0o777 == 0o600, "[dev1] the file's mode is 0600")
        text = f.read_text()
        check(f'server: "https://10.17.3.10:6443"' in text and f'certificate-authority-data: "{ca}"' in text
              and CLIENT_MARK not in text,
              "[dev1] its cluster is the administrator kubeconfig's server and CA, nothing of its client certificate")
        token = text.split('token: "')[1].split('"')[0]
        c = claims(token)
        check(c["aud"] == "kubernetes-device" and c["iss"] == f"{base}/application/o/kubernetes-device/",
              "[dev1] the token: aud kubernetes-device, the application's own issuer")
        check(c["exp"] - c["iat"] == 86400 and abs(c["exp"] - time.time() - 86400) < 300,
              f"[dev1] the token: exp 24 hours after iat ({c['exp'] - c['iat']} s)")
        check(c["groups"] == ["customer-developers"] and c["preferred_username"] == "dev1",
              f"[dev1] the token: groups {c['groups']}, preferred_username {c['preferred_username']}")
        check(f"user    oidc:{c['sub']} (dev1)" in out and "groups  oidc:customer-developers" in out
              and "(24 hours); not refreshed" in out,
              "[dev1] the CLI says who Kubernetes takes the person for (oidc:<sub>, oidc:<group>) and for how long")
        # What the person saw, the scratch values masked.
        for line in out.splitlines():
            line = line.replace(base, "<authentik>").replace(c["sub"], "<sub>").replace(str(tmp), "<tmp>")
            line = re.sub(r"(?<=code=)\d+|(?<=type  )\d+", "<code>", line)
            print("     | " + re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "<time>", line))
        if KUBECTL.is_file():
            p = subprocess.run([str(KUBECTL), "--kubeconfig", str(f), "config", "view", "--raw", "-o",
                                "jsonpath={.current-context} {.clusters[0].cluster.server} {.users[0].user.token}"],
                               capture_output=True, text=True)
            check(p.returncode == 0 and p.stdout == f"mainbus-{ENV}-token https://10.17.3.10:6443 {token}",
                  "[dev1] kubectl reads the file: its context, the server, the token (config view, offline)")

        print("== No overwrite without --force", flush=True)
        cli = Cli(base, repo, work)
        rc, out, err = cli.finish()
        check(rc == 2 and "exists: --force replaces it" in err and f.read_text() == text,
              "a second run without --force is refused before any sign-in, the file kept")
        cli = Cli(base, repo, work, "--output", "../env-repo/environments/devproof/.secrets/kubeconfig", "--force")
        rc, out, err = cli.finish()
        check(rc == 2 and "administrator kubeconfig" in err and CLIENT_MARK in admin.read_text(),
              "--output naming the environment's administrator kubeconfig is refused, even with --force")

        print("== The operator, the bare URL and the code typed, --force", flush=True)
        rc, out, err = device_sign_in(st, base, repo, work, "op1", typed=True, out_args=("--force",), before=text)
        c2 = claims(f.read_text().split('token: "')[1].split('"')[0])
        check(rc == 0 and c2["preferred_username"] == "op1" and c2["groups"] == ["mainbus-admins"]
              and f.stat().st_mode & 0o777 == 0o600,
              f"[op1] --force replaced the file: the operator's token, groups {c2.get('groups')}, mode 0600")

        print("== A customer without the environment repository: the binary alone, --domain", flush=True)
        bare = tmp / "customer"
        bare.mkdir()
        binary = bare / "mainbus"
        shutil.copy2(under_test.binary(), binary)
        srv, ui = ui_stand_in(f"{base}/application/o/kubernetes-device/")
        rc, out, err = device_sign_in(st, base, None, bare, "dev1", typed=False, ui=ui, binary=binary)
        f3 = bare / f"mainbus-{ENV}.kubeconfig"
        ca_sha256 = ":".join(f"{b:02X}" for b in hashlib.sha256(base64.b64decode(CA_PEM.split(b"\n")[1])).digest())
        shown = f"  API server  https://10.17.3.10:6443\n  its CA      SHA256 {ca_sha256}\n"
        at = out.find("Sign in to MainBus")
        check(0 <= out.find(shown) < at and shown in out[at:],
              "[dev1] --domain: the CLI shows the document's API server and its CA's SHA-256 before the sign-in, "
              "and again with the file")
        check(rc == 0 and f3.is_file() and f3.stat().st_mode & 0o777 == 0o600,
              f"[dev1] a copy of the binary alone, --domain: it wrote {f3.name}, mode 0600 (exit {rc})")
        if rc != 0:
            print(err[-1500:])
        text3 = f3.read_text() if f3.is_file() else ""
        c5 = claims(text3.split('token: "')[1].split('"')[0]) if 'token: "' in text3 else {}
        check(text3.startswith("# mainbus kubeconfig --domain scratch.test:")
              and 'server: "https://10.17.3.10:6443"' in text3 and f'certificate-authority-data: "{ca}"' in text3,
              "[dev1] its cluster is the UI document's server and CA (the PEM as certificate-authority-data)")
        check(c5.get("iss") == f"{base}/application/o/kubernetes-device/" and c5.get("aud") == "kubernetes-device"
              and c5.get("groups") == ["customer-developers"],
              "[dev1] the token: the document's issuer, aud kubernetes-device, the groups claim")
        check("run mainbus kubeconfig --domain scratch.test again" in out,
              "[dev1] the CLI says to run it again with --domain")
        rc, out, err = device_sign_in(st, base, None, bare, "op1", typed=False, out_args=("--force",), before=text3,
                                      ui=ui, binary=binary)
        check(rc == 1 and "Operator accounts cannot use --domain due to security risks" in err
              and f3.read_text() == text3,
              f"[op1] --domain: the operator's token is refused after the sign-in, the file kept (exit {rc})")
        srv.shutdown()
        srv, ui = ui_stand_in("https://evil.example/application/o/kubernetes-device/")
        cli = Cli(base, None, bare, "--force", ui=ui, binary=binary)
        rc, out, err = cli.finish()
        check(rc == 1 and "is not authentik's at" in err and "open " not in out and f3.read_text() == text3,
              "a document whose issuer is another host: refused before any device code, the file kept")
        srv.shutdown()

        print("== A code that expires before the sign-in", flush=True)
        cli = Cli(base, repo, work, "--output", "expired.kubeconfig")
        code, _, _ = cli.code_and_urls()
        n = st.ak_shell(f"CODE = {code!r}\n" + EXPIRE)
        rc, out, err = cli.finish()
        check(n == {"expired": 1} and rc == 1 and "the code expired" in err and not (work / "expired.kubeconfig").exists(),
              "authentik answers expired_token; the CLI says so and writes nothing")

        print("== kubelogin's grant, with the 24-hour tokens", flush=True)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = urllib.parse.urlencode({"client_id": "kubernetes", "response_type": "code", "redirect_uri": "http://localhost:8000",
                                    "scope": "openid profile email offline_access", "state": "s1", "nonce": "n1",
                                    "code_challenge": challenge, "code_challenge_method": "S256"})
        b = Browser(base)
        back = b.visit(f"/application/o/authorize/?{q}", "dev1", "scratch-pw-dev1")
        check(back.startswith("http://localhost:8000") and consent_says(b.consent_challenge, "dev1", "Kubernetes API"),
              f"kubelogin's sign-in passes the same consent, with the warning ({' -> '.join(b.trail)})")
        code = urllib.parse.parse_qs(urllib.parse.urlparse(back).query).get("code", [""])[0]
        s1, t1 = post_form(base, "/application/o/token/", {"grant_type": "authorization_code", "code": code,
                                                             "redirect_uri": "http://localhost:8000",
                                                             "client_id": "kubernetes", "code_verifier": verifier})
        ok1 = s1 == 200 and "refresh_token" in t1
        c3 = claims(t1["id_token"]) if ok1 else {}
        check(ok1 and c3.get("exp", 0) - c3.get("iat", 0) == 86400 and c3.get("aud") == "kubernetes",
              f"kubelogin's authorization code with PKCE at http://localhost:8000: an ID token of 24 hours and a "
              f"refresh token ({s1})")
        s2, t2 = post_form(base, "/application/o/token/", {"grant_type": "refresh_token", "client_id": "kubernetes",
                                                             "refresh_token": t1.get("refresh_token", "")})
        c4 = claims(t2["id_token"]) if s2 == 200 else {}
        check(s2 == 200 and c4.get("exp", 0) - c4.get("iat", 0) == 86400 and c4.get("groups") == ["customer-developers"],
              f"the refresh token still gives a new ID token, 24 hours, the same groups ({s2})")

        print("== The one-time revocation of the tokens of kubernetes (scripts/authentik_revoke_kubernetes_tokens.py)",
              flush=True)
        script = (ROOT / "scripts/authentik_revoke_kubernetes_tokens.py").read_text()
        n = st.ak_shell(script + '\nprint("OUT " + json.dumps(RESULT))\n')
        check(n.get("refresh_tokens", 0) >= 1 and n.get("access_tokens", 0) >= 1,
              f"it deletes the provider's refresh and access tokens ({n})")
        s3, t3 = post_form(base, "/application/o/token/", {"grant_type": "refresh_token", "client_id": "kubernetes",
                                                             "refresh_token": t2.get("refresh_token", "")})
        check(s3 == 400 and t3.get("error") == "invalid_grant",
              f"kubelogin's latest refresh token is refused after it ({s3} {t3.get('error')})")
        n = st.ak_shell(script + '\nprint("OUT " + json.dumps(RESULT))\n')
        check(n == {"refresh_tokens": 0, "access_tokens": 0, "authorization_codes": 0},
              f"run again it finds nothing ({n})")
    finally:
        if not args.keep:
            st.stop()
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"== {'FAILED: ' + str(len(g.failures)) if g.failures else 'all checks passed'}")
    sys.exit(1 if g.failures else 0)


if __name__ == "__main__":
    main()
