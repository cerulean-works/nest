"""Runs `nest.controller` as `__main__` with the FakeHpc SSH timeout guard.

Tests that give the Controller a 1-second SSH timeout start it through this file so
the timeout of each fake SSH command starts only once the command is ready.
"""

import os
import runpy
from pathlib import Path

from fake_hpc import timeout_from_ssh_ready

with timeout_from_ssh_ready(Path(os.environ["FAKE_HPC_STATE"])):
    runpy.run_module("nest.controller", run_name="__main__", alter_sys=True)
