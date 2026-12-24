"""The rescue script of mainbus node-image (roles/hcloud_image,
templates/rescue-image.sh.j2), as tests/hcloud_image/stub_run.yml's first
build rendered it, run here on a file instead of a disk: valid bash, the
image written and checked, a wrong sha256 or a broken download failing
with the disk wiped, and the guard against a disk the running system uses.

The copy run here differs from the rendered one only in the disk (a
regular file, so -b becomes -f), the sha256 and the tools: curl prints a
local xz file, findmnt, wipefs and blockdev are stubs that log; sha256sum,
tee, xz and dd are the real ones. Never touches a disk or the network.

    python tests/hcloud_image/check_rescue_script.py <rendered script>
"""

import hashlib
import lzma
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def stub(path, text):
    path.write_text("#!/usr/bin/env bash\n" + text)
    path.chmod(0o755)


def main():
    rendered = Path(sys.argv[1]).read_text()
    check(subprocess.run(["bash", "-n"], input=rendered, text=True).returncode == 0,
          "the rendered rescue script is valid bash")
    for line in ("[[ -b $disk ]] || fail", "disk=/dev/sda\n", "set -euo pipefail\n"):
        check(line in rendered, f"the rendered script has {line.strip()!r}")
    check(re.search(r"^url=https://download\.opensuse\.org/\S+\.raw\.xz$", rendered, re.M) is not None
          and re.search(r"^sha256=[0-9a-f]{64}$", rendered, re.M) is not None,
          "the rendered script downloads the release's raw.xz over https and pins its sha256")

    with tempfile.TemporaryDirectory(prefix="mainbus-rescue-script-") as tmp:
        tmp = Path(tmp)
        bindir = tmp / "bin"
        bindir.mkdir()
        raw = os.urandom(3 * 1024 * 1024) + bytes(2 * 1024 * 1024)
        xzfile = tmp / "image.raw.xz"
        xzfile.write_bytes(lzma.compress(raw, format=lzma.FORMAT_XZ))
        good = hashlib.sha256(xzfile.read_bytes()).hexdigest()
        broken = tmp / "broken.raw.xz"
        broken.write_bytes(xzfile.read_bytes()[: len(xzfile.read_bytes()) // 2])
        log = tmp / "tools.log"
        # CURL_FAIL fails every call; CURL_STALL_ONCE sends the first 1000 bytes
        # and fails (a stalled mirror, 28) on the first call only.
        stub(bindir / "curl", 'printf "curl %s\\n" "$*" >>"$TOOLS_LOG"\n'
                              '[[ -z ${CURL_FAIL:-} ]] || exit 22\n'
                              'if [[ -n ${CURL_STALL_ONCE:-} && ! -e $CURL_STALL_ONCE ]]; then\n'
                              '  touch "$CURL_STALL_ONCE"; head -c 1000 "$CURL_FILE"; exit 28\nfi\n'
                              'cat "$CURL_FILE"\n')
        stub(bindir / "findmnt", 'printf "findmnt %s\\n" "$*" >>"$TOOLS_LOG"\necho "${ROOT_SOURCE:-tmpfs}"\n')
        stub(bindir / "wipefs", 'printf "wipefs %s\\n" "$*" >>"$TOOLS_LOG"\n[[ -z ${WIPEFS_FAIL:-} ]] || exit 1\n')
        stub(bindir / "sleep", 'printf "sleep %s\\n" "$*" >>"$TOOLS_LOG"\n')
        stub(bindir / "blockdev", 'printf "blockdev %s\\n" "$*" >>"$TOOLS_LOG"\n')

        def run(sha256, curl_file=xzfile, **env):
            disk = tmp / "disk"
            disk.write_bytes(b"\xff" * (8 * 1024 * 1024))
            log.write_text("")
            script = rendered.replace("[[ -b $disk ]]", "[[ -f $disk ]]")
            script = re.sub(r"^disk=.*$", f"disk={disk}", script, flags=re.M)
            script = re.sub(r"^sha256=.*$", f"sha256={sha256}", script, flags=re.M)
            # A session of its own, so a process the script leaves behind
            # holding its output (the ssh session would hang on it) is
            # found by the timeout and killed with it.
            proc = subprocess.Popen(["bash", "-s"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, start_new_session=True,
                                    env={"PATH": f"{bindir}:{os.environ['PATH']}", "TOOLS_LOG": str(log),
                                         "CURL_FILE": str(curl_file), **env})
            try:
                out, err = proc.communicate(script, timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                out, err = proc.communicate()
                err += "\nTIMEOUT: the script or a process it left kept its output open"
            r = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
            return r, disk.read_bytes(), log.read_text().splitlines()

        r, disk, tools = run(good)
        check(r.returncode == 0 and disk[: len(raw)] == raw and f"sha256 {good}" in r.stdout,
              f"the image is written and checked {r.stderr.strip()[-300:]}")
        curl = [t for t in tools if t.startswith("curl ")]
        check(len(curl) == 1 and "--fail" in curl[0] and "--retry" not in curl[0]
              and "--proto =https,http --proto-redir =https,http" in curl[0]
              and "--write-out %{stderr}" in curl[0]
              and curl[0].endswith(" " + re.search(r"^url=(\S+)$", rendered, re.M)[1]),
              f"one curl, failing on an HTTP error, never retrying into the same stream, any mirror's"
              f" scheme (the url itself is https), the mirror named on stderr {curl}")
        check([t for t in tools if t.startswith("wipefs ")] == [f"wipefs --all --force {tmp / 'disk'}"]
              and tools[-1] == f"blockdev --flushbufs {tmp / 'disk'}",
              f"the old signatures wiped before, the buffers flushed after {tools}")

        r, disk, tools = run("0" * 64)
        check(r.returncode == 1 and disk[: 16 * 1024 * 1024] == bytes(len(disk[: 16 * 1024 * 1024]))
              and len(disk) >= 16 * 1024 * 1024 and "the disk was wiped" in r.stderr,
              f"a wrong sha256 fails with the disk's start zeroed {r.returncode} {r.stderr.strip()[-200:]}")

        r, disk, tools = run(hashlib.sha256(broken.read_bytes()).hexdigest(), curl_file=broken)
        check(r.returncode != 0 and "written and checked" not in r.stdout,
              f"a broken download fails (xz) {r.returncode}")

        r, disk, tools = run(good, CURL_FAIL="1")
        check(r.returncode != 0 and "written and checked" not in r.stdout
              and len([t for t in tools if t.startswith("curl ")]) == 3
              and disk[: 16 * 1024 * 1024] == bytes(len(disk[: 16 * 1024 * 1024])),
              f"a failed curl is tried three times, then fails with the disk's start zeroed {r.returncode}")

        r, disk, tools = run(good, CURL_STALL_ONCE=str(tmp / "stalled"))
        check(r.returncode == 0 and disk[: len(raw)] == raw and f"sha256 {good}" in r.stdout
              and len([t for t in tools if t.startswith("curl ")]) == 2
              and len([t for t in tools if t.startswith("wipefs ")]) == 2,
              f"a download that stalls once is started again from the beginning and written"
              f" {r.returncode} {r.stderr.strip()[-300:]}")

        r, disk, tools = run(good, WIPEFS_FAIL="1")
        check(r.returncode != 0 and "TIMEOUT" not in r.stderr and not [t for t in tools if t.startswith("curl ")],
              f"a failed wipefs fails at once, leaving nothing that holds the ssh session open"
              f" {r.returncode} {r.stderr.strip()[-300:]}")

        r, disk, tools = run(good, ROOT_SOURCE=str(tmp / "disk") + "2")
        check(r.returncode == 1 and "not the rescue system" in r.stderr and disk == b"\xff" * (8 * 1024 * 1024)
              and not [t for t in tools if t.startswith(("curl ", "wipefs "))],
              f"a disk that holds / is refused before anything is written {r.stderr.strip()[-200:]}")

    if failures:
        print(f"{len(failures)} failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
