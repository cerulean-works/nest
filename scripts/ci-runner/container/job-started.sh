#!/usr/bin/env bash
# shellcheck disable=SC2317 # the lines after exec run only if sudo does not start
# The runner's job-started hook (ACTIONS_RUNNER_HOOK_JOB_STARTED). Root-owned on the
# host in /opt/nest-ci-runner/container and mounted read-only into every runner
# container. It hands the job to the root-owned gate (job-gate.sh), which stops the
# runner's worker until it has checked the job; see there.
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
shopt -s execfail
exec sudo -n /opt/nest-ci/job-gate.sh

# sudo did not start. Refuse with what the job's user can do: ask root on the host to
# kill the container (it would anyway: no ACCEPT), kill every process of this user
# here, the runner's worker included, and block.
echo "::error::nest-ci: the job gate did not start; the pool refuses this job"
(
    sleep 2
    kill -KILL -1
) &
(printf 'refuse\n' > /opt/nest-ci-verdict) 2> /dev/null &
while :; do sleep 3600; done
