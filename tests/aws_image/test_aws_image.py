"""mainbus node-image on aws (roles/aws_image, playbooks/07-aws-node-image.yml)
against the local AWS (tests/aws_stub with tests/aws_reserve/moto_cfn.py),
on a copy of examples/environments/aws-sample named asample.

First the judgement on fixtures (keep, wait, build, replace; another
environment's AMIs never counted). Then the runs, the release's raw image a
tiny raw.xz served on 127.0.0.1 (a copy of the newest release file with its url
and sha256, through -e mainbus_release_file): a build writes only the
non-zero blocks, completes the snapshot, tags its size and registers the AMI
with the tags mainbus up looks for; a second run reads only; a release whose
sha256 does not match the file completes nothing and registers nothing; a
rebuild replaces the AMI and deletes its snapshot only once the new one is
available, and leaves another environment's AMI as it was. Every call is
one the cluster_write policy allows, and no key is in any output.

    uv run --group aws-test python tests/aws_image/test_aws_image.py
"""

import hashlib
import lzma
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "aws_reserve"))
sys.path.insert(0, str(HERE.parents[1] / "ansible/roles/aws_image/filter_plugins"))
from driver import ENV, REPO, Lab, check, finish, seed_ami, tags  # noqa: E402
from aws_image import aws_image_judge  # noqa: E402
sys.path.append(str(HERE.parent))
import newest_release  # noqa: E402

OS = "openSUSE-Leap-Micro.x86_64-6.2-Base-Build12.9"
BLOCK = 524288


def image(iid, state="available", env=ENV, os_tag=OS, sha="a" * 64, disk="1", snap="snap-1"):
    t = {"mainbus/env": env, "mainbus/os": os_tag, "mainbus/arch": "x86_64", "mainbus/sha256": sha,
         "mainbus/disk-size": disk}
    return {"imageId": iid, "imageState": state, "tagSet": [{"key": k, "value": v} for k, v in t.items()],
            "blockDeviceMapping": [{"deviceName": "/dev/xvda", "ebs": {"snapshotId": snap}}]}


def judgements():
    wanted = {"mainbus/env": ENV, "mainbus/os": OS, "mainbus/arch": "x86_64", "mainbus/sha256": "a" * 64}
    j = lambda images, rebuild=False, root=40: aws_image_judge({"imagesSet": images}, wanted, root, rebuild)  # noqa
    check(j([])["action"] == "build", "no AMI: build")
    check(j([image("ami-1")])["action"] == "keep", "a usable AMI: keep")
    check(j([image("ami-1", state="pending")])["action"] == "wait", "an AMI being registered: wait")
    r = j([image("ami-1", sha="b" * 64, snap="snap-9")])
    check(r["action"] == "replace" and r["stale"] == ["ami-1"] and r["stale_snapshots"] == ["snap-9"],
          "another build of the OS: replace it and its snapshot")
    check(j([image("ami-1", disk="50")])["action"] == "replace", "a disk the root volume cannot hold: replace")
    check(j([image("ami-1", disk="x")])["action"] == "replace", "no disk size: replace")
    check(j([image("ami-1", state="failed")])["action"] == "replace", "a failed AMI: replace")
    check(j([image("ami-1")], rebuild=True)["action"] == "replace", "a rebuild replaces a usable AMI")
    r = j([image("ami-1", env="other"), image("ami-2", os_tag="other-os")])
    check(r["action"] == "build" and r["matching"] == [], "another environment's or OS's AMI is never counted")
    r = j([image("ami-1"), image("ami-2", sha="b" * 64)])
    check(r["action"] == "keep" and r["stale"] == ["ami-2"], "a usable AMI kept, the stale one listed")


class Files(BaseHTTPRequestHandler):
    files = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.files.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def release_file(tmp, url, sha):
    doc = yaml.safe_load(newest_release.PATH.read_text())
    doc["nodes"]["os"]["raw"].update(url=url, sha256=sha)
    path = Path(tmp) / f"release-{sha[:8]}.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return str(path)


def runs():
    lab = Lab(prefix="mainbus-aws-image-test-")
    # 8 blocks of 512 KiB, three of them not all zeros (the first, one in
    # the middle, the last, partly): what the upload writes.
    raw = bytearray(7 * BLOCK + 4096)
    raw[0:8] = b"LEAPMICR"
    raw[4 * BLOCK + 11] = 7
    raw[7 * BLOCK + 4095] = 9
    xz = lzma.compress(bytes(raw), preset=1)
    sha = hashlib.sha256(xz).hexdigest()
    Files.files = {"/" + OS + ".raw.xz": xz}
    server = ThreadingHTTPServer(("127.0.0.1", 0), Files)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/{OS}.raw.xz"
    good = {"mainbus_release_file": release_file(lab.tmp, url, sha)}
    ec2 = lab.boto("ec2")
    try:
        other_ami, other_snap = seed_ami(lab, name="other", env="other", sha256=sha)

        r = lab.play("07-aws-node-image.yml", ["cluster_write"], good)
        check(r.rc == 0, f"the first run builds the AMI: {r if r.rc else ''}")
        check(r.writes[:1] == ["StartSnapshot"] and r.writes.count("PutSnapshotBlock") == 3
              and "CompleteSnapshot" in r.writes and r.writes[-2:] == ["CreateTags", "RegisterImage"],
              f"only the 3 blocks that are not zeros are written, then the AMI registered: {r.writes}")
        images = ec2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])["Images"]
        check(len(images) == 1, f"one AMI of the environment: {[i['ImageId'] for i in images]}")
        ami = images[0]
        t = tags(ami.get("Tags"))
        check(t.get("mainbus/os") == OS and t.get("mainbus/arch") == "x86_64" and t.get("mainbus/sha256") == sha
              and t.get("mainbus/disk-size") == "1" and t.get("mainbus/role") == "image",
              f"the AMI carries the tags mainbus up looks for: {t}")
        check(ami["Name"].startswith(f"mainbus-{ENV}-{OS}-") and len(ami["Name"].rsplit("-", 1)[1]) == 12,
              f"the AMI's name is mainbus-<env>-<image stem>-<YYYYmmddHHMM>: {ami['Name']}")
        snap = ami["BlockDeviceMappings"][0]["Ebs"]["SnapshotId"]
        s = ec2.describe_snapshots(SnapshotIds=[snap])["Snapshots"][0]
        st = tags(s.get("Tags"))
        check(s["State"] == "completed" and st.get("mainbus/sha256") == sha and st.get("mainbus/disk-size") == "1"
              and st.get("mainbus/env") == ENV, f"its snapshot is completed and tagged: {s['State']} {st}")
        check(lab.refused() == [], f"every call is one cluster_write's policy allows: {lab.refused()}")

        r = lab.play("07-aws-node-image.yml", ["cluster_write"], good)
        check(r.rc == 0 and r.writes == [], f"a second run reads only: {r.writes} {r if r.rc else ''}")
        check("keep:" in r.out, "and says it keeps the AMI")

        bad = {"mainbus_release_file": release_file(lab.tmp, url, "0" * 64)}
        r = lab.play("07-aws-node-image.yml", ["cluster_write"], {**bad, "aws_image_rebuild": True})
        check(r.rc != 0 and "not the release's pinned" in r.out and r.writes == [],
              f"a wrong sha256 starts no snapshot and registers nothing: {r.writes}")

        r = lab.play("07-aws-node-image.yml", ["cluster_write"], {**good, "aws_image_rebuild": True}, verbose=3)
        check(r.rc == 0, f"a rebuild replaces the AMI: {r if r.rc else ''}")
        check(r.writes.index("RegisterImage") < r.writes.index("DeregisterImage") < r.writes.index("DeleteSnapshot"),
              f"the old AMI goes only once the new one is registered: {r.writes}")
        images = ec2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])["Images"]
        check([i["ImageId"] for i in images] != [ami["ImageId"]] and len(images) == 1,
              "the environment has one AMI, the new one")
        left = [x["SnapshotId"] for x in ec2.describe_snapshots(OwnerIds=["self"])["Snapshots"]]
        check(snap not in left, "the old AMI's snapshot is deleted")
        check(other_snap in left and ec2.describe_images(ImageIds=[other_ami])["Images"],
              "another environment's AMI and snapshot are untouched")
        check(lab.refused() == [], f"every call is one cluster_write's policy allows: {lab.refused()}")

        r = lab.play("07-aws-node-image.yml", ["cluster_read"], good)
        check(r.rc != 0 and r.writes == [], "without the cluster_write key nothing is called but the identity")

        r = lab.play("07-aws-node-image.yml", ["cluster_write"], good,
                     inventory=REPO / "examples/environments/libvirt-sample/inventory")
        check(r.rc != 0 and "needs an environment with an aws section" in r.out and r.log == [],
              "an environment on another provider is refused before any call")
    finally:
        server.shutdown()
        lab.close()


if __name__ == "__main__":
    judgements()
    runs()
    finish("aws_image")
