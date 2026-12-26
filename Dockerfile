FROM python:3.14-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
WORKDIR /opt/nest
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
RUN uv sync --locked --no-dev --extra s3 --no-editable --compile-bytecode

# The worker bundle the Controller delivers to its Platforms: the batch scripts and
# this version of `nest` with its locked runtime dependencies, installed for the
# compute nodes (NEST_WORKER_MACHINE, `uname -m` there) and the runtime image's
# Python. See scripts/build-worker-bundle.sh and docs/source/deploy.md.
FROM builder AS worker-bundle
ARG NEST_WORKER_MACHINE=x86_64
COPY scripts/build-worker-bundle.sh scripts/worker.sbatch scripts/environment-smoke.sbatch ./scripts/
RUN NEST_WORKER_MACHINE="$NEST_WORKER_MACHINE" PYTHON=/opt/nest/.venv/bin/python \
    bash scripts/build-worker-bundle.sh /opt/nest-worker-bundle

# The commit this image is built from, for the Console's install command
# (NEST_BUILD_REVISION): the build argument when given, else read from the build
# context's `.git` metadata, else empty (the Console then offers `@main` and says
# so). When that commit is exactly a `v*` release tag, the tag is recorded too
# (NEST_BUILD_TAG argument, else the context's tag refs), as the Console's default
# install ref; an untagged build records nothing. The build channel (NEST_BUILD_CHANNEL,
# `main` or `release`) is recorded too: on `release` the Console derives the ref from
# the package version (#424). See docker/build-tag.sh.
# See docker/build-revision.sh and docs/source/deploy.md.
FROM python:3.14-slim-bookworm AS build-revision
ARG NEST_BUILD_REVISION=""
ARG NEST_BUILD_TAG=""
ARG NEST_BUILD_CHANNEL="main"
RUN --mount=type=bind,target=/context \
    sh /context/docker/build-revision.sh "$NEST_BUILD_REVISION" /context > /revision \
    && sh /context/docker/build-tag.sh "$(cat /revision)" "$NEST_BUILD_TAG" /context > /release-tag
# Anything but `release` is `main`.
RUN if [ "$NEST_BUILD_CHANNEL" = release ]; then echo release; else echo main; fi > /channel

# HPC runtime image, converted to `images/uv-python314.sif` on the cluster. It runs
# `uv sync` for user environments and `uv run` for the deployed Nest runtime, so it
# carries the same Python and uv as the Controller, plus Git (uv's Git dependency
# sources), CA certificates (verified HTTPS) and the OpenSSH client (ssh:// Git
# URLs). It also carries the user-space InfiniBand verbs libraries and providers
# (rdma-core), so NCCL and MPI in distributed calls can use the host HCAs that
# Apptainer exposes under /dev/infiniband instead of falling back to TCP, and a C
# compiler (gcc, with the C library headers), which Triton needs at run time to
# build its launcher for torch.compile and FlashAttention kernels. Build it
# with `docker build --target hpc-runtime`; see docs/source/runtime-image.md. It is
# not the default target.
FROM python:3.14-slim-bookworm AS hpc-runtime

LABEL org.opencontainers.image.source="https://github.com/cerulean-works/nest"
LABEL org.opencontainers.image.description="Nest HPC runtime (Python, uv, Git and a C compiler) for Apptainer"

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /uvx /usr/local/bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git openssh-client \
        ibverbs-providers libibverbs1 librdmacm1 rdma-core \
        gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

CMD ["python"]

FROM python:3.14-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/cerulean-works/nest"
LABEL org.opencontainers.image.description="Nest gRPC Controller for Slurm clusters"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates gosu netcat-openbsd openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin nest

# Reads a user's `uv.lock` for a Platform whose compute nodes have no network (#435,
# src/nest/wheel_selection.py), so its digest is fixed here. Use the runtime image's
# version: another one could read a lock differently.
COPY --from=ghcr.io/astral-sh/uv:0.13.1@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 /uv /usr/local/bin/uv

WORKDIR /opt/nest
COPY --from=builder /opt/nest/.venv/ /opt/nest/.venv/
COPY --from=worker-bundle /opt/nest-worker-bundle/ /opt/nest/worker-bundle/
COPY --from=build-revision /revision /opt/nest/REVISION
COPY --from=build-revision /release-tag /opt/nest/RELEASE_TAG
COPY --from=build-revision /channel /opt/nest/CHANNEL
COPY --chmod=755 docker/controller-entrypoint.sh /usr/local/bin/nest-controller-entrypoint

ENV PATH="/opt/nest/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NEST_CONTROLLER_BIND="0.0.0.0:50051" \
    NEST_WORKER_BUNDLE=/opt/nest/worker-bundle

EXPOSE 50051
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "nest.healthcheck"]

ENTRYPOINT ["/usr/local/bin/nest-controller-entrypoint"]
CMD ["python", "-m", "nest.controller"]
