"""The worker bundle: built by the Controller, staged on the fake login node, pinned by jobs.

Every test runs the real `SlurmBackend` and `scripts/worker.sbatch` against `FakeHpc`,
whose work directory has no Nest checkout.
"""

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from unittest import mock

import cloudpickle
import pytest
from fake_hpc import REPOSITORY, FakeHpc
from test_controller import controller_at_free_port, controller_environment

from nest import worker_bundle
from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.errors import RemoteCommandError, WorkerBundleError


@pytest.fixture
def hpc(tmp_path, monkeypatch):
    hpc = FakeHpc(tmp_path / "cluster")
    for name, value in hpc.controller_settings().items():
        if name.startswith(("PATH", "FAKE_")):
            monkeypatch.setenv(name, value)
    return hpc


def _version(tmp_path: Path, name: str) -> worker_bundle.WorkerBundle:
    """A bundle that differs from the checkout's only by a comment: another release."""
    root = tmp_path / f"source-{name}"
    shutil.copytree(REPOSITORY / "scripts", root / "scripts")
    for item in ("src", "pyproject.toml", "uv.lock"):
        (root / item).symlink_to(REPOSITORY / item)
    with open(root / "scripts" / "worker.sbatch", "a") as script:
        script.write(f"# test release {name}\n")
    return worker_bundle.build(root)


def _backend(hpc: FakeHpc, bundle: worker_bundle.WorkerBundle | None = None) -> SlurmBackend:
    """A fresh Controller process's backend: nothing staged yet."""
    return SlurmBackend(
        SlurmConfig(
            ssh_host=FakeHpc.host,
            account="test-account",
            work_root=f"{hpc.base}/jobs",
            worker_workdir=str(hpc.base),
            result_timeout=60,
            poll_interval=0.05,
        ),
        bundle=bundle or hpc.bundle(),
    )


def _call(backend: SlurmBackend, func, *args):
    """Runs `func(*args)` as a worker job and returns its value."""
    payload = cloudpickle.dumps((func, args, {}))
    job_id, job_dir = backend.submit_payload(payload, gpu=0)
    return cloudpickle.loads(backend.wait_result(job_id, job_dir))


def _released(hpc: FakeHpc) -> list[str]:
    releases = hpc.base / "releases"
    return (
        sorted(p.name for p in releases.iterdir() if not p.name.startswith("."))
        if releases.exists()
        else []
    )


def _staging(hpc: FakeHpc) -> list[Path]:
    return sorted((hpc.base / "releases").glob(".staging-*"))


def _uploads(hpc: FakeHpc) -> list[dict]:
    return [
        c
        for c in hpc.calls("ssh")
        if "nest-bundle" in c["argv"][-1] and c["argv"][-1].endswith(" stage")
    ]


def _writable(path: Path) -> None:
    for item in (path, *path.rglob("*")):
        if not item.is_symlink():
            item.chmod(item.stat().st_mode | 0o200)


# The worker cannot import this test module: send its functions by value.
cloudpickle.register_pickle_by_value(sys.modules[__name__])


def _double(x):
    return 2 * x


def _bundle_path():
    import nest

    return nest.__file__


# Building ------------------------------------------------------------------------


def test_the_bundle_is_reproducible_and_covers_exactly_the_worker_files(tmp_path):
    bundle = worker_bundle.build(REPOSITORY)
    again = worker_bundle.build(REPOSITORY)
    assert bundle.bundle_id == again.bundle_id
    assert bundle.archive() == again.archive()
    assert bundle.bundle_id == hashlib.sha256(bundle.manifest).hexdigest()

    names = [name for name, _ in bundle.files]
    assert names == sorted(names)
    assert {"scripts/worker.sbatch", "scripts/environment-smoke.sbatch"} <= set(names)
    assert {"pyproject.toml", "uv.lock", "src/nest/worker.py", "src/nest/user_runner.py"} <= set(
        names
    )
    # Only what a job needs: no Console assets, byte code or other scripts.
    assert not [n for n in names if "console_assets" in n or "__pycache__" in n]
    assert not [n for n in names if n.startswith("scripts/") and n not in worker_bundle.SCRIPTS]
    # The manifest lists every other file with its hash, in sha256sum's format.
    lines = bundle.manifest.decode().splitlines()
    assert lines == [f"{hashlib.sha256(c).hexdigest()}  {n}" for n, c in bundle.files]

    # The archive holds the manifest and the files, owned by root, nothing writable
    # by others, scripts executable.
    with tarfile.open(fileobj=io.BytesIO(bundle.archive())) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert members[worker_bundle.MANIFEST].isfile()
    for member in members.values():
        assert (member.uid, member.gid, member.mtime) == (0, 0, 0)
        assert not member.mode & 0o022
    assert members["scripts/worker.sbatch"].mode == 0o755
    assert members["src/nest/worker.py"].mode == 0o644

    # Any change to any file is another bundle.
    assert _version(tmp_path, "b").bundle_id != bundle.bundle_id


def test_a_missing_source_names_the_setting(tmp_path, monkeypatch):
    with pytest.raises(worker_bundle.WorkerBundleSourceError) as caught:
        worker_bundle.build(tmp_path)
    assert worker_bundle.SOURCE_VARIABLE in str(caught.value)
    monkeypatch.setenv(worker_bundle.SOURCE_VARIABLE, str(tmp_path))
    assert worker_bundle.default_source() == tmp_path
    monkeypatch.delenv(worker_bundle.SOURCE_VARIABLE)
    # Tests run from a checkout, which has the files.
    assert worker_bundle.default_source() == REPOSITORY


def test_the_controller_image_carries_the_bundle_files():
    dockerfile = (REPOSITORY / "Dockerfile").read_text()
    target = worker_bundle.IMAGE_SOURCE
    for path in worker_bundle.SCRIPTS:
        assert path in dockerfile.replace(f" \\\n    {target}/scripts/", "")
    assert f"COPY pyproject.toml uv.lock {target}/" in dockerfile
    assert f"COPY {worker_bundle.PACKAGE}/ {target}/{worker_bundle.PACKAGE}/" in dockerfile
    included = (REPOSITORY / ".dockerignore").read_text().splitlines()
    for path in worker_bundle.SCRIPTS:
        assert f"!{path}" in included


# Staging -------------------------------------------------------------------------


def test_first_deploy_stages_the_bundle_and_jobs_run_from_it(hpc):
    backend = _backend(hpc)
    bundle = backend.worker_bundle
    assert not (hpc.base / "project").exists()

    assert backend.ensure_worker_bundle() == "staged"
    assert _released(hpc) == [bundle.bundle_id]
    assert _staging(hpc) == []
    staged = hpc.base / "releases" / bundle.bundle_id
    assert (staged / worker_bundle.MANIFEST).read_bytes() == bundle.manifest
    for name, content in bundle.files:
        assert (staged / name).read_bytes() == content
    # Read-only for everyone, the owner included.
    assert not [p for p in (staged, *staged.rglob("*")) if p.stat().st_mode & 0o222]
    # This process checks once; another Controller finds it present.
    assert backend.ensure_worker_bundle() == "cached"
    assert _backend(hpc).ensure_worker_bundle() == "present"
    assert len(_uploads(hpc)) == 1

    assert _call(backend, _double, 21) == 42
    # The job ran the bundle's script, and Nest from the bundle.
    [job] = hpc.calls("sbatch")
    assert job["script"] == f"releases/{bundle.bundle_id}/scripts/worker.sbatch"
    assert job["args"][-1] == bundle.bundle_id
    assert _call(backend, _bundle_path) == str(staged / "src" / "nest" / "__init__.py")
    assert "Worker bundle: [" + bundle.bundle_id + "]" in hpc.job_output(job["job_id"])
    # Nothing was written into the bundle; byte code went to the deployment's cache.
    assert not list(staged.rglob("__pycache__"))
    assert (hpc.base / "worker-envs" / f"{bundle.bundle_id}-{os.uname().machine}").is_dir()
    assert not (hpc.base / "project").exists()


def test_redeploy_stages_a_second_bundle_while_a_queued_job_keeps_the_first(hpc, tmp_path):
    old, new = _backend(hpc), _backend(hpc, _version(tmp_path, "2"))
    old.ensure_worker_bundle()
    hpc.hold_jobs("PENDING", "Priority")
    job_id, job_dir = old.submit_payload(cloudpickle.dumps((_bundle_path, (), {})), gpu=0)

    # The new Controller stages its bundle beside the old one; no lockstep.
    assert new.ensure_worker_bundle() == "staged"
    ids = {old.worker_bundle.bundle_id, new.worker_bundle.bundle_id}
    assert set(_released(hpc)) == ids
    # Collection keeps the old bundle while its job is queued, even with no rollback slot.
    assert new.collect_worker_bundles(keep=0) == [
        f"keep {new.worker_bundle.bundle_id} current",
        f"keep {old.worker_bundle.bundle_id} queued",
    ]

    # The queued job starts after the rollout and runs the code it was submitted with.
    assert hpc.release_job(job_id) == "COMPLETED"
    value = cloudpickle.loads(Path(job_dir, "output.pkl").read_bytes())
    assert value == str(
        hpc.base / "releases" / old.worker_bundle.bundle_id / "src/nest/__init__.py"
    )

    # Once it is done, nothing references the old bundle any more.
    assert new.collect_worker_bundles(keep=0) == [
        f"keep {new.worker_bundle.bundle_id} current",
        f"removed {old.worker_bundle.bundle_id}",
    ]
    assert _released(hpc) == [new.worker_bundle.bundle_id]


def test_rollback_to_the_previous_controller_uses_its_bundle(hpc, tmp_path):
    first, second = hpc.bundle(), _version(tmp_path, "2")
    assert _call(_backend(hpc, first), _double, 1) == 2
    assert _call(_backend(hpc, second), _double, 2) == 4
    uploads = len(_uploads(hpc))

    # The earlier Controller again: its bundle is still there, kept for rollback.
    rolled_back = _backend(hpc, first)
    assert set(rolled_back.collect_worker_bundles()) == {
        f"keep {first.bundle_id} current",
        f"keep {second.bundle_id} recent",
    }
    assert _call(rolled_back, _double, 3) == 6
    assert len(_uploads(hpc)) == uploads
    scripts = [c["script"] for c in hpc.calls("sbatch")]
    assert scripts == [
        f"releases/{first.bundle_id}/scripts/worker.sbatch",
        f"releases/{second.bundle_id}/scripts/worker.sbatch",
        f"releases/{first.bundle_id}/scripts/worker.sbatch",
    ]


def test_an_interrupted_upload_is_never_used_and_is_cleaned_up(hpc):
    backend = _backend(hpc)
    archive = backend.worker_bundle.archive()
    with (
        mock.patch.object(
            worker_bundle.WorkerBundle, "archive", lambda self: archive[: len(archive) // 2]
        ),
        pytest.raises(RemoteCommandError),
    ):
        backend.submit_payload(cloudpickle.dumps((_double, (1,), {})), gpu=0)
    # The partial upload stays in a staging directory, never under its ID, and
    # nothing of the call was uploaded or submitted.
    assert _released(hpc) == []
    assert len(_staging(hpc)) == 1
    assert hpc.calls("sbatch") == []
    assert not any((hpc.base / "jobs").iterdir())

    # The next attempt removes it and stages the bundle.
    assert _call(backend, _double, 4) == 8
    assert _staging(hpc) == []
    assert _released(hpc) == [backend.worker_bundle.bundle_id]


def test_a_corrupt_upload_is_discarded(hpc, tmp_path):
    backend = _backend(hpc)
    other = _version(tmp_path, "other").archive()
    with (
        mock.patch.object(worker_bundle.WorkerBundle, "archive", lambda self: other),
        pytest.raises(WorkerBundleError) as caught,
    ):
        backend.ensure_worker_bundle()
    assert "did not match its manifest and was discarded" in str(caught.value)
    assert _released(hpc) == []
    assert _staging(hpc) == []


@pytest.mark.parametrize("change", ["edit", "add", "remove", "symlink", "group-writable"])
def test_a_bundle_that_does_not_match_its_manifest_is_refused(hpc, change):
    first = _backend(hpc)
    first.ensure_worker_bundle()
    staged = hpc.base / "releases" / first.worker_bundle.bundle_id
    _writable(staged)
    target = staged / "src" / "nest" / "worker.py"
    if change == "edit":
        target.write_text(target.read_text() + "\n# changed\n")
    elif change == "add":
        (staged / "src" / "sitecustomize.py").write_text("print('injected')\n")
    elif change == "remove":
        target.unlink()
    elif change == "symlink":
        target.unlink()
        target.symlink_to(REPOSITORY / "src" / "nest" / "worker.py")
    # Only the owner may write; group-writable is refused, and the others are
    # writable here only so the change could be made.
    staged.chmod(0o775 if change == "group-writable" else 0o755)

    # A Controller refuses it before anything of a call is uploaded or submitted.
    backend = _backend(hpc)
    assert backend.check_worker_bundle() == "mismatch"
    with pytest.raises(WorkerBundleError) as caught:
        backend.submit_payload(cloudpickle.dumps((_double, (1,), {})), gpu=0)
    assert "does not match its manifest" in str(caught.value)
    assert f"mv {staged} {staged}.rejected" in str(caught.value)
    assert caught.value.code().name == "FAILED_PRECONDITION"
    assert hpc.calls("sbatch") == []

    # A job already queued for it checks it too, and does not run the function.
    first._bundle_state.staged = first.worker_bundle.bundle_id
    payload = cloudpickle.dumps((_double, (1,), {}))
    job_id, job_dir = first.submit_payload(payload, gpu=0)
    assert hpc.job_state(job_id) == "FAILED"
    assert "does not match its manifest" in hpc.job_output(job_id)
    assert not Path(job_dir, "output.pkl").exists()

    # Moved aside as the message says, the Controller stages it again.
    staged.rename(f"{staged}.rejected")
    assert _call(_backend(hpc), _double, 5) == 10


@pytest.mark.parametrize("directory", ["", "releases"])
def test_a_world_writable_work_directory_is_refused(hpc, directory):
    backend = _backend(hpc)
    backend.ensure_worker_bundle()
    target = hpc.base / directory
    target.chmod(target.stat().st_mode | 0o002)

    with pytest.raises(WorkerBundleError) as caught:
        _backend(hpc).ensure_worker_bundle()
    assert "writable by every user" in str(caught.value)
    # A job checks it too, before the function runs.
    job_id, job_dir = backend.submit_payload(cloudpickle.dumps((_double, (1,), {})), gpu=0)
    assert hpc.job_state(job_id) == "FAILED"
    assert "writable by every user; the function did not run" in hpc.job_output(job_id)
    assert not Path(job_dir, "output.pkl").exists()

    target.chmod(target.stat().st_mode & ~0o002)
    assert _call(_backend(hpc), _double, 3) == 6


def test_concurrent_controllers_stage_one_bundle(hpc):
    backends = [_backend(hpc) for _ in range(4)]
    barrier = threading.Barrier(len(backends))
    results: list[str] = []

    def stage(backend):
        barrier.wait()
        results.append(backend.ensure_worker_bundle())

    threads = [threading.Thread(target=stage, args=(b,)) for b in backends]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(results) == ["present", "present", "present", "staged"]
    assert _released(hpc) == [backends[0].worker_bundle.bundle_id]
    assert _staging(hpc) == []


def test_a_bundle_removed_after_staging_is_staged_again_before_sbatch(hpc):
    backend = _backend(hpc)
    assert _call(backend, _double, 1) == 2
    staged = hpc.base / "releases" / backend.worker_bundle.bundle_id
    _writable(staged)
    shutil.rmtree(staged)

    # This process staged it earlier; sbatch refuses to run without it, and the
    # backend stages it again and submits once.
    assert _call(backend, _double, 2) == 4
    assert len(hpc.calls("sbatch")) == 2
    assert _released(hpc) == [backend.worker_bundle.bundle_id]


def test_a_new_bundle_does_not_rebuild_user_environments(hpc, tmp_path):
    pyproject, lock = b"[project]\nname = 'demo'\nversion = '0'\n", b"version = 1\n"
    first = _backend(hpc)
    env_dir = first.prepare_environment_bytes(pyproject_toml=pyproject, uv_lock=lock)
    builds = [c for c in hpc.calls("sbatch") if c["script"].endswith("/environment-smoke.sbatch")]
    assert [c["script"] for c in builds] == [
        f"releases/{first.worker_bundle.bundle_id}/scripts/environment-smoke.sbatch"
    ]

    second = _backend(hpc, _version(tmp_path, "2"))
    assert second.prepare_environment_bytes(pyproject_toml=pyproject, uv_lock=lock) == env_dir
    assert second.environment_ready(env_dir)
    assert (
        len([c for c in hpc.calls("sbatch") if c["script"].endswith("/environment-smoke.sbatch")])
        == 1
    )


# Collection ----------------------------------------------------------------------


def test_collection_keeps_the_current_recent_and_queued_bundles(hpc, tmp_path):
    bundles = [hpc.bundle(), *(_version(tmp_path, str(n)) for n in range(2, 6))]
    for bundle in bundles:
        _backend(hpc, bundle).ensure_worker_bundle()
    oldest, second, third, fourth, current = (b.bundle_id for b in bundles)
    # The oldest bundle's job is still queued; the second has a worker environment.
    hpc.hold_jobs("PENDING")
    _backend(hpc, bundles[0]).submit_payload(cloudpickle.dumps((_double, (1,), {})), gpu=0)
    (hpc.base / "worker-envs" / f"{second}-x86_64" / "bin").mkdir(parents=True)
    # Last used in this order, the current one most recently.
    for age, bundle_id in enumerate((current, fourth, third, second, oldest)):
        stamp = time.time() - 3600 * age
        os.utime(hpc.base / "releases" / bundle_id, (stamp, stamp))

    report = _backend(hpc, bundles[-1]).collect_worker_bundles(keep=1)
    assert report == [
        f"keep {current} current",
        f"keep {fourth} recent",
        f"removed {third}",
        f"removed {second}",
        f"keep {oldest} queued",
    ]
    assert set(_released(hpc)) == {current, fourth, oldest}
    assert not (hpc.base / "worker-envs" / f"{second}-x86_64").exists()


def test_collection_removes_nothing_when_the_queue_is_unknown(hpc, tmp_path):
    bundles = [hpc.bundle(), _version(tmp_path, "2"), _version(tmp_path, "3")]
    for bundle in bundles:
        _backend(hpc, bundle).ensure_worker_bundle()
    hpc.fail_squeue_listing()
    assert _backend(hpc, bundles[-1]).collect_worker_bundles(keep=0) == [
        "squeue failed; nothing removed"
    ]
    assert len(_released(hpc)) == 3


# The Controller --------------------------------------------------------------------


def test_the_controller_stages_its_bundle_at_startup(hpc):
    bundle = hpc.bundle()
    with controller_at_free_port(**hpc.controller_settings()):
        deadline = time.monotonic() + 30
        while _released(hpc) != [bundle.bundle_id] and time.monotonic() < deadline:
            time.sleep(0.1)
    assert _released(hpc) == [bundle.bundle_id]
    assert not (hpc.base / "project").exists()


def test_the_status_command_reports_and_stages_the_bundle(hpc):
    env = controller_environment(**hpc.controller_settings())

    def run(action):
        return subprocess.run(
            [sys.executable, "-m", "nest.worker_bundle", action],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    bundle = hpc.bundle()
    missing = run("status")
    assert missing.returncode == 1, missing.stdout + missing.stderr
    assert f"bundle: {bundle.bundle_id}" in missing.stdout
    assert "state: missing" in missing.stdout
    staged = run("stage")
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert "state: staged" in staged.stdout
    assert f"collected: keep {bundle.bundle_id} current" in staged.stdout
    present = run("status")
    assert (present.returncode, "state: present" in present.stdout) == (0, True)
