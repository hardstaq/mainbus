#!/usr/bin/env python3
"""A stub for mainbus image-oci in tests/mainbus_image: writes a small OCI
layout tar (index, one manifest, its config and two layers) with fixed
content, so its manifest digest is known in advance. `stub_build.py DEST`
writes the tar and appends "build" to the calls file next to this script;
`stub_build.py --digest` prints the manifest digest."""
import hashlib
import io
import json
import os
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))


def blob(data):
    return "sha256:" + hashlib.sha256(data).hexdigest(), data


def layout():
    config = blob(b'{"architecture":"amd64","os":"linux"}')
    layers = [blob(b"layer one"), blob(b"layer two")]
    manifest = blob(json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                   "digest": config[0], "size": len(config[1])},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": d, "size": len(b)}
                   for d, b in layers],
    }, sort_keys=True).encode())
    index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                        "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json",
                                       "digest": manifest[0], "size": len(manifest[1])}]}).encode()
    files = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}', "index.json": index}
    for d, b in [config, *layers, manifest]:
        files["blobs/sha256/" + d.split(":")[1]] = b
    return manifest[0], files


def main(argv):
    digest, files = layout()
    if argv == ["--digest"]:
        print(digest)
        return 0
    with open(os.path.join(HERE, "calls"), "a") as f:
        f.write("build\n")
    with tarfile.open(argv[0], "w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
