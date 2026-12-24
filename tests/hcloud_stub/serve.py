"""The stub Hetzner Cloud API (server.py) as a process of its own, for the
suites that are Ansible playbooks (tests/hcloud_reserve/stub_run.yml,
tests/hcloud_image/stub_run.yml, tests/hcloud_nodes/stub_run.yml and the
provider layer's after them): the stub on 127.0.0.1, plus a control API
on another loopback port that shows what the stub saw and sets it up.

    STUB_TOKEN=<write> STUB_READ_TOKEN=<read> python tests/hcloud_stub/serve.py <state.json>

Writes {"url": <the stub's /v1>, "control": <the control API>, "pid": <pid>}
to state.json once both listen. The tokens come from the environment,
never an argument. Ends on POST /quit, or after STUB_LIFETIME seconds (600
by default), so a test that died leaves nothing running.

The control API (JSON in, JSON out):

    GET  /log?since=N        {"log": stub.log[N:], "length": len(stub.log)}
    GET  /objects            {kind: [each object as the API shows it]}
    GET  /boots              {"boots": stub.boots}: each boot, {"server": id, "into": "rescue" or "disk"},
                             with "rebuilt": true for a rebuild's
    POST /seed               {"kind", "name", "labels", "fields"}: stub.seed(...), the object
    POST /fail               {"key": "POST /firewalls", "status": 422, "code": "invalid_input"}
    POST /quit
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import KINDS, Stub  # noqa: E402


def main():
    state = Path(sys.argv[1])
    stub = Stub(os.environ["STUB_TOKEN"], read_token=os.environ.get("STUB_READ_TOKEN") or None).start()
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
            u = urlsplit(self.path)
            query = {k: v[-1] for k, v in parse_qs(u.query).items()}
            with stub.lock:
                if u.path == "/log":
                    since = int(query.get("since", "0"))
                    return self._answer(200, {"log": stub.log[since:], "length": len(stub.log)})
                if u.path == "/boots":
                    return self._answer(200, {"boots": stub.boots})
                if u.path == "/objects":
                    return self._answer(200, {k: [stub.view(k, o) for o in stub.objects[k].values()]
                                              for k in KINDS})
            self._answer(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/quit":
                self._answer(200, {})
                done.set()
                return
            with stub.lock:
                if self.path == "/seed":
                    obj = stub.seed(body["kind"], body["name"], body.get("labels"), **(body.get("fields") or {}))
                    return self._answer(200, stub.view(body["kind"], obj))
                if self.path == "/fail":
                    stub.fail[body["key"]] = (int(body["status"]), body["code"])
                    return self._answer(200, {})
            self._answer(404, {"error": "not found"})

    control = ThreadingHTTPServer(("127.0.0.1", 0), Control)
    threading.Thread(target=control.serve_forever, daemon=True).start()
    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps({"url": stub.url, "control": f"http://127.0.0.1:{control.server_address[1]}",
                               "pid": os.getpid()}))
    tmp.replace(state)
    done.wait(float(os.environ.get("STUB_LIFETIME", "600")))
    control.shutdown()
    stub.stop()


if __name__ == "__main__":
    main()
