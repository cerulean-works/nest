"""A Platform's container program: Apptainer or SingularityCE (`CONTAINER_EXECUTABLE`, #485).

The setting is validated at startup and reaches every script that starts a container,
as the worker's fourteenth argument and the environment build's fourth. A Platform
that leaves it unset submits exactly what it did before; `ENV_BUILD_APPTAINER` still
overrides it for environment builds only.

The `FakeHpc` `singularity` shim follows SingularityCE 4.x as its documentation and
source at v4.6.0 describe it (docs.sylabs.io/guides/4.6: user guide "Environment and
Metadata", "Appendix", "OCI Runtime Support", "GPU Support"; and
`internal/pkg/util/env/clean.go`, `cmd/internal/cli/singularity.go`):
`--cleanenv`, `--env`, `--home`, `--pwd`, `--bind` and `--nv` mean what they mean for
Apptainer; host `SINGULARITYENV_*` variables still reach the container, `APPTAINER*`
ones are never read; `SINGULARITY_OCI` (or `oci mode` in singularity.conf) runs OCI
mode, where `SINGULARITY_NO_COMPAT` mounts the host home for a one-path `--home`, and
`--no-oci` (since 4.0) forces the native runtime. Apptainer reads its own prefixes
and, when unset, the legacy `SINGULARITY_*`/`SINGULARITYENV_*` ones
(apptainer.org/docs/user/latest/singularity_compatibility.html). These tests prove
the scripts' choices against that model; they make no claim about a real cluster.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import cast
from unittest import mock

import cloudpickle
import pytest
from fake_hpc import FakeHpc
from test_controller import controller_at_free_port

import nest
from nest.backends.slurm import (
    SlurmBackend,
    SlurmConfig,
    member_build_log,
    new_execution_id,
)
from nest.config import (
    ConfigError,
    JobShapePolicy,
    _apptainer_command,
    container_executable,
    load_controller_config,
)
from nest.errors import RemoteExecutionError, SlurmJobError, WorkerProtocolError

cloudpickle.register_pickle_by_value(sys.modules[__name__])

REPOSITORY = Path(__file__).resolve().parents[1]
WORKDIR = "/nest"
ENV_ID = "a" * 64

HOSTILE = [
    "",
    " singularity",
    "singularity ",
    "Singularity",
    "APPTAINER",
    "docker",
    "podman",
    "singularity-ce",
    "apptainer-1.3",
    "bin/singularity",
    "./singularity",
    "-singularity",
    "--version",
    "singularity;id",
    "singularity && id",
    "$(id)/singularity",
    "/opt/$(id)/singularity",
    "/opt/`id`/singularity",
    "/opt/${HOME}/singularity",
    "/opt/x y/singularity",
    "/opt/x\ty/singularity",
    "/opt/x\n/singularity",
    "/usr/bin/singularity\n",
    "/opt/'x'/singularity",
    '/opt/"x"/singularity',
    "/opt/x;id/singularity",
    "/opt/x|id/singularity",
    "/opt/x*/singularity",
    "/opt/x?/singularity",
    "/opt/~/singularity",
    "/opt/x\\y/singularity",
    "/opt/../bin/singularity",
    "/opt/./singularity",
    "//singularity",
    "/opt//singularity",
    "/opt/singularity/",
    "/usr/bin/docker",
    "/usr/bin/singularity.real",
    "/usr/bin/apptainerx",
    "/opt/é/singularity",
    "/" + "a/" * 64 + "singularity",
    "/" + "a" * 1100 + "/singularity",
    # Every component is short enough; only the 1024-character cap refuses it.
    "/" + ("a" * 250 + "/") * 5 + "singularity",
]

NON_ASCII = ["/xé/apptainer", "/aİ/apptainer", "/a\u212a/singularity", "/opt/é/singularity"]
"""Paths whose only fault is a letter outside ASCII: under a UTF-8 locale other than
C.UTF-8, a bash bracket range such as A-Z matches them."""


def _legacy(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "hpc",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": WORKDIR,
        **extra,
    }


def _platforms(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_PLATFORMS": "lab,hpc2",
        "NEST_DEFAULT_PLATFORM": "lab",
        "NEST_PLATFORM_LAB_LOGIN_NODES": "lab-login",
        "NEST_PLATFORM_LAB_ACCOUNT": "lab",
        "NEST_PLATFORM_LAB_WORKDIR": WORKDIR,
        "NEST_PLATFORM_HPC2_LOGIN_NODES": "hpc2-login",
        "NEST_PLATFORM_HPC2_ACCOUNT": "lab",
        "NEST_PLATFORM_HPC2_WORKDIR": WORKDIR,
        **extra,
    }


# Settings


def test_unset_runs_apptainer_as_before():
    profile = load_controller_config(_legacy()).provider
    assert profile is not None
    assert profile.container_executable == "apptainer"
    # ENV_BUILD_APPTAINER is unset, not "apptainer": builds follow CONTAINER_EXECUTABLE.
    assert profile.shape.env_build_apptainer is None


@pytest.mark.parametrize(
    "value",
    [
        "apptainer",
        "singularity",
        "/usr/bin/singularity",
        "/usr/local/bin/apptainer",
        "/opt/sw/singularityce-4.6.0_x86-64+gcc/bin/singularity",
        "/" + "a/" * 62 + "singularity",
    ],
)
def test_valid_values(value):
    assert container_executable(value)
    profile = load_controller_config(_legacy(NEST_SLURM_CONTAINER_EXECUTABLE=value)).provider
    assert profile is not None and profile.container_executable == value


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_values_are_refused_at_startup(value):
    assert not container_executable(value)
    if not value.strip():
        # An empty setting is unset, as for every other setting.
        return
    if container_executable(value.strip()):
        # The reader trims surrounding whitespace from every setting; what it keeps is valid.
        profile = load_controller_config(_legacy(NEST_SLURM_CONTAINER_EXECUTABLE=value)).provider
        assert profile is not None and profile.container_executable == value.strip()
        return
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_legacy(NEST_SLURM_CONTAINER_EXECUTABLE=value))
    assert "NEST_SLURM_CONTAINER_EXECUTABLE must be apptainer, singularity" in str(caught.value)
    with pytest.raises(ValueError, match="container executable"):
        SlurmConfig(ssh_host="hpc", account="acct", container_executable=value)


def test_each_platform_sets_its_own():
    config = load_controller_config(
        _platforms(NEST_PLATFORM_HPC2_CONTAINER_EXECUTABLE="/opt/sc/bin/singularity")
    )
    assert config.platforms["lab"].container_executable == "apptainer"
    assert config.platforms["hpc2"].container_executable == "/opt/sc/bin/singularity"
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_platforms(NEST_PLATFORM_HPC2_CONTAINER_EXECUTABLE="docker"))
    assert "NEST_PLATFORM_HPC2_CONTAINER_EXECUTABLE must be" in str(caught.value)
    summary = cast(dict[str, dict[str, object]], config.summary()["platforms"])
    assert summary["hpc2"]["container_executable"] == "/opt/sc/bin/singularity"


def test_the_config_file_sets_it():
    from nest.config_file import parse_file

    settings, problems = parse_file(
        {
            "platforms": [
                {"id": "lab", "container_executable": "singularity"},
                {"id": "hpc2", "container_executable": "/opt/sc/bin/apptainer"},
            ]
        }
    )
    assert problems == []
    assert settings["NEST_PLATFORM_LAB_CONTAINER_EXECUTABLE"][0] == "singularity"
    assert settings["NEST_PLATFORM_HPC2_CONTAINER_EXECUTABLE"][0] == "/opt/sc/bin/apptainer"


def test_no_caller_can_set_it():
    # The setting is the operator's alone: no RPC field or runtime setting names it.
    proto = (REPOSITORY / "src" / "nest" / "proto" / "execution.proto").read_text()
    assert "container" not in proto.lower()
    runtime = (REPOSITORY / "src" / "nest" / "runtime_settings.py").read_text()
    assert "CONTAINER_EXECUTABLE" not in runtime and "container_executable" not in runtime


# Submissions


def _backend(container="apptainer", shape=None, **config) -> SlurmBackend:
    return SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            partition="p",
            time="00:05:00",
            worker_workdir=WORKDIR,
            work_root=f"{WORKDIR}/jobs",
            shape=shape or JobShapePolicy(),
            container_executable=container,
            **config,
        )
    )


def _build_args(backend: SlurmBackend) -> list[str]:
    result = mock.Mock(returncode=0, stdout=b"12345\n", stderr=b"")
    with (
        mock.patch.object(backend, "_require_session"),
        mock.patch.object(backend.transport, "run", return_value=result) as run,
    ):
        backend.build_environment(f"{WORKDIR}/environments/{ENV_ID}")
    [call] = run.call_args_list
    return call.args[0].split(" && ")[-1].split()


@pytest.mark.parametrize(
    ("container", "env_build_apptainer", "expected"),
    [
        ("apptainer", None, "apptainer"),
        ("singularity", None, "singularity"),
        ("/opt/sc/bin/singularity", None, "/opt/sc/bin/singularity"),
        # ENV_BUILD_APPTAINER overrides it, for builds only.
        ("singularity", "apptainer", "apptainer"),
        ("singularity", "/opt/apptainer/bin/apptainer", "/opt/apptainer/bin/apptainer"),
        ("apptainer", "/opt/apptainer/bin/apptainer", "/opt/apptainer/bin/apptainer"),
    ],
)
def test_the_build_runs_env_build_apptainer_or_else_the_platforms_program(
    container, env_build_apptainer, expected
):
    shape = JobShapePolicy(env_build_apptainer=env_build_apptainer)
    backend = _backend(container, shape)
    assert backend.build_container_executable == expected
    assert _build_args(backend)[-5:] == [ENV_ID, WORKDIR, "copy", expected, "full"]


# Through the Controller and the batch scripts, on FakeHpc


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def project(tmp_path):
    directory = tmp_path / "project"
    directory.mkdir()
    (directory / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (directory / "uv.lock").write_text("version = 1\n")
    return directory


@pytest.fixture
def start(monkeypatch, hpc):
    with ExitStack() as stack:

        def run(**settings):
            merged = {**hpc.controller_settings(), **settings}
            _, stub, address = stack.enter_context(
                controller_at_free_port(**{k: v for k, v in merged.items() if v is not None})
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _sbatch(hpc, script):
    return [c for c in hpc.calls("sbatch") if c["script"].endswith(f"scripts/{script}")]


def _launches(hpc):
    return hpc.calls("apptainer") + hpc.calls("singularity")


def _execs(hpc, tool):
    return [c for c in hpc.calls(tool) if c["argv"][0] == "exec"]


def _answer():
    return 42


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("value", ["singularity", "absolute"])
def test_a_singularity_platform_runs_every_container_with_singularity(start, hpc, project, value):
    container = str(hpc.bin / "singularity") if value == "absolute" else "singularity"
    start(NEST_SLURM_CONTAINER_EXECUTABLE=container)

    @nest.remote(project=project)
    def where():
        import os

        return os.environ["HOME"], os.environ["UV_CACHE_DIR"]

    assert where.remote() == (str(hpc.base / "home"), str(hpc.base / "cache" / "uv"))
    [build] = _sbatch(hpc, "environment-smoke.sbatch")
    assert build["args"][3] == container
    [worker] = _sbatch(hpc, "worker.sbatch")
    assert len(worker["args"]) == 14 and worker["args"][13] == container
    # The bundle is the Controller's own, whatever the Platform's program.
    assert worker["args"][11] == hpc.bundle_id
    assert _execs(hpc, "apptainer") == []
    runs = _execs(hpc, "singularity")
    assert len(runs) >= 3  # The build, its check, and the call.
    for run in runs:
        assert run["argv"][:6] == [
            "exec",
            "--no-oci",
            "--cleanenv",
            "--home",
            str(hpc.base / "home"),
            "--pwd",
        ]
        assert run["clean"] and not run["nv"]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_env_build_apptainer_still_overrides_for_builds_only(start, hpc, project):
    start(
        NEST_SLURM_CONTAINER_EXECUTABLE="singularity",
        NEST_SLURM_ENV_BUILD_APPTAINER="apptainer",
    )

    @nest.remote(project=project)
    def f():
        return 1

    assert f.remote() == 1
    builds = _execs(hpc, "apptainer")
    calls = _execs(hpc, "singularity")
    assert builds and all("NEST_GPU_REQUESTED" not in c["env"] for c in builds)
    assert calls and all("NEST_GPU_REQUESTED" in c["env"] for c in calls)


def test_distributed_ranks_run_singularity_on_every_node(start, hpc):
    start(NEST_SLURM_CONTAINER_EXECUTABLE="singularity", NEST_SLURM_MEMORY_PER_GPU="1G")

    @nest.remote(gpu=2, nodes=2)
    def rank():
        import os

        return os.environ["WORLD_SIZE"]

    assert rank.remote() == "4"
    assert _execs(hpc, "apptainer") == []
    runs = _execs(hpc, "singularity")
    ranks = [r for r in runs if "NEST_DISTRIBUTED" in r["env"]]
    assert len(ranks) == 4 and all(r["nv"] and r["argv"][1] == "--no-oci" for r in ranks)
    # The interconnect probe ran in each node's container too.
    assert [r for r in runs if "nest.interconnect" in " ".join(r["argv"])]


@pytest.mark.parametrize("container", ["apptainer", "singularity"])
def test_a_cpu_only_platform_passes_no_gpu_option(start, hpc, container):
    start(
        NEST_SLURM_CONTAINER_EXECUTABLE=container,
        NEST_SLURM_PARTITION="compute",
        NEST_SLURM_GPU="none",
        NEST_SLURM_MEMORY_PER_CPU="1G",
    )

    @nest.remote()
    def one():
        return 1

    @nest.remote(nodes=2, cpu=2)
    def ranks():
        return 2

    assert one.remote() == 1
    assert ranks.remote() == 2
    runs = _execs(hpc, container)
    assert runs and _launches(hpc) == hpc.calls(container)
    for run in runs:
        assert "--nv" not in run["argv"] and not run["nv"]
        assert run["env"].get("CUDA_VISIBLE_DEVICES") == ""
    for job in _sbatch(hpc, "worker.sbatch"):
        assert not [f for f in job["flags"] if "gpu" in f or "gres" in f]


def test_two_platforms_with_different_programs_share_one_bundle(start, hpc):
    for container in ("apptainer", "singularity"):
        start(NEST_SLURM_CONTAINER_EXECUTABLE=container)

        @nest.remote()
        def f():
            return 1

        assert f.remote() == 1
    first, second = _sbatch(hpc, "worker.sbatch")
    assert first["args"][11] == second["args"][11] == hpc.bundle_id
    assert first["script"] == second["script"]
    # Only the setting's own argument differs.
    assert len(first["args"]) == 12 and second["args"][12:] == ["", "singularity"]


def test_a_legacy_checkout_without_the_argument_is_refused_before_anything_runs(start, hpc):
    hpc.use_legacy_checkout()
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(script.read_text().replace("# nest-worker-container-executable: 1\n", ""))
    start(NEST_SLURM_CONTAINER_EXECUTABLE="singularity")

    @nest.remote()
    def f():
        return 1

    with pytest.raises(WorkerProtocolError) as caught:
        f.remote()
    assert "CONTAINER_EXECUTABLE" in str(caught.value)
    assert "always runs apptainer" in str(caught.value)
    assert hpc.calls("sbatch") == []
    # With the default, the same old script still runs.
    start()
    assert f.remote() == 1


# The worker script, run directly as the Controller submits it


def _run_worker(hpc, *, container=None, func=_answer, extra_env=None):
    """Submits the legacy checkout's `worker.sbatch` with sbatch, as the Controller
    does, with `container` as its fourteenth argument (none when `None`). Returns the
    job's state, output, value and Slurm exit code."""
    execution_id = new_execution_id()
    job_dir = hpc.base / "jobs" / execution_id
    job_dir.mkdir(parents=True)
    (job_dir / "input.pkl").write_bytes(cloudpickle.dumps((func, (), {})))
    args = [execution_id, "", str(hpc.base), "", "INFO", "0"]
    if container is not None:
        args += [""] * 7 + [container]
    result = subprocess.run(
        ["sbatch", "--parsable", "project/scripts/worker.sbatch", *args],
        cwd=hpc.base,
        env={**os.environ, **hpc.controller_settings(), **(extra_env or {})},
        capture_output=True,
        text=True,
        check=True,
    )
    job_id = int(result.stdout.split(";")[0])
    output = job_dir / "output.pkl"
    value = cloudpickle.loads(output.read_bytes()) if output.is_file() else None
    exit_code = (hpc.state / f"job-{job_id}.exit").read_text()
    return hpc.job_state(job_id), hpc.job_output(job_id), value, exit_code


@pytest.mark.parametrize("value", [v for v in HOSTILE if v])
def test_the_worker_refuses_a_hostile_program_before_anything_runs(hpc, value):
    state, output, _, _ = _run_worker(hpc, container=value)
    assert state == "FAILED"
    assert "Invalid container executable" in output
    assert _launches(hpc) == []


@pytest.mark.parametrize("container", ["singularity", "/nonexistent/sc/bin/singularity"])
def _wide_locale():
    """A UTF-8 locale other than C.UTF-8 in which bash's `[A-Za-z]` matches a letter
    outside ASCII, as on a login node whose LANG sbatch passes on to the job."""
    names = subprocess.run(["locale", "-a"], capture_output=True, text=True, check=True)
    for name in names.stdout.split():
        if name.lower().replace("-", "").endswith(".utf8") and not name.startswith("C"):
            probe = subprocess.run(
                ["bash", "-c", '[[ "xé" =~ ^[A-Za-z]+$ ]]'],
                env={**os.environ, "LC_ALL": name},
                check=False,
            )
            if probe.returncode == 0:
                return name
    pytest.fail("needs a UTF-8 locale such as en_US.UTF-8, in which bash's [A-Za-z] matches é")


@pytest.mark.parametrize("value", NON_ASCII)
def test_the_worker_refuses_a_non_ascii_program_under_any_locale(hpc, value):
    assert not container_executable(value)
    state, output, _, _ = _run_worker(hpc, container=value, extra_env={"LC_ALL": _wide_locale()})
    assert state == "FAILED"
    assert "Invalid container executable" in output
    assert _launches(hpc) == []


@pytest.mark.parametrize("value", [*NON_ASCII, "/" + ("a" * 250 + "/") * 5 + "singularity"])
def test_the_runtime_smoke_script_applies_the_controller_rule(tmp_path, value):
    assert not container_executable(value)
    script = REPOSITORY / "scripts" / "apptainer-smoke.sbatch"
    result = subprocess.run(
        ["bash", str(script), "relative", str(tmp_path / "image.sif"), value],
        env={**os.environ, "LC_ALL": _wide_locale()},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Invalid container executable" in result.stdout


@pytest.mark.parametrize("container", ["singularity", "/nonexistent/sc/bin/singularity"])
def test_a_missing_program_names_itself_and_the_setting(hpc, container):
    if container == "singularity":
        (hpc.bin / "singularity").unlink()
    state, output, value, exit_code = _run_worker(hpc, container=container)
    assert (state, value, exit_code) == ("FAILED", None, "127:0")
    host = socket.gethostname()
    assert f"error: singularity not found on {host} (looked for '{container}')." in output
    assert "NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE" in output
    assert _launches(hpc) == []


def test_a_missing_apptainer_exits_127_like_a_missing_command(hpc):
    (hpc.bin / "apptainer").unlink()
    state, output, _, exit_code = _run_worker(hpc)
    # 127, as before: the Controller's WORKER_EXCLUDE hint reads it from accounting.
    assert (state, exit_code) == ("FAILED", "127:0")
    assert "error: apptainer not found on" in output


def test_a_singularity_link_to_apptainer_runs_without_no_oci(hpc):
    (hpc.state / "singularity-version.txt").write_text("apptainer version 1.4.5")
    state, _, value, _ = _run_worker(hpc, container="singularity")
    assert (state, value) == ("COMPLETED", 42)
    [run] = _execs(hpc, "singularity")
    assert "--no-oci" not in run["argv"]


@pytest.mark.parametrize(
    "version",
    ["singularity-ce version 3.11.5", "singularity version 3.8.7", "", "something else"],
)
def test_an_older_or_unknown_singularity_is_refused(hpc, version):
    (hpc.state / "singularity-version.txt").write_text(version)
    state, output, _, exit_code = _run_worker(hpc, container="singularity")
    assert (state, exit_code) == ("FAILED", "1:0")
    assert "is neither Apptainer nor SingularityCE 4 or later" in output
    assert _execs(hpc, "singularity") == []


def _seen():
    import os

    return {k: v for k, v in os.environ.items() if k.startswith("CANARY")}


HOST_CANARIES = {
    "CANARY_PLAIN": "host",
    "APPTAINERENV_CANARY_A": "apptainer-prefix",
    "SINGULARITYENV_CANARY_S": "singularity-prefix",
    "APPTAINERENV_CANARY_BOTH": "apptainer-value",
    "SINGULARITYENV_CANARY_BOTH": "singularity-value",
    "SINGULARITYENV_HOME": "/host-home",
}

APPTAINER_ONLY = [
    # A value SingularityCE would replace with the SINGULARITYENV_ one.
    {"APPTAINERENV_CANARY_BOTH": "apptainer-value", "SINGULARITYENV_CANARY_BOTH": "other"},
    # Variables SingularityCE would drop: a container variable, a bind, a restriction.
    {"APPTAINERENV_CANARY_A": "apptainer-prefix"},
    {"APPTAINER_BIND": "/srv/data:/data"},
    {"APPTAINER_BIND": "/srv/a:/a", "SINGULARITY_BIND": "/srv/b:/b"},
    {"APPTAINER_CONTAINALL": "true"},
    {"APPTAINER_NO_HOME": "true"},
]
"""Host settings Apptainer reads and SingularityCE does not: with any of them, the
SingularityCE container would differ from the Apptainer one."""


def test_apptainer_reads_both_prefixes_as_before(hpc):
    _, _, seen, _ = _run_worker(hpc, func=_seen, extra_env=HOST_CANARIES)
    # Under Apptainer: both prefixes, APPTAINERENV_ first; never an unprefixed one.
    assert seen == {
        "CANARY_A": "apptainer-prefix",
        "CANARY_S": "singularity-prefix",
        "CANARY_BOTH": "apptainer-value",
    }


@pytest.mark.parametrize("host", APPTAINER_ONLY)
def test_singularity_starts_no_container_while_an_apptainer_variable_is_set(hpc, host):
    state, output, value, exit_code = _run_worker(
        hpc, container="singularity", func=_seen, extra_env=host
    )
    assert (state, value, exit_code) == ("FAILED", None, "1:0")
    names = " ".join(sorted(k for k in host if k.startswith("APPTAINER")))
    assert f"would ignore the APPTAINER variables set for this job: {names}." in output
    # Names only: no value reaches the log.
    assert not any(v in output for v in host.values() if v != "true")
    assert _execs(hpc, "singularity") == []


@pytest.mark.parametrize("host", APPTAINER_ONLY)
def test_apptainer_through_a_singularity_link_still_reads_apptainer_variables(hpc, host):
    (hpc.state / "singularity-version.txt").write_text("apptainer version 1.4.5")
    state, _, _, _ = _run_worker(hpc, container="singularity", func=_seen, extra_env=host)
    assert state == "COMPLETED"


def test_without_apptainer_variables_both_programs_get_the_same_host_settings(hpc):
    host = {
        "CANARY_PLAIN": "host",
        "SINGULARITYENV_CANARY_S": "singularity-prefix",
        "SINGULARITYENV_HOME": "/host-home",
        "SINGULARITY_BIND": f"{hpc.base}/home:/data",
    }
    runs = {}
    for container in ("apptainer", "singularity"):
        state, _, seen, _ = _run_worker(hpc, container=container, func=_seen, extra_env=host)
        execs = _execs(hpc, container)
        assert state == "COMPLETED" and execs
        runs[container] = (seen, [(c["home"], c.get("host_binds")) for c in execs])
    assert runs["singularity"] == runs["apptainer"]
    seen, launches = runs["apptainer"]
    assert seen == {"CANARY_S": "singularity-prefix"}
    assert all(binds == [[f"{hpc.base}/home", "/data"]] for _, binds in launches)


def test_distributed_ranks_check_the_same_variables():
    script = (REPOSITORY / "scripts" / "worker.sbatch").read_text()
    shipped = [line for line in script.splitlines() if "$(declare -f container_program" in line]
    assert len(shipped) == 2
    assert all(" container_apptainer_variables " in line for line in shipped)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_distributed_call_under_singularity_with_an_apptainer_variable_runs_nothing(start, hpc):
    start(
        NEST_SLURM_CONTAINER_EXECUTABLE="singularity",
        NEST_SLURM_MEMORY_PER_GPU="1G",
        APPTAINER_BIND="/srv/data:/data",
    )

    @nest.remote(gpu=2, nodes=2)
    def rank():
        return 1

    with pytest.raises(SlurmJobError):
        rank.remote()
    assert _execs(hpc, "singularity") == []
    [worker] = _sbatch(hpc, "worker.sbatch")
    output = hpc.job_output(int(worker["job_id"]))
    assert "would ignore the APPTAINER variables set for this job: APPTAINER_BIND." in output


def test_host_variables_cannot_turn_singularity_into_oci_mode(hpc):
    # SINGULARITY_OCI with --no-oci is SingularityCE's own error: nothing runs, rather than
    # OCI mode, where SINGULARITY_NO_COMPAT would mount the host home.
    oci = {"SINGULARITY_OCI": "1", "SINGULARITY_NO_COMPAT": "1"}
    state, output, value, _ = _run_worker(hpc, container="singularity", func=_seen, extra_env=oci)
    assert state == "FAILED" and value is None
    assert "--oci and --no-oci cannot be used together" in output
    assert "OCI mode would mount the host home" not in output
    # NO_COMPAT alone changes nothing in the native runtime.
    state, _, value, _ = _run_worker(
        hpc, container="singularity", func=_seen, extra_env={"SINGULARITY_NO_COMPAT": "1"}
    )
    assert (state, value) == ("COMPLETED", {})


# The environment build script


def test_a_build_on_a_node_without_singularity_names_it_and_both_settings(tmp_path):
    import shutil

    workdir = tmp_path / "nest"
    workdir.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    hostname, bash = shutil.which("hostname"), shutil.which("bash")
    assert hostname is not None and bash is not None
    (tools / "hostname").symlink_to(hostname)
    script = REPOSITORY / "scripts" / "environment-smoke.sbatch"
    result = subprocess.run(
        [bash, str(script), ENV_ID, str(workdir), "copy", "/opt/sc/bin/singularity"],
        env={"PATH": str(tools)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 4
    host = socket.gethostname()
    first = result.stderr.splitlines()[0]
    assert (
        first == f"error: singularity not found on {host} (looked for '/opt/sc/bin/singularity')."
    )
    assert "NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE" in result.stderr
    assert "NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER" in result.stderr
    # Every one of those lines is the operator's: a Project member sees none of them.
    assert member_build_log(result.stderr) == (
        "Environment build failed; the runtime was not marked ready."
    )


@pytest.mark.parametrize(
    ("value", "wide"),
    [
        *((v, False) for v in ["apptainer;id", "$(id)", "/opt/../singularity", "-x"]),
        *((v, True) for v in [*NON_ASCII, "é", "apptainé"]),
    ],
)
def test_the_build_refuses_a_hostile_program_before_anything_runs(tmp_path, value, wide):
    assert not _apptainer_command(value)
    workdir = tmp_path / "nest"
    workdir.mkdir()
    script = REPOSITORY / "scripts" / "environment-smoke.sbatch"
    result = subprocess.run(
        ["bash", str(script), ENV_ID, str(workdir), "copy", value],
        env={**os.environ, "LC_ALL": _wide_locale()} if wide else None,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Invalid container executable" in result.stdout
    assert list(workdir.iterdir()) == []


@pytest.mark.parametrize("host", APPTAINER_ONLY)
def test_the_build_under_singularity_refuses_apptainer_variables(tmp_path, hpc, host):
    workdir = tmp_path / "nest"
    workdir.mkdir()
    script = REPOSITORY / "scripts" / "environment-smoke.sbatch"
    result = subprocess.run(
        ["bash", str(script), ENV_ID, str(workdir), "copy", "singularity"],
        env={**os.environ, **hpc.controller_settings(), **host},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "would ignore the APPTAINER variables set for this job" in result.stderr
    assert not any(v in result.stderr for v in host.values() if v != "true")
    assert list(workdir.iterdir()) == [] and _execs(hpc, "singularity") == []
    # The line names the node: it is the operator's, and a Project member sees none of it.
    assert member_build_log(result.stderr) == (
        "Environment build failed; the runtime was not marked ready."
    )


def test_the_build_refusal_of_an_unknown_singularity_is_the_operators(tmp_path, hpc):
    (hpc.state / "singularity-version.txt").write_text("singularity version 3.8.7")
    workdir = tmp_path / "nest"
    workdir.mkdir()
    script = REPOSITORY / "scripts" / "environment-smoke.sbatch"
    result = subprocess.run(
        ["bash", str(script), ENV_ID, str(workdir), "copy", "singularity"],
        env={**os.environ, **hpc.controller_settings()},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "is neither Apptainer nor SingularityCE 4 or later" in result.stderr
    assert member_build_log(result.stderr) == (
        "Environment build failed; the runtime was not marked ready."
    )


@pytest.mark.parametrize("host", APPTAINER_ONLY)
def test_the_runtime_smoke_script_refuses_apptainer_variables_under_singularity(
    tmp_path, hpc, host
):
    image = tmp_path / "image.sif"
    image.write_bytes(b"")
    script = REPOSITORY / "scripts" / "apptainer-smoke.sbatch"
    result = subprocess.run(
        ["bash", str(script), str(tmp_path), str(image), "singularity"],
        env={**os.environ, **hpc.controller_settings(), **host},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "would ignore the APPTAINER variables set here" in result.stderr
    assert _execs(hpc, "singularity") == []


def test_a_remote_error_still_reports_under_singularity(start, hpc):
    start(NEST_SLURM_CONTAINER_EXECUTABLE="singularity")

    @nest.remote()
    def fail():
        raise ValueError("bad shard")

    with pytest.raises(RemoteExecutionError) as caught:
        fail.remote()
    assert caught.value.remote_message == "bad shard"


def test_worker_protocol_error_is_the_refusal_type():
    backend = _backend("singularity")
    with (
        mock.patch.object(backend, "_worker_declares", return_value=False),
        pytest.raises(WorkerProtocolError, match="CONTAINER_EXECUTABLE"),
    ):
        backend.require_worker_features(distributed=False, source=False)
    with mock.patch.object(backend, "_worker_declares") as declares:
        _backend().require_worker_features(distributed=False, source=False)
        declares.assert_not_called()


# A real SingularityCE 4.x, when the environment provides one (CI's HPC runtime image
# workflow): `NEST_TEST_SINGULARITY_IMAGE` names a SIF of the runtime image and
# `NEST_TEST_WORKER_BUNDLE` a bundle from scripts/build-worker-bundle.sh, and
# `singularity` must be SingularityCE 4 or later. With
# `NEST_TEST_SINGULARITY_REQUIRED=1`, a missing one fails instead of skipping.


def _real_singularity() -> tuple[Path, Path]:
    import shutil

    image = os.environ.get("NEST_TEST_SINGULARITY_IMAGE")
    bundle = os.environ.get("NEST_TEST_WORKER_BUNDLE")
    program = shutil.which("singularity")
    version = ""
    if program:
        version = subprocess.run(
            [program, "--version"], capture_output=True, text=True, check=False
        ).stdout
    missing = []
    if not version.startswith("singularity-ce version 4."):
        missing.append(f"SingularityCE 4 on PATH (found {version.strip() or 'none'})")
    if not image or not Path(image).is_file():
        missing.append("NEST_TEST_SINGULARITY_IMAGE")
    if not bundle or not (Path(bundle) / "SHA256SUMS").is_file():
        missing.append("NEST_TEST_WORKER_BUNDLE")
    if missing:
        reason = "real SingularityCE test needs " + ", ".join(missing)
        if os.environ.get("NEST_TEST_SINGULARITY_REQUIRED") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return Path(str(image)), Path(str(bundle))


@pytest.fixture
def real_hpc(tmp_path):
    image, bundle = _real_singularity()
    hpc = FakeHpc(tmp_path / "cluster", nvidia_driver=False)
    # The real program, not the shim; the image the worker and the build run.
    (hpc.bin / "singularity").unlink()
    hpc.image.unlink()
    hpc.image.symlink_to(image)
    hpc.bundle = bundle
    return hpc


def _container_view(marker: str):
    import os
    import sys

    return {
        "home": os.environ.get("HOME"),
        "cwd": os.getcwd(),
        "python": sys.version.split()[0],
        "prefix": sys.prefix,
        "canaries": sorted(k for k in os.environ if k.startswith("CANARY")),
        "host_home_marker": os.path.exists(marker),
        "workspace": os.path.isdir("/workspace/jobs"),
    }


def test_real_singularity_runs_the_worker_and_the_build(request, monkeypatch, real_hpc, tmp_path):
    # The submitting account's own home, with a file the container must not see. Not
    # under /tmp, which both programs bind by default (`mount tmp`).
    host_home = Path.home()
    assert not str(host_home).startswith("/tmp")
    marker = host_home / f".nest-485-{new_execution_id()}"
    marker.write_text("operator")
    request.addfinalizer(lambda: marker.unlink(missing_ok=True))
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\ndependencies = []\n'
    )
    subprocess.run(["uv", "lock", "--offline"], cwd=project, check=True, capture_output=True)
    settings = {
        **real_hpc.controller_settings(),
        "NEST_WORKER_BUNDLE": str(real_hpc.bundle),
        "NEST_SLURM_CONTAINER_EXECUTABLE": "singularity",
        "HOME": str(host_home),
        "CANARY_PLAIN": "1",
        "SINGULARITYENV_CANARY_S": "1",
    }
    with controller_at_free_port(**settings) as (_, _, address):
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
        with pytest.warns(DeprecationWarning):
            view = nest.remote(project=project)(_container_view).remote(str(marker))
    assert view["home"] == str(real_hpc.base / "home")
    assert view["cwd"] == "/workspace"
    assert view["workspace"]
    assert view["python"].startswith("3.14.")
    # It ran in the environment the real build made, under the real program.
    assert "/workspace/environments/" in view["prefix"]
    # --cleanenv: only SINGULARITYENV_ variables pass, as they do under Apptainer
    # without APPTAINERENV_ ones; the host home is not mounted.
    assert view["canaries"] == ["CANARY_S"]
    assert not view["host_home_marker"]
    assert real_hpc.calls("apptainer") == []


def _real_worker(real_hpc, host):
    """Runs this checkout's worker script directly under the real SingularityCE, with
    `host` in the job's environment. Returns the job's state, output and directory."""
    execution_id = new_execution_id()
    job_dir = real_hpc.base / "jobs" / execution_id
    job_dir.mkdir(parents=True)
    (job_dir / "input.pkl").write_bytes(cloudpickle.dumps((_answer, (), {})))
    args = [execution_id, "", str(real_hpc.base), "", "INFO", "0", *[""] * 7, "singularity"]
    result = subprocess.run(
        ["sbatch", "--parsable", "project/scripts/worker.sbatch", *args],
        cwd=real_hpc.base,
        env={**os.environ, **real_hpc.controller_settings(), **host},
        capture_output=True,
        text=True,
        check=True,
    )
    job_id = int(result.stdout.split(";")[0])
    return real_hpc.job_state(job_id), real_hpc.job_output(job_id), job_dir


def test_real_singularity_refuses_oci_mode_from_the_host(real_hpc):
    host = {"SINGULARITY_OCI": "1", "SINGULARITY_NO_COMPAT": "1"}
    state, output, job_dir = _real_worker(real_hpc, host)
    assert state == "FAILED"
    assert "--oci and --no-oci" in output
    assert not (job_dir / "output.pkl").exists()


def test_real_singularity_starts_nothing_while_an_apptainer_variable_is_set(real_hpc):
    state, output, job_dir = _real_worker(real_hpc, {"APPTAINER_BIND": "/srv:/srv"})
    assert state == "FAILED"
    assert "would ignore the APPTAINER variables set for this job: APPTAINER_BIND." in output
    assert not (job_dir / "output.pkl").exists()
