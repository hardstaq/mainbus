//! The image of mainbus-ui and vpn-leavers (Dockerfile). Reproducible: its
//! digest depends only on pinned inputs, the sources, the base images (by
//! digest), the version (the Dockerfile's, the release file's, never the
//! commit) and the BuildKit that builds it, so it can be pinned in the same
//! commit as the change. SOURCE_DATE_EPOCH is a constant (0) and
//! rewrite-timestamp sets every file to it. BuildKit gzips the layers itself
//! and another version gives other bytes, so the build never uses the
//! machine's default builder (docker's built-in BuildKit moves with every
//! docker upgrade): it runs in the buildx builder BUILDER, a
//! docker-container running BUILDKIT_IMAGE, the release file's
//! toolchain.buildkit.image (tests/render/validate.py checks they agree).
//! scripts/image-builder.sh creates it on demand and again when the pin
//! changes; it is stopped after each build (it starts again in under a
//! second, its cache kept in its volume) and never made the default. The
//! digest is pinned in releases/<version>.yaml (mainbus.digest); `mainbus
//! up` builds it again and pushes it to the installation's Forgejo
//! registry (ansible/roles/mainbus_image, platform/mainbus-ui/README.md
//! "Image").
//!
//!   mainbus image       into the local docker as --image, pushes nothing
//!   mainbus image-oci   an OCI layout tar at --output, for the push
//!
//! With --ci-job, either builds the CI job image instead
//! (platform/ci-runners/job-image/Dockerfile, its own directory as the
//! context; platform/ci-runners/README.md), the same way and in the same builder, pinned in the
//! release file as ci_runners.job_image.digest.
//!
//! One build at a time on the workstation, whichever environment's up, CI
//! job or shell asks: they share the builder, and each build stops it at
//! its end, so a second build would lose it mid-way. LOCK covers the
//! builder's set-up, the build and the stop: the shell that runs them
//! opens it read-only as fd 9 and waits for flock, so every program it
//! starts holds it too, as the host lock of the frame (src/run/lock.rs).

use std::path::Path;

use super::{Ctx, Step, refuse, shared_lock_file};

pub const BUILDER: &str = "mainbus";
pub const BUILDKIT_IMAGE: &str =
    "docker.io/moby/buildkit:v0.35.1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c";
pub const LOCK: &str = "/tmp/mainbus-image-builder.lock";

/// The CI job image's Dockerfile and context (platform/ci-runners).
pub const CI_JOB_DIR: &str = "platform/ci-runners/job-image";

/// $1 the lock, $2 the builder, $3 BuildKit's image, $4 the output ("" for
/// the builder alone), $5 the Dockerfile, $6 the context. The builder is
/// stopped after the build, whether it passed or not.
pub const LOCKED_BUILD: &str = r#"exec 9<"$1" && flock 9 || exit 1
if [ -z "$4" ]; then exec scripts/image-builder.sh "$2" "$3"; fi
scripts/image-builder.sh "$2" "$3" &&
  SOURCE_DATE_EPOCH=0 docker buildx build --builder "$2" --build-arg SOURCE_DATE_EPOCH --provenance=false \
    --output "$4" -f "$5" "$6"
s=$?
docker buildx stop "$2"
exit $s"#;

/// image-builder, image or image-oci.
pub fn run(ctx: &mut Ctx) -> Step {
    // type=docker loads the build into the local docker; with OCI media
    // types its digest is image-oci's (docker's containerd image store
    // shows it as the image ID).
    let ci_job = ctx.yes("CI_JOB");
    let output = match ctx.name.as_str() {
        "image" => format!(
            "type=docker,name={},rewrite-timestamp=true,oci-mediatypes=true",
            ctx.val("IMAGE").unwrap_or(if ci_job { "ci-job:dev" } else { "mainbus:dev" })
        ),
        "image-oci" => {
            let def = if ci_job { "ci-job-image.tar" } else { "mainbus-image.tar" };
            let dest = ctx.typed_path(ctx.val("IMAGE_OCI").unwrap_or(def));
            format!("type=oci,dest={dest},rewrite-timestamp=true")
        }
        _ => String::new(),
    };
    let (file, context) =
        if ci_job { (format!("{CI_JOB_DIR}/Dockerfile"), CI_JOB_DIR) } else { ("Dockerfile".to_string(), ".") };
    // A comma would be another key of buildx's --output.
    if ctx.values.iter().any(|(_, v)| v.contains(',')) {
        return refuse(format!("mainbus {}: a ',' is not allowed in the image's name or path", ctx.name));
    }
    if !ctx.dry_run {
        shared_lock_file(Path::new(LOCK));
    }
    let mut c = ctx.command("sh");
    c.arg("-c").arg(LOCKED_BUILD).arg("sh").arg(LOCK).arg(BUILDER).arg(BUILDKIT_IMAGE).arg(output);
    c.arg(file).arg(context);
    ctx.run(c)
}
