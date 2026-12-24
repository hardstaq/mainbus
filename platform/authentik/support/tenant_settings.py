"""Sets the system settings of authentik that the repository owns, through
authentik's API: the footer links of the flow pages (the support links of
ADR-0025), impersonation, off (ADR-0024), and the base URL. Run by the Job
authentik-tenant-settings (job.yaml), with the token of its own service
account mainbus-tenant-settings (../blueprints/tenant-settings.yaml), which
may view and edit the system settings and nothing else. The names keep
"tenant": up to authentik 2026.8 these were fields of the tenant.

All three are fields of the system settings (authentik 2026.11.0,
authentik/admin/models.py, SystemSettings; up to 2026.8 they were the
tenant's, authentik/tenants/models.py, and 2026.11 removed multi-tenancy and
copied them over in its migration authentik/admin/migrations/0001_initial.py):
footer_links, a list of {"name", "href"}, impersonation, a boolean whose
default is true, and base_url, an http or https URL which authentik stores
without a trailing slash (authentik/admin/utils.py, normalize_base_url).
Since 2026.11 the base URL is required: the API refuses an empty one and
authentik does not start without it (the HelmRelease seeds it from
AUTHENTIK_WEB__BASE_URL). Every flow page shows the footer links, to
anonymous visitors too: the flow interface embeds the current brand, whose
ui_footer_links is the settings' footer_links (authentik/brands/api.py,
CurrentBrandSerializer). With impersonation false the impersonate endpoint
refuses everyone, superusers included (authentik/core/api/users.py,
UserViewSet.impersonate). No blueprint can set any of them: SystemSettings
is internally managed (authentik/blueprints/v1/importer.py,
is_model_allowed). The endpoint is the same in 2026.8 and 2026.11
(/api/v3/admin/settings/, authentik/admin/api/settings.py since 2026.11),
with the same two permissions. A change reaches the other authentik
processes within about 15 s (2026.11 keeps the settings in memory,
cache.timeout_system_settings).

Idempotent: it reads the settings and PATCHes only the keys of main()'s
wanted that differ (a partial update; every other setting is left as it is).
A second run changes nothing. It never creates users.

Python and its standard library only: authentik's image has no curl. Flux
substitutes this file (its ConfigMap is built by a Kustomization with
postBuild), so it holds no dollar sign followed by a brace.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = os.environ["AUTHENTIK_URL"].rstrip("/")
SETTINGS = "/api/v3/admin/settings/"
# How long to wait for authentik, and then for its worker to have applied the
# blueprint that creates the token. The Job's activeDeadlineSeconds is 840.
WAIT_SECONDS = int(os.environ.get("WAIT_SECONDS", "600"))


def log(msg):
    print(msg, flush=True)


def fail(msg):
    log("ERROR: " + msg)
    sys.exit(1)


def wanted_links():
    """FOOTER_LINKS, checked the way authentik's settings form checks them:
    a name and an href starting with http://, https:// or mailto:
    (web/src/admin/admin-settings/AdminSettingsFooterLinks.ts). The API
    itself stores any JSON."""
    try:
        links = json.loads(os.environ["FOOTER_LINKS"])
    except ValueError as e:
        fail(f"FOOTER_LINKS is not JSON: {e}")
    if not isinstance(links, list):
        fail("FOOTER_LINKS is not a list")
    for link in links:
        if not (isinstance(link, dict) and set(link) == {"name", "href"}
                and isinstance(link["name"], str) and link["name"].strip()
                and isinstance(link["href"], str)
                and link["href"].lower().startswith(("http://", "https://", "mailto:"))):
            fail(f"FOOTER_LINKS entry is not a name and an http, https or mailto href: {link!r}")
    return links


def wanted_base_url():
    """BASE_URL, checked the way authentik checks and stores it: http or https
    (DomainlessURLValidator, authentik/admin/models.py), not empty (required
    since 2026.11) and no trailing slash (normalize_base_url strips it, so a
    slash would never compare equal)."""
    url = os.environ.get("BASE_URL", "")
    if not (url.lower().startswith(("http://", "https://")) and url.split("://", 1)[1].strip("/")
            and not url.endswith("/") and url == url.strip()):
        fail(f"BASE_URL is not an http or https URL without a trailing slash: {url!r}")
    return url


# The token is read from the mounted Secret and only ever placed in the
# Authorization header; it is never logged, nor part of an error message.
with open(os.environ["TOKEN_FILE"], encoding="utf-8") as f:
    AUTH = "Bearer " + f.read().strip()


def api(method, path, body=None):
    """Returns (status, parsed JSON or None)."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(URL + path, data=data, method=method)
    req.add_header("Authorization", AUTH)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, {"raw": raw[:500].decode(errors="replace")}


def expect(status, parsed, want):
    if status != want:
        fail(f"HTTP {status}, expected {want}: {json.dumps(parsed)[:500]}")


def read_settings():
    """Flux starts the Job after the authentik Kustomization is Ready, but a
    rollout or a restart can still be in progress, and on a new installation
    the worker applies the blueprint that creates the token some time after
    the server answers: until then the token is refused (401), or its role is
    not given yet (403). Back off from 2 s to 30 s, for WAIT_SECONDS, then
    fail and let the Job's backoffLimit retry. Returns the settings."""
    delay, deadline = 2, time.monotonic() + WAIT_SECONDS
    while True:
        try:
            with urllib.request.urlopen(URL + "/-/health/ready/", timeout=5) as resp:
                ready = resp.status == 200
        except (urllib.error.URLError, OSError):
            ready = False
        if ready:
            status, settings = api("GET", SETTINGS)
            if status not in (401, 403):
                expect(status, settings, 200)
                return settings
            why = f"its token is not accepted yet (HTTP {status}; the worker applies the blueprint)"
        else:
            why = "it does not answer at /-/health/ready/"
        if time.monotonic() > deadline:
            fail(f"authentik at {URL}: {why}")
        log(f"waiting for authentik at {URL}: {why} ({delay} s)")
        time.sleep(delay)
        delay = min(delay * 2, 30)


def main():
    # What the repository owns of the system settings, and nothing else.
    wanted = {"footer_links": wanted_links(), "impersonation": False, "base_url": wanted_base_url()}
    settings = read_settings()
    # Compared as parsed JSON, never as text: footer_links is stored as
    # PostgreSQL jsonb, which does not keep key order (authentik returns
    # href before name).
    changes = {k: v for k, v in wanted.items() if settings.get(k) != v}
    for k in wanted:
        if k in changes:
            log(f"{k}: {json.dumps(settings.get(k))} -> {json.dumps(changes[k])}")
        else:
            log(f"{k}: unchanged")
    if not changes:
        log("done: 0 change(s)")
        return
    status, settings = api("PATCH", SETTINGS, changes)
    expect(status, settings, 200)
    wrong = [k for k in changes if settings.get(k) != changes[k]]
    if wrong:
        fail(f"after the update: {json.dumps({k: settings.get(k) for k in wrong})}")
    log(f"done: {len(changes)} change(s)")


main()
