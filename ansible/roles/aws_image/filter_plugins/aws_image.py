"""mainbus node-image on aws (ADR-0046, "Node OS image";
https://docs.hardstaq.com/mainbus/aws.html#mainbus-node-image): the judgements of a run, as pure functions of what
EC2 answered (DescribeImages, DescribeSnapshots). No call to AWS here;
tasks/ make them with mainbus_aws, and tests/aws_image checks these on
fixtures.

aws_image_judge     keep, wait, build or replace, from the environment's AMIs of the release's OS
aws_image_items     the images or snapshots of a DescribeImages or DescribeSnapshots result
aws_image_tags      an EC2 item's tags as a dict
"""

from __future__ import annotations

TAG = "mainbus/env"
# EC2's image states: pending while the AMI is registered, available, and
# the ones that never become usable.
PENDING = ("pending",)
AVAILABLE = ("available",)


def aws_image_tags(item):
    """An EC2 item's tagSet ({key, value}) or Tags ({Key, Value}) as a dict."""
    out = {}
    for t in (item or {}).get("tagSet") or (item or {}).get("Tags") or []:
        if isinstance(t, dict):
            out[str(t.get("key", t.get("Key")))] = str(t.get("value", t.get("Value", "")))
    return out


def aws_image_items(result, key="imagesSet"):
    """The items of a DescribeImages (imagesSet) or DescribeSnapshots
    (snapshotSet) result."""
    return [i for i in ((result or {}).get(key) or []) if isinstance(i, dict)]


def _snapshots(image):
    out = []
    for mapping in image.get("blockDeviceMapping") or []:
        snap = ((mapping or {}).get("ebs") or {}).get("snapshotId")
        if snap:
            out.append(str(snap))
    return out


def _disk(tags):
    try:
        return int(tags.get("mainbus/disk-size", ""))
    except ValueError:
        return None


def aws_image_judge(result, wanted, root_gb, rebuild=False):
    """What mainbus node-image does with the environment's AMIs of the
    release's OS.

    result: DescribeImages' result (filtered to Owner self and by the env,
    os and arch tags; each tag checked again here, whatever EC2 answered).
    wanted: the tags an AMI of this build carries (mainbus/env, mainbus/os,
    mainbus/arch, mainbus/sha256). root_gb: the nodes' root volume.
    rebuild: build even when a usable AMI exists.

    Returns {action, matching, usable, pending, stale, stale_snapshots}:
    action wait (an AMI being registered: wait, then judge again), keep (a
    usable AMI: available, this sha256, a disk the root volume holds),
    replace (build, then deregister the stale ones and delete their
    snapshots) or build (none)."""
    wanted = {str(k): str(v) for k, v in (wanted or {}).items()}
    select = {k: wanted[k] for k in (TAG, "mainbus/os", "mainbus/arch") if k in wanted}
    matching, usable, pending, stale, snaps = [], [], [], [], []
    for image in aws_image_items(result):
        tags = aws_image_tags(image)
        if any(tags.get(k) != v for k, v in select.items()):
            continue
        iid = str(image.get("imageId", ""))
        matching.append(iid)
        state = str(image.get("imageState", ""))
        disk = _disk(tags)
        ok = (state in AVAILABLE and tags.get("mainbus/sha256") == wanted.get("mainbus/sha256")
              and disk is not None and disk <= int(root_gb))
        if state in PENDING:
            pending.append(iid)
        elif ok and not rebuild:
            usable.append(iid)
        else:
            stale.append(iid)
            snaps += _snapshots(image)
    action = ("wait" if pending else "keep" if usable else "replace" if stale else "build")
    return {"action": action, "matching": matching, "usable": usable, "pending": pending, "stale": stale,
            "stale_snapshots": snaps}


class FilterModule:
    def filters(self):
        return {
            "aws_image_judge": aws_image_judge,
            "aws_image_items": aws_image_items,
            "aws_image_tags": aws_image_tags,
        }
