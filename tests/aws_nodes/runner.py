"""The tests' local AWS as a process (tests/aws_stub/serve.py) and a
playbook run as bin/mainbus makes it: the code's inventory and the
environment's, only the kinds' keys the verb needs in its environment
(MAINBUS_AWS_<KIND>_*), no AWS_* variable, the json callback. Shared by
tests/aws_nodes and tests/aws_buckets; test code only.

Between the module and the harness a recorder (Recorder) keeps every
request as sent (method, path, query, headers, body) and forwards it
unchanged, its Host header too, so the harness verifies the signature the
module made for the recorder's address: what the harness's log does not
hold (RunInstances's parameters, S3's headers and documents) is checked
on these records.
"""

import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/aws_stub"))
import keys  # noqa: E402
import policy  # noqa: E402

PLAYBOOK = Path(sys.executable).parent / "ansible-playbook"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg, flush=True)


def finish():
    if failures:
        print(f"\n{len(failures)} failed:")
        for f in failures:
            print("  - " + f)
        sys.exit(1)
    print("\nall passed")


class Aws:
    """serve.py for one environment, its control API and its log."""

    def __init__(self, tmp, env="asample", account=keys.ACCOUNT):
        self.path = Path(tmp) / "aws.json"
        environ = {**os.environ, "STUB_ACCOUNT": account, "STUB_ENV": env, "STUB_LIFETIME": "900"}
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "tests/aws_stub/serve.py"), str(self.path)],
                                     env=environ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(300):
            if self.path.exists():
                break
            if self.proc.poll() is not None:
                raise RuntimeError("tests/aws_stub/serve.py ended before it listened")
            time.sleep(0.1)
        self.state = json.loads(self.path.read_text())
        self.recorder = Recorder(self.state["url"])
        self.env = env
        self.account = account
        self.policies = policy.Policies(env=env, account=account)

    def _call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.state["control"] + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def log(self):
        return self._call("/log")

    def reset_log(self):
        self._call("/reset-log", {})
        self.recorder.reset()

    def fail(self, service, action, status=503, code="ServiceUnavailable", times=1):
        self._call("/fail", {"service": service, "action": action, "status": status, "code": code, "times": times})

    def override(self, service, action, body, status=200, times=None):
        self._call("/override", {"service": service, "action": action, "status": status, "body": body,
                                 "times": times})

    def refused(self, log):
        """Logged calls of the given kinds their policy (policies.yml) does
        not allow, DryRun probes aside."""
        return [e for e in log if e.get("kind") and not e.get("dry_run")
                and not self.policies.allowed(e["kind"], e["service"], e["action"] or "", e.get("bucket"))]

    def stop(self):
        self.recorder.stop()
        try:
            self._call("/quit", {})
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def run(playbook, env_dir, aws, kinds=("cluster_write",), extra=None, environ=None):
    """One ansible-playbook run: {rc, text, doc, failed (messages of failed
    tasks), log (the harness's calls of this run)}."""
    aws.reset_log()
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ["HOME"],
           "MAINBUS_CODE_DIR": str(ROOT), "MAINBUS_REPOS": "", "ANSIBLE_CONFIG": str(ROOT / "ansible.cfg"),
           "ANSIBLE_STDOUT_CALLBACK": "ansible.posix.json", "ANSIBLE_LOCALHOST_WARNING": "False",
           "ANSIBLE_NO_TARGET_SYSLOG": "True", "STUB_AWS_STATE": str(aws.path)}
    for kind in kinds:
        env.update(keys.env(kind))
    env.update(environ or {})
    extra = {"mainbus_aws_endpoint_override": aws.recorder.url, **(extra or {})}
    argv = [str(PLAYBOOK), "-i", str(ROOT / "ansible/inventory"), "-i", str(Path(env_dir) / "inventory"),
            str(ROOT / "ansible/playbooks" / playbook), "-e", json.dumps(extra)]
    p = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True)
    try:
        doc = json.loads(p.stdout)
    except ValueError:
        doc = {"plays": []}
    failed = []
    for play in doc.get("plays", []):
        for task in play.get("tasks", []):
            for host, res in task.get("hosts", {}).items():
                if res.get("failed") and not res.get("ignore_errors"):
                    items = [i.get("msg", "") for i in res.get("results") or [] if i.get("failed") or "exception" in i]
                    failed.append(f"{task['task']['name']}: {res.get('msg', '(no msg)')}"
                                  + (f" ({'; '.join(items)})" if items else ""))
    return {"rc": p.returncode, "text": p.stdout + p.stderr, "doc": doc, "failed": failed, "log": aws.log(),
            "requests": list(aws.recorder.records)}


class Recorder:
    """A forwarding proxy that keeps each request: {method, path, query
    (dict), headers (lower-case names), body (bytes), params (the form of a
    query protocol call), status}."""

    def __init__(self, target):
        self.target = urlsplit(target)
        self.records = []
        self.lock = threading.Lock()
        rec = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                conn = http.client.HTTPConnection(rec.target.hostname, rec.target.port, timeout=120)
                send = {k: v for k, v in self.headers.items() if k.lower() not in ("connection",)}
                conn.request(self.command, self.path, body=body if self.command in ("PUT", "POST") else None,
                             headers=send)
                r = conn.getresponse()
                raw = r.read()
                split = urlsplit(self.path)
                form = {}
                if headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
                    form = dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))
                with rec.lock:
                    rec.records.append({"method": self.command, "path": split.path,
                                        "query": dict(parse_qsl(split.query, keep_blank_values=True)),
                                        "headers": headers, "body": body, "params": form, "status": r.status})
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in ("connection", "transfer-encoding", "content-length", "server", "date"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
                conn.close()

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def reset(self):
        with self.lock:
            self.records.clear()

    def stop(self):
        self.server.shutdown()


def calls(requests, action):
    """The form parameters of each query protocol call of action."""
    return [r["params"] for r in requests if r["params"].get("Action") == action]


def actions(log, kinds=None, writes_only=False):
    """(kind, action) of the log's entries, of kinds when given; writes
    only: what is not a read nor a DryRun."""
    out = []
    for e in log:
        if kinds and e.get("kind") not in kinds:
            continue
        a = e.get("action") or ""
        if writes_only and (e.get("dry_run") or a.startswith(("Describe", "Get", "List", "Head", "Lookup"))):
            continue
        out.append(a)
    return out


def no_key(text):
    """Whether no secret of any kind (nor any access key id) is in text."""
    return not any(s in text for kind in keys.KEYS for s in keys.KEYS[kind])
