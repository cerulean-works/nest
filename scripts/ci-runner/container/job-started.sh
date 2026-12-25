#!/usr/bin/env bash
# The runner's job-started hook (ACTIONS_RUNNER_HOOK_JOB_STARTED). Root-owned on the
# host in /opt/nest-ci-runner/container and mounted read-only into every runner
# container. It hands the job to the root-owned gate (job-gate.sh), which stops the
# runner's worker until root on the host has the gate's ACCEPT; see there. The gate
# returns only after an ACCEPT.
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
sudo -n /opt/nest-ci/job-gate.sh && exit 0

# sudo did not start the gate, or ended without its ACCEPT. Refuse with what the
# job's user can do: kill every process of this user here, the runner's worker
# included, arming that first, then ask root on the host to kill the container (it
# would anyway: no ACCEPT), and block.
echo "::error::nest-ci: the job gate did not accept this job; the pool refuses it"
(
    sleep 2
    kill -KILL -1
) &
(printf 'refuse\n' > /opt/nest-ci-verdict) 2> /dev/null &
while :; do sleep 3600; done
