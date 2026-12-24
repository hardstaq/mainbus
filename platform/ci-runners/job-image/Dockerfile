# The CI job image (../README.md, "The job image"): what a job of the label mainbus runs in. Forgejo Runner (one-job,
# the host executor), Git and bash (both already in the runner's image),
# Node.js for JavaScript actions, GNU tar for actions/cache (busybox's tar
# lacks the options it passes), curl, buildctl for the BuildKit sidecar,
# and an entrypoint that adds mainbus-ca to what git, curl, Go and Node.js
# trust.
#
# Reproducible like MainBus's own image (../../../Dockerfile):
# every base pinned by digest, nothing downloaded or installed during the
# build, only files copied, so the same BuildKit (toolchain.buildkit) gives
# the same digest on any machine; mainbus image-check builds it and checks
# the release file's ci_runners.job_image.digest. Built by `mainbus image
# --ci-job` and `mainbus image-oci --ci-job`, pushed by `mainbus up` into each
# installation's own Forgejo registry as mainbus-operator/ci-job, beside
# mainbus-operator/mainbus (ansible/roles/mainbus_image). Every image below
# is Alpine 3.24.4, so node finds the C++ runtime it was built against.
# mainbus test checks these pins against the release file.

# Forgejo Runner v13.3.0 (security fixes over v13.2.2), multi-arch index digest. Its
# image: Alpine 3.24.4, /bin/forgejo-runner, git, bash, tar, dumb-init, the
# user 1000 with HOME=/data.
FROM code.forgejo.org/forgejo/runner:13.3.0@sha256:99467ac759767c1e47088d766dc452d70a64cd737b077e9a374cf97927c2f015 AS runner
# Node.js 24 (LTS), v24.24.0 on Alpine 3.24.4, multi-arch index digest.
FROM docker.io/library/node:24-alpine3.24@sha256:0a86784c21bbebb1d901d01fcfb06659da580c0d7e81a712d93e4fa2fb3a89f0 AS node
# GNU tar 1.35 (Alpine 3.24's tar-1.35-r5) and its libacl, from PHP's
# Alpine 3.24 image, the one official image of that Alpine that keeps them:
# actions/cache calls tar with --posix, -P and
# --files-from, which busybox's tar refuses ("Failed to save", seen in kind).
# The same image has curl (curl-8.23.0-r0): the binary alone, since it
# needs libcurl-8.23.0-r0 (the package's own dependency) and libz, and the
# runner's image has both, its libcurl (git's) the same package release
# and the same file.
FROM docker.io/library/php:8.4-cli-alpine3.24@sha256:d64c04fbee7a93c48226fe40380b5e121856d90739dadb7c74574f9995338700 AS gnutar
# buildctl of the BuildKit the job pod runs as its sidecar (the release's
# toolchain.buildkit, its rootless image): a static binary.
FROM docker.io/moby/buildkit:v0.35.1-rootless@sha256:7d02292556e66feea6d2d89b7ec143503b57e4f59a4efc6b7ece8547e4d3e5be AS buildkit

FROM runner
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=node /usr/lib/libstdc++.so.6.0.34 /usr/lib/libgcc_s.so.1 /usr/lib/
COPY --from=gnutar /bin/tar /usr/local/bin/tar
COPY --from=gnutar /usr/lib/libacl.so.1.1.2302 /usr/lib/
COPY --from=gnutar /usr/bin/curl /usr/bin/curl
COPY --from=buildkit /usr/bin/buildctl /usr/local/bin/buildctl
COPY --chmod=0755 entrypoint.sh /usr/local/bin/ci-job
USER root
# The links node's and PHP's images have (libstdc++'s and libacl's
# sonames, npm, npx), made here rather than copied, so they stay links; then
# a check that node, npm, GNU tar (first in PATH, before busybox's),
# curl (with HTTPS, so it found its libcurl), buildctl and the runner run
# in this image. Node's compile cache is off for the check, and /tmp
# emptied after it, so the layer holds the three links alone and its
# digest does not depend on the run.
RUN ln -s libstdc++.so.6.0.34 /usr/lib/libstdc++.so.6 && \
    ln -s libacl.so.1.1.2302 /usr/lib/libacl.so.1 && \
    ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx && \
    export NODE_DISABLE_COMPILE_CACHE=1 && \
    node --version && npm --version >/dev/null && tar --version | grep -q 'GNU tar' && \
    curl --version && curl -V | grep -q '^Protocols:.* https' && \
    buildctl --version && forgejo-runner --version && \
    rm -rf /tmp/node-compile-cache /data/.npm
USER 1000:1000
ENV HOME=/data
WORKDIR /data
ENTRYPOINT ["/usr/bin/dumb-init", "--", "/usr/local/bin/ci-job"]
