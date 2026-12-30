#!/usr/bin/env python3
"""A stub kubectl for tests/mainbus_image: `get kustomization/...` answers Ready
when the file ready exists next to it, stalled when the file stalled does; `port-forward` serves a small OCI registry on a free
local port, shaped like Forgejo 15.0.10's container routes as the
mainbus_image role uses them: basic authentication on every request (401
otherwise), HEAD of manifests and blobs, a monolithic blob upload (POST
/blobs/uploads/?digest=, 201), and PUT of a manifest by tag (201 with
Docker-Content-Digest). Blobs and manifests are kept under registry/ next to
this file, so a second port-forward sees what the first one stored. The
ConfigMap flux-system/mainbus-environment is the file configmap next to it,
holding its key mainbus_image: absent, there is no ConfigMap; empty, it
has no such key. Any other key is the file configmap.<key> (absent or
empty: no such key). `get configmap -o jsonpath={.data.<key>}` prints a
key, `patch configmap` with a merge patch writes each key it names. Every call is appended to calls, one line each."""
import base64
import hashlib
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "registry")
USER = "mainbus-images"
PASSWORD = "stubpassword"
REPO = "mainbus-operator/mainbus"
# The other repository the role pushes to (the CI job image); its
# manifests are kept apart from REPO's, its blobs shared.
OTHER = "mainbus-operator/ci-job"
REPOS = rf"({REPO}|{OTHER})"


def log(line):
    with open(os.path.join(HERE, "calls"), "a") as f:
        f.write(line + "\n")


def path(kind, name, repo=REPO):
    prefix = "" if repo == REPO or kind == "blobs" else repo.replace("/", "_") + "_"
    return os.path.join(STORE, kind, prefix + name.replace(":", "_").replace("/", "_"))


class Registry(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, code, headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def authorized(self):
        want = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        if self.headers.get("Authorization") == want:
            return True
        self.answer(401, {"WWW-Authenticate": 'Bearer realm="https://git.example.test/v2/token"'})
        return False

    def route(self):
        url = urlparse(self.path)
        m = re.fullmatch(rf"/v2/{REPOS}/(manifests|blobs)/([^/]+)", url.path)
        return url, m

    def do_HEAD(self):
        log(f"HEAD {self.path}")
        if not self.authorized():
            return
        _, m = self.route()
        if m and os.path.exists(path(m.group(2), m.group(3), m.group(1))):
            self.answer(200)
        else:
            self.answer(404)

    def do_POST(self):
        log(f"POST {self.path}")
        if not self.authorized():
            return
        url = urlparse(self.path)
        if not re.fullmatch(rf"/v2/{REPOS}/blobs/uploads/", url.path):
            return self.answer(404)
        digest = parse_qs(url.query).get("digest", [""])[0]
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            return self.answer(400)
        os.makedirs(os.path.join(STORE, "blobs"), exist_ok=True)
        with open(path("blobs", digest), "wb") as f:
            f.write(body)
        self.answer(201, {"Docker-Content-Digest": digest})

    def do_PUT(self):
        log(f"PUT {self.path} {self.headers.get('Content-Type')}")
        if not self.authorized():
            return
        _, m = self.route()
        if not m or m.group(2) != "manifests":
            return self.answer(404)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        os.makedirs(os.path.join(STORE, "manifests"), exist_ok=True)
        for name in (m.group(3), digest):
            with open(path("manifests", name, m.group(1)), "wb") as f:
                f.write(body)
        self.answer(201, {"Docker-Content-Digest": digest})


def main(argv):
    args = [a for a in argv if not a.startswith("--kubeconfig")]
    log("kubectl " + " ".join(args))
    if "get" in args and any(a.startswith("kustomization/") for a in args):
        if os.path.exists(os.path.join(HERE, "ready")):
            print("True\tApplied revision: master@sha1:stub", end="")
        elif os.path.exists(os.path.join(HERE, "stalled")):
            print("False\thealth check failed after 0.2s: failed early due to stalled resources: "
                  "[Job/mainbus-forgejo/forgejo-customer-objects status: 'Failed']", end="")
        else:
            print("False\tdependency 'flux-system/forgejo' is not ready", end="")
        return 0
    if "configmap" in args and "mainbus-environment" in args:
        cm = os.path.join(HERE, "configmap")

        def key_file(key):
            return cm if key == "mainbus_image" else f"{cm}.{key}"

        m = re.fullmatch(r"jsonpath=\{\.data\.(\w+)\}", args[args.index("-o") + 1]) if "-o" in args else None
        if "get" in args and m:
            if os.path.exists(cm):
                if os.path.exists(key_file(m.group(1))):
                    with open(key_file(m.group(1))) as f:
                        print(f.read(), end="")
            elif "--ignore-not-found" not in args:
                print('Error from server (NotFound): configmaps "mainbus-environment" not found', file=sys.stderr)
                return 1
            return 0
        if "patch" in args and "--type" in args and args[args.index("--type") + 1] == "merge":
            if not os.path.exists(cm):
                print('Error from server (NotFound): configmaps "mainbus-environment" not found', file=sys.stderr)
                return 1
            for key, value in json.loads(args[args.index("-p") + 1])["data"].items():
                with open(key_file(key), "w") as f:
                    f.write(value)
            return 0
    if "port-forward" in args:
        # Forgejo's pod restarting: as many refused calls as the file says.
        down = os.path.join(HERE, "restarting")
        left = int(open(down).read()) if os.path.exists(down) else 0
        if left:
            open(down, "w").write(str(left - 1))
            sys.exit("error: unable to forward port because pod is not running. Current status=Pending")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Registry)
        print(f"Forwarding from 127.0.0.1:{server.server_address[1]} -> 3000", flush=True)
        server.serve_forever()
        return 0
    print(f"stub kubectl: unexpected {args}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
