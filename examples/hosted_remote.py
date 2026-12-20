# Run this only once v0.1.0b1 is listed on https://github.com/cerulean-works/nest/releases
# and the Release Console's Connect page shows it; until then, use v0.1.0a5.
# /// script
# requires-python = ">=3.14"
# dependencies = ["cerulean-nest==0.1.0b1"]
# ///
"""
The smallest program that runs a function on Cerulean-hosted Nest, with uv.

Hosted Early Access profile (public gateway with verified TLS, no Tailscale; see
docs/source/quickstart.md and docs/source/early-access.md). The dependency above
installs the release v0.1.0b1: run this only once v0.1.0b1 is listed on
https://github.com/cerulean-works/nest/releases and the Release Console's Connect page
shows it (until then, the Release deployment runs v0.1.0a5). In a terminal without settings
from another connection:

    unset NEST_AUTH_URL NEST_CONTROLLER_ADDRESS NEST_CONTROLLER_TLS NEST_CONTROLLER_TLS_CA_FILE
    unset NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID NEST_PROFILE
    uv run examples/hosted_remote.py

The first call opens the browser approval on a terminal; or sign in beforehand
with `uv run nest login` from a uv project with the same release dependency (the
Quickstart's `hello-nest`). The private Tailnet path, for existing private users
and rollback, uses the settings in docs/source/hosted-connection.md#private-tailnet-path
instead.

No `NEST_PROJECT_ID` is needed when you may run in one Project only; see
`nest projects current`. Prints 42 twice: once computed here, once on the HPC
Platform. Submits one small Slurm job; `.remote()` blocks until it finishes, and
a client timeout does not cancel it, so do not blindly rerun a call that timed
out.
"""

import nest


@nest.remote(cpu=1)
def compute(x):
    """
    Returns twice the input value.

    Args:
        x (`int`): Value to double.

    Returns:
        `int`: Twice `x`.
    """
    return x * 2


if __name__ == "__main__":
    print(compute.local(21))
    print(compute.remote(21))
