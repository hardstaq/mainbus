#!/usr/bin/python
# -*- coding: utf-8 -*-
"""Delete one snapshot image of the environment, its delete protection lifted
first: mainbus purge's node image (ADR-0038).

hetzner.hcloud 7.3.0 has image_info but no module that deletes an image, so
this one does, with the collection's own client and arguments: the token
from HCLOUD_TOKEN (never a task argument), the endpoint from api_endpoint,
which the role always sets. Its labels and type are checked again on the
object itself before anything changes: an image that is not a snapshot
labelled mainbus/env=<env> fails the task and is left as it is. An image
already gone is no change, so a purge that was interrupted runs again.

The collection's module_utils are private to it ("can have breaking changes
at any time"); requirements.yml pins the collection, and mainbus test runs this
module against the stub API (tests/hcloud_teardown), so a new version that
breaks it fails there first.
"""

from __future__ import annotations

from ansible_collections.hetzner.hcloud.plugins.module_utils._base import AnsibleHCloud, AnsibleModule
from ansible_collections.hetzner.hcloud.plugins.module_utils._vendor.hcloud import APIException, HCloudException

DOCUMENTATION = r"""
module: mainbus_hcloud_snapshot
short_description: Delete one snapshot of the environment
description:
  - Lifts the snapshot's delete protection, then deletes it, after checking that it is a snapshot labelled
    mainbus/env=env. Gone already is no change.
options:
  id: {description: The image's id., type: int, required: true}
  env: {description: The environment whose label the image must carry., type: str, required: true}
"""


class AnsibleHCloudSnapshot(AnsibleHCloud):
    represent = "hcloud_snapshot"


def main():
    module = AnsibleModule(
        argument_spec={
            "id": {"type": "int", "required": True},
            "env": {"type": "str", "required": True},
            **AnsibleHCloud.base_module_arguments(),
        },
        supports_check_mode=True,
    )
    hcloud = AnsibleHCloudSnapshot(module)
    p = module.params
    try:
        try:
            image = hcloud.client.images.get_by_id(p["id"])
        except APIException as exception:
            if exception.code == "not_found":
                module.exit_json(changed=False, hcloud_snapshot=None)
            raise
        labels = image.labels or {}
        if image.type != "snapshot" or labels.get("mainbus/env") != p["env"]:
            module.fail_json(msg=f"image {image.id} is a {image.type} labelled {labels}, not a snapshot labelled "
                                 f"mainbus/env={p['env']}: left as it is")
        result = {"id": image.id, "description": image.description, "labels": labels}
        if not module.check_mode:
            if image.protection["delete"]:
                image.change_protection(delete=False).wait_until_finished()
            image.delete()
        module.exit_json(changed=True, hcloud_snapshot=result)
    except HCloudException as exception:
        hcloud.fail_json_hcloud(exception)


if __name__ == "__main__":
    main()
