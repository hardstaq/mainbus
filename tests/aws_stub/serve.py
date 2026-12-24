"""The local AWS of the tests (harness.py) as a process of its own, for the
suites that are Ansible playbooks (tests/aws_bootstrap and the provider
layer's): moto behind the verifying proxy, the IMDSv2 stub, and a control
API, all on 127.0.0.1.

    STUB_ACCOUNT=123456789012 STUB_ENV=<env> \
      uv run --group aws-test python tests/aws_stub/serve.py <state.json>

Writes {"url": <the proxy>, "control": <the control API>, "imds": <the
IMDS stub>, "pid": <pid>} to state.json once all listen. Pass url as the
module's endpoint_override, imds as the nodes' IMDS endpoint. Ends on POST
/quit, or after STUB_LIFETIME seconds (600 by default), so a test that died
leaves nothing running. STUB_ENFORCE=1 refuses (403 AccessDenied) every
call the kind's policy does not allow; by default they are only logged.

The control API (JSON in, JSON out):

    GET  /log                [{kind, service, action, status, method, path, bucket, dry_run, allowed}]
    GET  /refused            the logged calls their kind's policy does not allow (DryRun probes aside)
    POST /reset-log          {}
    POST /fail               {service, action, status, code, times}: the next times calls answer that error
    POST /override           {service, action, status, body, times}: a canned answer (body null removes it)
    POST /enforce            {on: true|false}
    POST /imds               {mac, interface_id, instance_id, region, role, zone_id}: who the IMDS stub is
    POST /quit
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness  # noqa: E402


def main():
    state = Path(sys.argv[1])
    harness = Harness(env=os.environ.get("STUB_ENV", "aws-sample"),
                      account=os.environ.get("STUB_ACCOUNT", "123456789012"),
                      enforce=os.environ.get("STUB_ENFORCE", "0") == "1").start()
    done = threading.Event()

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, status, doc):
            raw = json.dumps(doc).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/log":
                with harness.lock:
                    return self._answer(200, list(harness.log))
            if self.path == "/refused":
                return self._answer(200, harness.refused())
            self._answer(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/quit":
                self._answer(200, {})
                done.set()
                return
            if self.path == "/reset-log":
                harness.reset_log()
            elif self.path == "/fail":
                harness.fail(body["service"], body["action"], body.get("status", 503),
                             body.get("code", "ServiceUnavailable"), body.get("times", 1))
            elif self.path == "/override":
                harness.override(body["service"], body["action"], body.get("status", 200), body.get("body"),
                                 body.get("times"), body.get("headers"))
            elif self.path == "/enforce":
                harness.enforce = bool(body.get("on"))
            elif self.path == "/imds":
                with harness.lock:
                    harness.imds_identity.update({k: str(v) for k, v in body.items()})
            else:
                return self._answer(404, {"error": "not found"})
            self._answer(200, {})

    control = ThreadingHTTPServer(("127.0.0.1", 0), Control)
    control.daemon_threads = True
    threading.Thread(target=control.serve_forever, daemon=True).start()
    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps({"url": harness.url, "control": f"http://127.0.0.1:{control.server_address[1]}",
                               "imds": harness.imds_url, "pid": os.getpid()}))
    tmp.replace(state)
    done.wait(float(os.environ.get("STUB_LIFETIME", "600")))
    control.shutdown()
    harness.stop()


if __name__ == "__main__":
    main()
