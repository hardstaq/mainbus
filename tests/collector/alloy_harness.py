"""Offline harness for tests/collector: pushes sample lines through the SAME
loki.process blocks that platform/monitoring-collector/config.alloy ships,
with the pinned Alloy, and reads what comes out. No Loki, no cluster, no
network.

    loki.source.api "pods"    -> loki.process "pod_logs" -> loki.process "redact" -> loki.echo
    loki.source.api "journal" ----------------------------> loki.process "redact" -> loki.echo

Both blocks are cut out of config.alloy as they are, only the redact block's
forward_to is pointed at the echo (it forwards to loki.write in production).
The journal source of the real config feeds redact directly, so the journal
samples are pushed to the second source.

loki.echo logs each entry as one JSON object (Alloy's own logging, format
json): the line, the stream labels and the structured metadata that LEFT the
pipeline. The harness reads those objects back.

Why loki.source.api and not loki.source.file: the pipeline under test is the
loki.process blocks, which do not care how the entry arrived; the API source
lets a test choose the stream labels per line (namespace, app, container,
pod), which is what stage.match selectors look at, and needs no files or
positions. Pod lines are wrapped in the CRI format (what containerd writes and
the block's stage.cri parses), so the block runs exactly as in production.

Backends:
  1. MAINBUS_ALLOY=/path/to/alloy   a native binary
  2. $MAINBUS_BIN/alloy             the pinned workstation tool (mainbus tools,
                                    toolchain.workstation.alloy of the release file)
  3. MAINBUS_ALLOY_IMAGE=<image>    an explicit developer fallback: that image,
                                    in docker. Never chosen on its own: the
                                    suite tests the pinned binary.
Without one of them `Unavailable` is raised; a mainbus test turns that into a
failure (tests/README.md: a test that needs a pinned tool fails, it never skips).

Pure standard library.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_CONFIG = ROOT / "platform/monitoring-collector/config.alloy"


class Unavailable(RuntimeError):
    """No pinned Alloy (and no explicit image)."""


# ------------------------------------------------------------ config handling

def extract_block(text, kind="loki.process", label="pod_logs"):
    """The text of the top-level block `kind "label" { ... }`, braces balanced.

    Braces inside strings, backtick strings and comments do not count
    (stage.match selectors contain {namespace="x"}).
    """
    m = re.search(r'(?m)^%s\s+"%s"\s*\{' % (re.escape(kind), re.escape(label)), text)
    if not m:
        raise ValueError(f'no block {kind} "{label}"')
    depth, i, n = 0, m.end() - 1, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "`":
            i = text.index("`", i + 1)
        elif text.startswith("//", i):
            i = text.index("\n", i)
        elif text.startswith("/*", i):
            i = text.index("*/", i) + 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[m.start(): i + 1]
        i += 1
    raise ValueError("unbalanced braces")


def retarget(block, receiver="loki.echo.out.receiver"):
    """The block with its forward_to pointing at the echo."""
    new, n = re.subn(r"(?m)^(\s*forward_to\s*=\s*)\[[^\]]*\]", r"\1[%s]" % receiver, block, count=1)
    if n != 1:
        raise ValueError("no forward_to in the block")
    return new


def production_blocks(config=PRODUCTION_CONFIG):
    """(pod_logs, redact) as config.alloy has them."""
    text = Path(config).read_text()
    return extract_block(text, "loki.process", "pod_logs"), extract_block(text, "loki.process", "redact")


def harness_config(pod_logs, redact, pods_port, journal_port, listen="127.0.0.1"):
    """A complete Alloy configuration around the two blocks."""
    def source(name, port, target):
        return f"""
loki.source.api "{name}" {{
	http {{
		listen_address = "{listen}"
		listen_port    = {port}
	}}
	grpc {{
		listen_address = "127.0.0.1"
		listen_port    = 0
	}}
	forward_to = [{target}]
}}
"""
    return f"""
logging {{
	level  = "info"
	format = "json"
}}
{source("pods", pods_port, "loki.process.pod_logs.receiver")}
{source("journal", journal_port, "loki.process.redact.receiver")}

{pod_logs}

{retarget(redact)}

loki.echo "out" {{ }}
"""


# ------------------------------------------------------------------- helpers

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cri(line, ts="2026-12-02T10:00:00.000000000Z", stream="stdout", flag="F"):
    """One container log line as containerd writes it."""
    return f"{ts} {stream} {flag} {line}"


_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_labels(s):
    return {k: json.loads('"%s"' % v) for k, v in _LABEL.findall(s)}


class Entry:
    def __init__(self, obj):
        self.line = obj["entry"]
        self.labels = parse_labels(obj.get("labels", "{}"))
        sm = obj.get("structured_metadata") or "{}"
        self.structured_metadata = json.loads(sm) if isinstance(sm, str) else sm

    def __repr__(self):
        return f"Entry({self.line!r}, labels={self.labels}, sm={self.structured_metadata})"


# -------------------------------------------------------------------- Alloy

def choose_backend():
    explicit = os.environ.get("MAINBUS_ALLOY")
    if explicit and os.access(explicit, os.X_OK):
        return ("native", explicit)
    # The pinned tools of the newest release, which mainbus test exports as MAINBUS_BIN
    # (scripts/tools-bin.sh, also when run by hand).
    mb = os.environ.get("MAINBUS_BIN") or subprocess.run(
        [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip()
    if mb and os.access(os.path.join(mb, "alloy"), os.X_OK):
        return ("native", os.path.join(mb, "alloy"))
    image = os.environ.get("MAINBUS_ALLOY_IMAGE")
    if image and shutil.which("docker"):
        return ("docker", image)
    raise Unavailable("no alloy: MAINBUS_ALLOY, $MAINBUS_BIN/alloy (mainbus tools), or MAINBUS_ALLOY_IMAGE with docker")


class Alloy:
    """A running Alloy whose only pipeline is source.api -> blocks -> echo.

        with Alloy() as a:
            out = a.push([({"namespace": "x", "app": "y"}, "a line")])

    `push` returns the entries that came out, in the order they came out, after
    waiting for a sentinel line that was pushed behind them.
    """

    def __init__(self, blocks=None, startup_timeout=60):
        self.blocks = blocks or production_blocks()
        self.backend = choose_backend()
        self.startup_timeout = startup_timeout
        self.pods_port = self.journal_port = self.http_port = None
        self.entries = []
        self._lock = threading.Lock()
        self._proc = None
        self._tmp = None
        self.startup_seconds = None
        self.log = []
        self.name = "log-gates-alloy-" + uuid.uuid4().hex[:8]

    # lifecycle
    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="alloy-harness-")
        self.cfg = Path(self._tmp.name) / "config.alloy"
        kind, exe = self.backend
        t0 = time.monotonic()
        self.http_port = _free_port()
        self.pods_port, self.journal_port = _free_port(), _free_port()
        if kind == "native":
            self.cfg.write_text(self._config())
            cmd = [exe, "run", str(self.cfg), f"--storage.path={self._tmp.name}/data",
                   f"--server.http.listen-addr=127.0.0.1:{self.http_port}", "--disable-reporting",
                   "--stability.level=generally-available"]
        else:
            self.cfg.write_text(self._config(docker=True))
            self.cfg.chmod(0o644)
            cmd = ["docker", "run", "--rm", "--name", self.name, "--read-only", "--tmpfs", "/tmp",
                   "-v", f"{self.cfg}:/etc/alloy/config.alloy:ro",
                   "-p", f"127.0.0.1:{self.pods_port}:3500", "-p", f"127.0.0.1:{self.journal_port}:3501",
                   "-p", f"127.0.0.1:{self.http_port}:12345",
                   exe, "run", "/etc/alloy/config.alloy", "--storage.path=/tmp/data",
                   "--server.http.listen-addr=0.0.0.0:12345", "--disable-reporting",
                   "--stability.level=generally-available"]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self._wait_ready(t0)
        self.startup_seconds = time.monotonic() - t0
        return self

    def __exit__(self, *exc):
        if self._proc:
            if self.backend[0] == "docker":
                subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
            else:
                self._proc.terminate()
            try:
                self._proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        if self._tmp:
            self._tmp.cleanup()

    def _config(self, blocks=None, docker=False):
        pod_logs, redact = blocks or self.blocks
        if docker:
            return harness_config(pod_logs, redact, 3500, 3501, listen="0.0.0.0")
        return harness_config(pod_logs, redact, self.pods_port, self.journal_port)

    def _read(self):
        for raw in self._proc.stdout:
            try:
                o = json.loads(raw)
            except ValueError:
                self.log.append(raw.rstrip())
                continue
            if o.get("component_id") == "loki.echo.out" and "entry" in o:
                with self._lock:
                    self.entries.append(Entry(o))
            else:
                self.log.append(o)

    def _wait_ready(self, t0):
        url = f"http://127.0.0.1:{self.http_port}/-/ready"
        while time.monotonic() - t0 < self.startup_timeout:
            if self._proc.poll() is not None:
                raise RuntimeError("alloy exited at startup:\n" + "\n".join(map(str, self.log[-15:])))
            try:
                if urllib.request.urlopen(url, timeout=1).status == 200:
                    # the API sources listen a moment after "ready"
                    ok = True
                    for port in (self.pods_port, self.journal_port):
                        with socket.socket() as s:
                            s.settimeout(1)
                            ok = ok and s.connect_ex(("127.0.0.1", port)) == 0
                    if ok:
                        return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.05)
        raise RuntimeError("alloy not ready in time:\n" + "\n".join(map(str, self.log[-15:])))

    # use
    def reload(self, blocks):
        """Write a new pipeline and POST /-/reload (what the config reloader does).

        Raises urllib.error.HTTPError (400) when Alloy refuses the configuration;
        it then keeps running the old one.
        """
        self.cfg.write_text(self._config(blocks, docker=self.backend[0] == "docker"))
        req = urllib.request.Request(f"http://127.0.0.1:{self.http_port}/-/reload", method="POST")
        urllib.request.urlopen(req, timeout=10).read()
        self.blocks = blocks

    def push(self, items, journal=False, timeout=20, raw=False):
        """items: (labels, line) or (labels, line, structured_metadata).

        Pod lines are wrapped in the CRI format unless raw=True (a line that
        is already CRI, e.g. a P partial). journal=True pushes to the journal
        source: the line goes in as it is, to the redact block. Returns the
        entries that came out for THESE items (the sentinel is removed).
        """
        sentinel = "harness-sentinel-" + uuid.uuid4().hex
        with self._lock:
            start = len(self.entries)
        streams = {}
        for it in items:
            labels, line = it[0], it[1]
            sm = it[2] if len(it) > 2 else None
            key = json.dumps(labels, sort_keys=True)
            values = streams.setdefault(key, (labels, []))[1]
            v = [str(time.time_ns() + len(values)), line if (raw or journal) else cri(line)]
            if sm:
                v.append(sm)
            values.append(v)
        port = self.journal_port if journal else self.pods_port
        self._post(port, {"streams": [{"stream": l, "values": v} for l, v in streams.values()]})
        sentinel_stream = {"namespace": "harness", "app": "sentinel", "job": "kubernetes-pods"}
        self._post(port, {"streams": [{"stream": sentinel_stream,
                                       "values": [[str(time.time_ns()), sentinel if journal else cri(sentinel)]]}]})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                got = self.entries[start:]
            if any(e.line == sentinel for e in got):
                time.sleep(0.15)  # entries of other streams still in flight
                with self._lock:
                    got = self.entries[start:]
                return [e for e in got if e.line != sentinel]
            time.sleep(0.02)
        raise TimeoutError("sentinel did not come out")

    def _post(self, port, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/loki/api/v1/push",
                                     json.dumps(body).encode(), {"Content-Type": "application/json"})
        for _ in range(40):
            try:
                urllib.request.urlopen(req, timeout=20).read()
                return
            except urllib.error.URLError:
                time.sleep(0.1)
        raise RuntimeError("push refused")


# ---------------------------------------------------------------- the CLI

def alloy_cli(args, stdin=None):
    """Run `alloy <args>` (fmt) on the same backend; stdin only for fmt -."""
    kind, exe = choose_backend()
    cmd = [exe] + args if kind == "native" else ["docker", "run", "--rm", "-i", exe] + args
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True)
