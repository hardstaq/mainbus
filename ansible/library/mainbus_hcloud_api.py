#!/usr/bin/python
# -*- coding: utf-8 -*-
"""One call to the Hetzner Cloud API, with the token from HCLOUD_TOKEN.

The token is never a module argument: bin/mainbus decrypts it into its own
memory and hands it to the ansible-playbook process as HCLOUD_TOKEN, and
modules run on the controller (connection local) inherit that environment.
So no task, no -vvv invocation, no module payload on disk and no result
carries it; the module also registers it as a secret
(ansible.module_utils.secrets, ansible-core 2.22), so the controller masks
it wherever it would show. no_log_values no longer censors what a module
returns since 2.22, and a registered result keeps it in clear: no task
writes one to disk. The same variable the hetzner.hcloud collection reads,
so a later switch to the collection keeps bin/mainbus as it is (ADR-0038).
Shared (ansible.cfg, library): the smoke role calls the API only through
it; hcloud_image for the one call the collection has no module for, a
server's create_image, and the wait for its Action.

Only https, except to a loopback address (the stub API of the tests): the
token never travels in clear over a network. Redirects are never followed
(a 3xx is a failure), so the token goes only to the endpoint named.

A POST is retried on 429 only (refused before it was processed): after a
lost answer or a 5xx it may have created the object, and a second POST
would fail on the name anyway; the labels let the deletes find it. A GET
of a list follows meta.pagination.next_page and joins the pages.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.secrets import register_secret

DOCUMENTATION = r"""
module: mainbus_hcloud_api
short_description: One call to the Hetzner Cloud API
description:
  - Sends one request with the token from the environment variable HCLOUD_TOKEN, retries 429, 5xx,
    connection errors (a POST only 429) and the statuses in retry_on, never follows a redirect,
    joins the pages of a GET list, and fails on any status not in expect.
options:
  method: {description: HTTP method., type: str, default: GET, choices: [GET, POST, PUT, DELETE]}
  path: {description: Path under the endpoint, starting with a slash., type: str, required: true}
  query: {description: Query parameters., type: dict, default: {}}
  body: {description: JSON body., type: dict}
  expect: {description: Statuses that are not a failure., type: list, elements: int, default: [200, 201, 204]}
  retry_on: {description: More statuses to retry., type: list, elements: int, default: []}
  retries: {description: Attempts after the first., type: int, default: 5}
  delay: {description: Seconds between attempts., type: float, default: 3}
  endpoint: {description: The API base URL., type: str, default: "https://api.hetzner.cloud/v1"}
"""

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
ALWAYS_RETRY = {-1, 429, 500, 502, 503, 504}
POST_RETRY = {429}
MAX_PAGES = 100


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx comes back as the status, never followed: urllib would copy the
    Authorization header to the new location, any host or scheme."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def endpoint_problem(endpoint):
    u = urllib.parse.urlsplit(endpoint)
    if u.scheme == "https" and u.hostname:
        return ""
    if u.scheme == "http" and u.hostname in LOOPBACK:
        return ""
    return f"endpoint {endpoint!r} refused: https only, or http to a loopback address (tests)"


def call(url, method, body, token, timeout=30):
    """(status, parsed JSON or {}, transport error text or '')."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with OPENER.open(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return -1, {}, str(getattr(e, "reason", e))
    except ValueError:
        # http.client refuses a header value with a control character and
        # quotes the whole value in its message: the token. Fixed text only.
        return -1, {}, "the request could not be sent (a header value with a control character?)"
    try:
        doc = json.loads(raw) if raw else {}
    except ValueError:
        doc = {}
    return status, doc if isinstance(doc, dict) else {}, ""


def main():
    module = AnsibleModule(
        argument_spec={
            "method": {"type": "str", "default": "GET", "choices": ["GET", "POST", "PUT", "DELETE"]},
            "path": {"type": "str", "required": True},
            "query": {"type": "dict", "default": {}},
            "body": {"type": "dict"},
            "expect": {"type": "list", "elements": "int", "default": [200, 201, 204]},
            "retry_on": {"type": "list", "elements": "int", "default": []},
            "retries": {"type": "int", "default": 5},
            "delay": {"type": "float", "default": 3},
            "endpoint": {"type": "str", "default": "https://api.hetzner.cloud/v1"},
        },
        supports_check_mode=False,
    )
    p = module.params
    token = os.environ.get("HCLOUD_TOKEN", "")
    if not token:
        module.fail_json(msg="No Hetzner API token: HCLOUD_TOKEN is empty. Run the command "
                             "(mainbus hcloud-smoke, mainbus hcloud-sweep, mainbus node-image), which decrypts it; "
                             "store it first with mainbus hcloud-token-set (https://docs.hardstaq.com/mainbus/hcloud.html).")
    register_secret(token)
    problem = endpoint_problem(p["endpoint"])
    if problem:
        module.fail_json(msg=problem)
    if not p["path"].startswith("/") or "://" in p["path"]:
        module.fail_json(msg=f"path {p['path']!r} must start with / and name no host")
    url = p["endpoint"].rstrip("/") + p["path"]
    retry = (POST_RETRY if p["method"] == "POST" else ALWAYS_RETRY) | set(p["retry_on"])

    def send(query):
        target = url + ("?" + urllib.parse.urlencode(query) if query else "")
        tries = 0
        while True:
            status, doc, transport = call(target, p["method"], p["body"], token)
            tries += 1
            if status in p["expect"] or status not in retry or tries > p["retries"]:
                return status, doc, transport, tries
            time.sleep(p["delay"])

    status, doc, transport, attempts = send(p["query"])
    pages = 1
    while p["method"] == "GET" and status == 200 and pages < MAX_PAGES:
        following = ((doc.get("meta") or {}).get("pagination") or {}).get("next_page")
        if not following:
            break
        status, more, transport, tries = send({**p["query"], "page": following})
        attempts += tries
        pages += 1
        if status != 200:
            doc = more
            break
        for k, v in more.items():
            if isinstance(v, list) and isinstance(doc.get(k), list):
                doc[k] = doc[k] + v
        doc["meta"] = more.get("meta", {})
    error = doc.get("error") or {}
    result = {"status": status, "json": doc, "attempts": attempts,
              "changed": p["method"] != "GET" and status in p["expect"] and status != 404}
    if status not in p["expect"]:
        why = transport or f"{error.get('code', 'no error code')}: {error.get('message', 'no message')}"
        module.fail_json(msg=f"{p['method']} {p['path']}: HTTP {status}, {why}", **result)
    module.exit_json(**result)


if __name__ == "__main__":
    main()
