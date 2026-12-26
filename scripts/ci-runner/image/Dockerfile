# The Nest CI runner image (docs/source/ci-self-hosted-runner.md). Every job's
# container starts from it on sysbox-runc and is removed after the job. Built on the
# CI host by setup-runners.sh, from pinned inputs:
#   BASE_IMAGE          Ubuntu 24.04 by digest
#   RUNNER_VERSION      the actions/runner release, checked against RUNNER_SHA256
#   PLAYWRIGHT_VERSION  from uv.lock, for Chromium's system libraries
# It holds what GitHub-hosted runners have and the routed jobs use without sudo
# (check-tools.sh lists it): Git, Python, the OpenSSH client, the PostgreSQL 17
# client tools, shellcheck, an en_US.UTF-8 locale, Chromium's libraries, and Docker
# Engine with Compose and Buildx for the container's own daemon. The
# entrypoint, the job-started hook and the job gate are not in the image: the host
# mounts them read-only (/opt/nest-ci).
ARG BASE_IMAGE=ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
FROM ${BASE_IMAGE}

ARG RUNNER_VERSION
ARG RUNNER_SHA256
ARG PLAYWRIGHT_VERSION
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

RUN [[ $RUNNER_VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    && [[ $RUNNER_SHA256 =~ ^[0-9a-f]{64}$ ]] \
    && [[ $PLAYWRIGHT_VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gcc git gnupg iproute2 \
        iptables jq libc6-dev locales netcat-openbsd openssh-client openssl procps python-is-python3 \
        python3 python3-venv tar unzip util-linux xz-utils zsh zstd postgresql-common sudo \
    && locale-gen en_US.UTF-8 \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc \
    && . /etc/os-release \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
        > /etc/apt/sources.list.d/docker.list \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io \
        docker-buildx-plugin docker-compose-plugin postgresql-client-17 \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /tmp/playwright \
    && /tmp/playwright/bin/pip install --quiet "playwright==$PLAYWRIGHT_VERSION" \
    && /tmp/playwright/bin/playwright install-deps chromium \
    && rm -rf /tmp/playwright /root/.cache /var/lib/apt/lists/*

# The shellcheck version GitHub-hosted test jobs install too.
COPY --chmod=0755 install-shellcheck.sh /tmp/install-shellcheck.sh
RUN /tmp/install-shellcheck.sh /usr/local/bin && rm /tmp/install-shellcheck.sh

# The job's user: in the docker group of the container's own daemon. Its one sudo
# rule starts the root-owned job gate (sudoers); it has no other root access.
COPY --chmod=0440 sudoers /etc/sudoers.d/nest-ci
RUN visudo --check --quiet --file /etc/sudoers.d/nest-ci
RUN useradd --create-home --uid 1001 --shell /bin/bash runner \
    && usermod --append --groups docker runner \
    && curl -fsSL -o /tmp/runner.tar.gz \
        "https://github.com/actions/runner/releases/download/v$RUNNER_VERSION/actions-runner-linux-x64-$RUNNER_VERSION.tar.gz" \
    && echo "$RUNNER_SHA256  /tmp/runner.tar.gz" | sha256sum --check --quiet \
    && install -d -o runner -g runner /home/runner/runner \
    && tar -xzf /tmp/runner.tar.gz -C /home/runner/runner --no-same-owner \
    && /home/runner/runner/bin/installdependencies.sh \
    && chown -R runner:runner /home/runner/runner \
    && rm -rf /tmp/runner.tar.gz /var/lib/apt/lists/*

# Fails the build, naming it, if a command or locale the routed jobs need is missing.
COPY --chmod=0755 check-tools.sh /usr/local/lib/nest-ci/check-tools.sh
# HOME as the entrypoint sets it: Docker's CLI looks for its plugins' settings there.
RUN setpriv --reuid=runner --regid=runner --init-groups \
    env HOME=/home/runner /usr/local/lib/nest-ci/check-tools.sh

LABEL org.cerulean-works.nest-ci.image=runner
