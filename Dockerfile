FROM python:3.14-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
WORKDIR /opt/nest
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
RUN uv sync --locked --no-dev --no-editable --compile-bytecode

# HPC runtime image, converted to `images/uv-python314.sif` on the cluster. It runs
# `uv sync` for user environments and for the worker bundle Nest stages, so it
# carries the same Python and uv as the Controller, plus Git (uv's Git dependency
# sources), CA certificates (verified HTTPS) and the OpenSSH client (ssh:// Git
# URLs). It also carries the user-space InfiniBand verbs libraries and providers
# (rdma-core), so NCCL and MPI in distributed calls can use the host HCAs that
# Apptainer exposes under /dev/infiniband instead of falling back to TCP. Build it
# with `docker build --target hpc-runtime`; see docs/source/runtime-image.md. It is
# not the default target.
FROM python:3.14-slim-bookworm AS hpc-runtime

LABEL org.opencontainers.image.source="https://github.com/cerulean-works/nest"
LABEL org.opencontainers.image.description="Nest HPC runtime (Python, uv and Git) for Apptainer"

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /uvx /usr/local/bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git openssh-client \
        ibverbs-providers libibverbs1 librdmacm1 rdma-core \
    && rm -rf /var/lib/apt/lists/*

CMD ["python"]

FROM python:3.14-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/cerulean-works/nest"
LABEL org.opencontainers.image.description="Nest gRPC Controller for Slurm clusters"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates gosu netcat-openbsd openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin nest

WORKDIR /opt/nest
COPY --from=builder /opt/nest/.venv/ /opt/nest/.venv/
# The worker bundle's files: the Controller stages them on each Platform's cluster
# (`<workdir>/releases/<bundle ID>/`), so no Nest checkout is needed there. See
# nest.worker_bundle.
COPY scripts/worker.sbatch scripts/environment-smoke.sbatch scripts/apptainer-smoke.sbatch \
    /opt/nest/worker-bundle/scripts/
COPY pyproject.toml uv.lock /opt/nest/worker-bundle/
COPY src/nest/ /opt/nest/worker-bundle/src/nest/
COPY --chmod=755 docker/controller-entrypoint.sh /usr/local/bin/nest-controller-entrypoint

ENV PATH="/opt/nest/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NEST_CONTROLLER_BIND="0.0.0.0:50051"

EXPOSE 50051
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "nest.healthcheck"]

ENTRYPOINT ["/usr/local/bin/nest-controller-entrypoint"]
CMD ["python", "-m", "nest.controller"]
