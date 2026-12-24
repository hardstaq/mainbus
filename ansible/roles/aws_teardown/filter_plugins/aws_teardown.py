"""mainbus down and mainbus purge on aws (ADR-0046; https://docs.hardstaq.com/mainbus/aws.html#mainbus-down-and-mainbus-purge):
what a run removes, as pure functions of what
EC2 answered. No call to AWS here; tasks/ make them with mainbus_aws, and
tests/aws_teardown checks these on fixtures. Every item's tags are checked
again here, whatever the filter of the call was: nothing without
mainbus/env=<env> is ever removed.

aws_teardown_judge   the instances to terminate, and the ones that refuse the run
aws_teardown_tagged  the items of a Describe* result tagged for the environment
"""

from __future__ import annotations

TAG = "mainbus/env"
GONE = ("terminated",)


def _tags(item):
    out = {}
    for t in (item or {}).get("tagSet") or []:
        if isinstance(t, dict):
            out[str(t.get("key"))] = str(t.get("value", ""))
    return out


def _instances(results):
    if isinstance(results, dict):
        results = [results]
    out, seen = [], set()
    for result in results or []:
        for reservation in (result or {}).get("reservationSet") or []:
            for instance in (reservation or {}).get("instancesSet") or []:
                iid = (instance or {}).get("instanceId")
                if iid and iid not in seen:
                    seen.add(iid)
                    out.append(instance)
    return out


def _brief(instance):
    tags = _tags(instance)
    return {"id": str(instance.get("instanceId")), "name": tags.get("Name", ""), "node": tags.get("mainbus/node", ""),
            "env": tags.get(TAG, ""), "state": str((instance.get("instanceState") or {}).get("name", "")),
            "vpc": str(instance.get("vpcId", ""))}


def aws_teardown_judge(results, env_name, vpc_id="", nodes=None):
    """What mainbus down does with the instances DescribeInstances found
    (results: one result or a list: the environment's tag, the VPC).

    Returns {targets, foreign, unlisted, waiting}: targets, the instances
    tagged for the environment that are not terminated (each {id, name,
    node, env, state, vpc}); foreign, the live instances in the
    environment's VPC not tagged for it (another environment's, or made by
    hand), which refuse the run before any write; unlisted, the targets'
    names that are not a node of the inventory (named in the output, removed
    too: ours and billed); waiting, the targets already shutting down."""
    live = [_brief(i) for i in _instances(results)]
    live = [i for i in live if i["state"] not in GONE]
    targets = [i for i in live if i["env"] == str(env_name)]
    foreign = [i for i in live if i["env"] != str(env_name) and vpc_id and i["vpc"] == str(vpc_id)]
    nodes = [str(n) for n in nodes or []]
    unlisted = [i["name"] or i["id"] for i in targets if i["node"] not in nodes]
    return {"targets": targets, "foreign": foreign, "unlisted": unlisted,
            "waiting": [i["id"] for i in targets if i["state"] == "shutting-down"]}


def aws_teardown_tagged(result, env_name, key, id_key):
    """The ids (id_key) of the items under key of a Describe* result tagged
    mainbus/env=<env_name>: volumeSet/volumeId, imagesSet/imageId,
    snapshotSet/snapshotId."""
    return [str(i.get(id_key)) for i in (result or {}).get(key) or []
            if isinstance(i, dict) and _tags(i).get(TAG) == str(env_name)]


class FilterModule:
    def filters(self):
        return {
            "aws_teardown_judge": aws_teardown_judge,
            "aws_teardown_tagged": aws_teardown_tagged,
        }
