# The image of MainBus's own components, in Rust: mainbus-ui,
# vpn-leavers and runner-spawner (platform/ci-runners), three static binaries on
# distroless static, as a non-root user.
# One image for all three: one build, one digest to pin and follow for CVEs; the
# Deployments and the CronJob pick their binary with command.
#
# Reproducible: base images pinned by digest, the Rust release of the
# release file (toolchain.workstation.rust; mainbus test checks RUST_VERSION
# agrees), every crate pinned with its checksum by rust/Cargo.lock
# (--locked), the same paths in every build, no build ID, nothing from the
# build machine, and no commit: the version is the release file's
# (mainbus.version; mainbus test checks VERSION agrees), so the digest depends
# only on these files, the sources and the BuildKit that builds them, and
# can be pinned in the release file in the same commit as the change.
# BuildKit compresses the layers itself, so mainbus image builds only in a
# builder of its own running the release file's BuildKit
# (toolchain.buildkit; cli/src/targets/image.rs), never with `docker build`, whose BuildKit
# changes with docker. Built with `mainbus image`, pushed by `mainbus up` into
# each installation's own Forgejo registry (platform/mainbus-ui/README.md,
# "Image").
#
# The build downloads the crates of rust/Cargo.lock from crates.io (the
# Go build needed nothing but its standard library); cargo checks each one
# against the checksum in the lock file.

# rust:1.100.1-alpine (Alpine 3.24.4), multi-arch index digest. Its host is
# x86_64-unknown-linux-musl, whose binaries are static
# by default; it carries gcc and musl-dev, which ring's C and assembly
# need. No rustup call, no other target.
FROM docker.io/library/rust:1.100.1-alpine@sha256:18f976945a72e7862f00f6aa3b3c96e4abb0db4316dbb098498b0eb1b936c915 AS build
ARG RUST_VERSION=1.100.1
ARG VERSION=v0.2.0-dev
WORKDIR /src
# Refuse a base image whose Rust is not the pinned one.
RUN test "$(rustc --version | cut -d' ' -f2)" = "${RUST_VERSION}"
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/src ./src
COPY rust/static ./static
# MAINBUS_VERSION is read at compile time (src/bin/*.rs, VERSION). A
# download from crates.io that fails is tried again (cargo's default is 3).
ENV CARGO_TERM_COLOR=never CARGO_NET_RETRY=10 MAINBUS_VERSION=${VERSION}
# The release profile strips and links each binary with LTO
# (rust/Cargo.toml). Refuse a binary that asks for a dynamic loader: the
# final image has none.
RUN cargo build --release --locked && \
    mkdir /out && cp target/release/mainbus-ui target/release/vpn-leavers target/release/runner-spawner /out/ && \
    ! readelf -l /out/mainbus-ui /out/vpn-leavers /out/runner-spawner | grep -q 'program interpreter'

# distroless static-debian13, nonroot (uid 65532): CA certificates, tzdata,
# /etc/passwd, no shell, no package manager. Multi-arch index digest
# (a Dependabot bump).
FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5
COPY --from=build /out/mainbus-ui /out/vpn-leavers /out/runner-spawner /
USER 65532:65532
ENTRYPOINT ["/mainbus-ui"]
