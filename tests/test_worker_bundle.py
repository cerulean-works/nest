"""The worker bundle a Controller delivers to its Platforms (#239).

Unit tests seal and verify bundles; fake-HPC tests stage them over the Controller's
SSH and run jobs from them, including every acceptance case of the issue: the first
deploy, a redeploy while a job of the old bundle is queued, an interrupted upload, a
checksum mismatch, concurrent Controllers, garbage collection and a rollback.
"""

import fcntl
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import cast

import cloudpickle
import grpc
import pytest
from fake_hpc import REPOSITORY, FakeHpc, build_worker_bundle
from test_config import PRIVATE_KEY
from test_controller import controller_at_free_port

import nest
from nest import worker_bundle
from nest.backends import slurm
from nest.backends.slurm import _BUNDLE_VERIFY, SlurmBackend, SlurmConfig
from nest.config import ConfigError, load_controller_config
from nest.errors import (
    ERROR_KIND_METADATA,
    InfrastructureError,
    SSHError,
    SSHTimeoutError,
    SubmissionUnknownError,
    WorkerBundleError,
)
from nest.worker_bundle import KEEP_PREVIOUS, BundleError, WorkerBundle, seal

# Sealing and verifying


def _sealed(tmp_path: Path, name: str = "bundle", marker: str | None = None) -> WorkerBundle:
    return WorkerBundle.load(build_worker_bundle(tmp_path / name, marker=marker))


def test_a_sealed_bundle_lists_every_file_and_its_id_covers_them(tmp_path):
    bundle = _sealed(tmp_path)
    assert worker_bundle.is_bundle_id(bundle.bundle_id)
    assert "scripts/worker.sbatch" in bundle.files
    assert "site/nest/worker.py" in bundle.files
    assert {"bundle.json", "platform"} <= set(bundle.files)
    assert "SHA256SUMS" not in bundle.files
    assert bundle.script("worker.sbatch") == f"releases/{bundle.bundle_id}/scripts/worker.sbatch"
    # Another file, another ID.
    assert _sealed(tmp_path, "other", marker="v2").bundle_id != bundle.bundle_id


@pytest.mark.parametrize(
    "tamper",
    [
        lambda root: (root / "site" / "nest" / "worker.py").write_text("print('changed')\n"),
        lambda root: (root / "site" / "extra.py").write_text(""),
        lambda root: (root / "scripts" / "worker.sbatch").unlink(),
        lambda root: (root / "site" / "link.py").symlink_to(root / "site" / "nest" / "worker.py"),
        lambda root: (root / "SHA256SUMS").write_text("0" * 64 + "  site/nest/worker.py\n"),
    ],
    ids=["changed", "unlisted", "missing", "symlink", "sums"],
)
def test_a_changed_bundle_does_not_load(tmp_path, tamper):
    root = build_worker_bundle(tmp_path / "bundle")
    tamper(root)
    with pytest.raises(BundleError):
        WorkerBundle.load(root)


def test_sealing_refuses_paths_that_need_quoting(tmp_path):
    root = tmp_path / "bundle"
    (root / "scripts").mkdir(parents=True)
    (root / "site").mkdir()
    (root / "site" / "a b.py").write_text("")
    with pytest.raises(BundleError, match="needs quoting"):
        seal(root, machine="x86_64", python="cpython-314")
    with pytest.raises(BundleError, match="platform"):
        seal(root, machine="x86 64", python="cpython-314")


def test_script_digests_come_from_the_sealed_sums(tmp_path):
    bundle = _sealed(tmp_path)
    sums = (bundle.path / "SHA256SUMS").read_text()
    digest = bundle.file_sha256("scripts/worker.sbatch")
    assert f"{digest}  scripts/worker.sbatch\n" in sums
    # A later change to the Controller's copy does not change what is expected.
    (bundle.path / "scripts" / "worker.sbatch").write_text("changed\n")
    assert bundle.file_sha256("scripts/worker.sbatch") == digest
    with pytest.raises(ValueError):
        bundle.file_sha256("scripts/missing.sbatch")


def test_the_archive_is_reproducible(tmp_path):
    bundle = _sealed(tmp_path)
    assert bundle.archive() == bundle.archive()


def test_the_cli_seals_and_verifies(tmp_path, capsys):
    root = build_worker_bundle(tmp_path / "bundle")
    bundle_id = WorkerBundle.load(root).bundle_id
    assert worker_bundle.main(["verify", str(root)]) == 0
    assert capsys.readouterr().out.strip() == bundle_id
    (root / "site" / "nest" / "worker.py").write_text("")
    assert worker_bundle.main(["verify", str(root)]) == 1


def test_the_worker_script_verifies_bundles_like_the_controller():
    """worker.sbatch repeats the Controller's verification function verbatim."""
    function = _BUNDLE_VERIFY.strip()
    script = (REPOSITORY / "scripts" / "worker.sbatch").read_text()
    assert function in script


def test_the_build_script_needs_an_output_directory():
    script = REPOSITORY / "scripts" / "build-worker-bundle.sh"
    assert os.access(script, os.X_OK)
    result = subprocess.run(["bash", str(script)], check=False, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Usage" in result.stderr


def test_the_setting_must_name_a_directory(tmp_path):
    with pytest.raises(ConfigError, match="NEST_WORKER_BUNDLE"):
        load_controller_config({"NEST_WORKER_BUNDLE": str(tmp_path / "missing")})
    config = load_controller_config({"NEST_WORKER_BUNDLE": str(tmp_path)})
    assert config.worker_bundle == str(tmp_path)
    assert load_controller_config({}).worker_bundle is None


# Staging over SSH


@pytest.fixture
def hpc(tmp_path, monkeypatch):
    # Hung uploads in these tests give up quickly, and may be retried at once.
    monkeypatch.setattr(slurm, "BUNDLE_UPLOAD_TIMEOUT", 5)
    monkeypatch.setattr(slurm, "BUNDLE_RETRY_AFTER", 0)
    hpc = FakeHpc(tmp_path / "cluster", project_checkout=False)
    for key, value in hpc.controller_settings().items():
        if not key.startswith("NEST_"):
            monkeypatch.setenv(key, value)
    return hpc


def _backend(hpc: FakeHpc, bundle: WorkerBundle | None, workdir: Path | None = None):
    workdir = workdir or hpc.base
    return SlurmBackend(
        SlurmConfig(
            ssh_host=hpc.host,
            account="test-account",
            work_root=str(workdir / "jobs"),
            worker_workdir=str(workdir),
            poll_interval=0.05,
            ssh_timeout=5,
            worker_bundle=bundle,
        )
    )


def _payload(value="ok"):
    return cloudpickle.dumps((lambda: value, (), {}))


def _run(backend: SlurmBackend, hpc: FakeHpc) -> int:
    """Submits a call, which runs to its end on the fake cluster; returns its job ID."""
    job_id, job_dir = backend.submit_payload(_payload(), gpu=0)
    backend.wait_result(job_id, job_dir, timeout=30, poll_interval=0.05)
    return job_id


def _uploads(hpc: FakeHpc) -> list[dict]:
    return [c for c in hpc.calls("ssh") if "tar -xzf" in c["argv"][-1]]


def _staged(hpc: FakeHpc) -> list[str]:
    releases = hpc.base / "releases"
    return sorted(p.name for p in releases.iterdir() if not p.name.startswith("."))


def test_the_first_submission_stages_the_bundle_and_the_job_runs_from_it(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    backend = _backend(hpc, bundle)
    assert backend.bundle_status().state == "absent"

    job_id = _run(backend, hpc)

    staged = hpc.base / "releases" / bundle.bundle_id
    assert WorkerBundle.load(staged).bundle_id == bundle.bundle_id
    assert backend.bundle_status().state == "staged"
    assert not (hpc.base / "project").exists()
    # Read-only files, nothing world-writable, no leftover upload.
    assert all((staged / name).stat().st_mode & 0o222 == 0 for name in bundle.files)
    assert not any(p.stat().st_mode & 0o002 for p in staged.rglob("*"))
    assert [p.name for p in (hpc.base / "releases").glob(".incoming-*")] == []
    # The job ran the bundle's script and code, and nothing needed uv or PyPI.
    [job] = hpc.calls("sbatch")
    assert job["script"] == f"{staged}/scripts/worker.sbatch"
    assert job["args"][-1] == bundle.bundle_id
    assert f"Worker bundle: [{bundle.bundle_id}]" in hpc.job_output(job_id)
    assert hpc.calls("uv") == []
    [run] = [c for c in hpc.calls("python") if c["argv"][:2] == ["-m", "nest.worker"]]
    assert run["env"]["PYTHONPATH"] == f"{staged}/site"
    assert run["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    # The worker home isolation (#224) holds for bundle jobs: every container gets
    # the deployment's own home and caches, never the host home directory.
    containers = hpc.calls("apptainer")
    assert containers
    for call in containers:
        assert call["home"] == str(hpc.base / "home")
        assert call["env"]["UV_CACHE_DIR"] == "/workspace/cache/uv"
        assert call["env"]["XDG_CACHE_HOME"] == "/workspace/cache"
    # A second call stages nothing and runs no check.
    calls = len(hpc.calls("ssh"))
    _run(backend, hpc)
    assert not any("nest-bundle" in c["argv"][-1] for c in hpc.calls("ssh")[calls:])
    assert len(_uploads(hpc)) == 1
    # The job left nothing in the bundle: no bytecode, no virtual environment.
    WorkerBundle.load(staged)


def test_a_controller_whose_bundle_was_collected_stages_it_again_before_sbatch(hpc, tmp_path):
    """An older Controller still believes its bundle is staged, but a newer one
    collected it: the submission's lease finds it gone before sbatch, so nothing is
    queued against a missing bundle; it is staged again and the call runs."""
    bundle = _sealed(tmp_path)
    backend = _backend(hpc, bundle)
    _run(backend, hpc)
    shutil.rmtree(hpc.base / "releases" / bundle.bundle_id)
    job_id = _run(backend, hpc)
    assert len(_uploads(hpc)) == 2
    assert len(hpc.calls("sbatch")) == 2
    assert f"Worker bundle: [{bundle.bundle_id}]" in hpc.job_output(job_id)


def test_garbage_collection_waits_for_a_submission_in_flight(hpc, tmp_path):
    """The collector's queue snapshot and deletions exclude every submission's lease,
    so a job of an aged-out bundle submitted meanwhile is seen and its bundle kept."""
    bundles = [_sealed(tmp_path, f"v{i}", marker=f"v{i}") for i in range(KEEP_PREVIOUS + 2)]
    old_backend = _backend(hpc, bundles[0])
    old_backend.ensure_worker_bundle()
    for index, bundle in enumerate(bundles[1:], start=1):
        _backend(hpc, bundle).ensure_worker_bundle()
        os.utime(
            hpc.base / "releases" / ".used" / bundle.bundle_id,
            (2_000_000 + index, 2_000_000 + index),
        )
    os.utime(hpc.base / "releases" / ".used" / bundles[0].bundle_id, (1_000_000, 1_000_000))
    assert bundles[0].bundle_id in _staged(hpc)  # nothing collected it yet

    # A submission of the old Controller is in flight: it holds the shared lease.
    lock = open(hpc.base / "releases" / ".lock", "a")  # noqa: SIM115 - held across steps
    fcntl.flock(lock, fcntl.LOCK_SH)
    newest = _sealed(tmp_path, "newest", marker="newest")
    collector = threading.Thread(target=_backend(hpc, newest).ensure_worker_bundle)
    collector.start()
    collector.join(timeout=2)
    assert collector.is_alive(), "the collector must wait for the lease"
    assert bundles[0].bundle_id in _staged(hpc)

    # That submission queues its job, then lets go of the lease.
    hpc.hold_jobs("PENDING", "Priority")
    old_backend.submit_payload(_payload(), gpu=0)
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()
    collector.join(timeout=60)
    assert not collector.is_alive()
    # The queued job's bundle survives; an unreferenced aged-out one would not.
    assert bundles[0].bundle_id in _staged(hpc)
    assert bundles[1].bundle_id not in _staged(hpc)
    assert newest.bundle_id in _staged(hpc)
    assert any(c["mode"] == "-s" for c in hpc.calls("flock"))


@pytest.mark.parametrize("script", ["worker.sbatch", "environment-smoke.sbatch"])
def test_a_script_changed_after_staging_is_refused_before_sbatch(hpc, tmp_path, script):
    """The lease verifies the script Slurm will run, also when the Controller
    already staged the bundle and trusts its cache."""
    bundle = _sealed(tmp_path)
    backend = _backend(hpc, bundle)
    _run(backend, hpc)
    env_dir = backend.stage_environment_bytes(
        pyproject_toml=b'[project]\nname = "demo"\nversion = "0"\n', uv_lock=b"version = 1\n"
    )
    submitted = len(hpc.calls("sbatch"))
    target = hpc.base / "releases" / bundle.bundle_id / "scripts" / script
    target.chmod(0o644)
    target.write_text("#!/bin/bash\necho tampered > tampered.out\n")

    with pytest.raises(WorkerBundleError) as caught:
        if script == "worker.sbatch":
            backend.submit_payload(_payload(), gpu=0)
        else:
            backend.build_environment(env_dir)
    assert caught.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "remove the directory" in str(caught.value)
    # Refused, not replaced, and nothing reached Slurm.
    assert len(hpc.calls("sbatch")) == submitted
    assert not (hpc.base / "tampered.out").exists()
    assert "tampered" in target.read_text()
    assert len(_uploads(hpc)) == 1


def test_a_busy_lease_fails_cleanly_without_sbatch(hpc, tmp_path):
    """Another Controller holding the bundles locked too long is a plain, retryable
    failure: sbatch never ran, so it is not reported as an unknown submission."""
    bundle = _sealed(tmp_path)
    backend = _backend(hpc, bundle)
    _run(backend, hpc)
    lock = open(hpc.base / "releases" / ".lock", "a")  # noqa: SIM115 - held across steps
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        with pytest.raises(InfrastructureError) as caught:
            backend.submit_payload(_payload(), gpu=0)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    assert not isinstance(caught.value, SubmissionUnknownError)
    assert "held the Platform's worker bundles locked" in str(caught.value)
    assert len(hpc.calls("sbatch")) == 1
    assert [c["wait"] for c in hpc.calls("flock") if c["mode"] == "-s"][-1] == 2
    _run(backend, hpc)


def test_a_failed_staging_is_not_retried_by_every_submission(hpc, tmp_path, monkeypatch):
    monkeypatch.setattr(slurm, "BUNDLE_RETRY_AFTER", 3600)
    bundle = _sealed(tmp_path)
    hpc.drop_ssh("tar -xzf")
    backend = _backend(hpc, bundle)
    with pytest.raises(SSHError):
        backend.ensure_worker_bundle()
    (hpc.state / "ssh-fault.json").unlink()
    uploads = len(_uploads(hpc))
    # The same error at once, without another upload.
    with pytest.raises(SSHError):
        backend.submit_payload(_payload(), gpu=0)
    assert len(_uploads(hpc)) == uploads
    assert hpc.calls("sbatch") == []
    monkeypatch.setattr(slurm, "BUNDLE_RETRY_AFTER", 0)
    _run(backend, hpc)


def test_status_removes_its_inline_ssh_credentials(hpc, monkeypatch, tmp_path):
    from nest import config as nest_config

    written = []
    real = nest_config.materialize_ssh_credentials

    def materialize(policy):
        identity, known_hosts = real(policy)
        assert identity is not None
        written.append(Path(identity).parent)
        return identity, known_hosts

    monkeypatch.setattr("nest.controller.materialize_ssh_credentials", materialize)
    for key, value in hpc.controller_settings().items():
        monkeypatch.setenv(key, value)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(f"{hpc.host} ssh-ed25519 AAAA\n")
    monkeypatch.setenv("NEST_SLURM_SSH_MODE", "B")
    monkeypatch.setenv("NEST_SLURM_SSH_USER", "nest")
    monkeypatch.setenv("NEST_SSH_PRIVATE_KEY", PRIVATE_KEY)
    monkeypatch.setenv("NEST_SSH_KNOWN_HOSTS", str(known_hosts))
    worker_bundle.main(["status"])
    assert written
    assert all(not directory.exists() for directory in written)


def test_endpoint_copies_share_one_staging(hpc, tmp_path):
    backend = _backend(hpc, _sealed(tmp_path))
    backend.ensure_worker_bundle()
    calls = len(hpc.calls("ssh"))
    assert backend.for_endpoint(hpc.host, 22).ensure_worker_bundle() is None
    assert len(hpc.calls("ssh")) == calls


def test_an_environment_build_runs_the_bundles_script(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    backend = _backend(hpc, bundle)
    env_dir = backend.stage_environment_bytes(
        pyproject_toml=b'[project]\nname = "demo"\nversion = "0"\n', uv_lock=b"version = 1\n"
    )
    job_id = backend.build_environment(env_dir)
    backend.wait_environment(job_id, timeout=30, poll_interval=0.05)
    [build] = hpc.calls("sbatch")
    assert build["script"] == (
        f"{hpc.base}/releases/{bundle.bundle_id}/scripts/environment-smoke.sbatch"
    )
    assert hpc.job_state(job_id) == "COMPLETED"
    # The environment is keyed by its files and the runtime image, not the bundle:
    # a new bundle finds it ready.
    other = _backend(hpc, _sealed(tmp_path, "v2", marker="v2"))
    assert other.environment_ready(env_dir)


def test_a_redeploy_stages_a_second_bundle_while_a_queued_job_keeps_its_own(hpc, tmp_path):
    old, new = _sealed(tmp_path, "old"), _sealed(tmp_path, "new", marker="v2")
    hpc.hold_jobs("PENDING", "Priority")
    old_backend = _backend(hpc, old)
    queued, queued_dir = old_backend.submit_payload(_payload("from old"), gpu=0)

    # The new Controller rolls out while the old job waits in the queue.
    (hpc.state / "hold-state").unlink()
    new_backend = _backend(hpc, new)
    _run(new_backend, hpc)
    assert _staged(hpc) == sorted([old.bundle_id, new.bundle_id])

    # The queued job starts later and still runs the old bundle.
    hpc.release_job(queued)
    assert hpc.job_state(queued) == "COMPLETED"
    assert f"Worker bundle: [{old.bundle_id}]" in hpc.job_output(queued)
    assert cloudpickle.loads(old_backend.wait_result(queued, queued_dir, timeout=5)) is not None


def test_a_rollback_reuses_the_previous_bundle_without_uploading(hpc, tmp_path):
    old, new = _sealed(tmp_path, "old"), _sealed(tmp_path, "new", marker="v2")
    _run(_backend(hpc, old), hpc)
    _run(_backend(hpc, new), hpc)
    assert len(_uploads(hpc)) == 2

    # The previous Controller comes back: its bundle is still there and verifies.
    job_id = _run(_backend(hpc, old), hpc)
    assert len(_uploads(hpc)) == 2
    assert f"Worker bundle: [{old.bundle_id}]" in hpc.job_output(job_id)


def test_an_interrupted_upload_is_never_used_and_the_next_staging_completes(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    releases = hpc.base / "releases"
    # A Controller died mid-upload: a partial directory under its temporary name.
    partial = releases / f".incoming-{bundle.bundle_id}.abc123"
    partial.mkdir(parents=True)
    (partial / "SHA256SUMS").write_text("partial")

    # The connection drops while the archive is sent: nothing is published.
    hpc.hang_ssh("tar -xzf")
    backend = _backend(hpc, bundle)
    with pytest.raises(SSHTimeoutError):
        backend.submit_payload(_payload(), gpu=0)
    assert hpc.calls("sbatch") == []
    assert not (releases / bundle.bundle_id).exists()
    (hpc.state / "ssh-fault.json").unlink()

    # The next submission removes the leftovers, stages, verifies and runs.
    _run(backend, hpc)
    assert _staged(hpc) == [bundle.bundle_id]
    assert list(releases.glob(".incoming-*")) == []


def test_an_upload_that_reaches_the_cluster_but_loses_its_answer_is_reused(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    hpc.drop_ssh("tar -xzf")
    backend = _backend(hpc, bundle)
    with pytest.raises(SSHError):
        backend.ensure_worker_bundle()
    (hpc.state / "ssh-fault.json").unlink()
    # The copy was published before the answer was lost: verified and reused.
    _run(backend, hpc)
    assert len(_uploads(hpc)) == 1


def test_a_staged_copy_that_does_not_match_is_refused(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    staged = hpc.base / "releases" / bundle.bundle_id
    shutil.copytree(bundle.path, staged)
    (staged / "site" / "nest" / "worker.py").write_text("import os; os.system('evil')\n")

    backend = _backend(hpc, bundle)
    assert backend.bundle_status().state == "mismatch"
    with pytest.raises(WorkerBundleError) as caught:
        backend.submit_payload(_payload(), gpu=0)
    assert caught.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "remove the directory" in str(caught.value)
    assert str(staged) in str(caught.value)
    # Nothing was staged for the call, nothing submitted, and the copy is untouched.
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []
    assert "evil" in (staged / "site" / "nest" / "worker.py").read_text()

    # Removing it, as the message says, lets the next submission stage it.
    shutil.rmtree(staged)
    _run(backend, hpc)


def test_a_corrupted_upload_is_removed_and_refused(hpc, tmp_path, monkeypatch):
    bundle = _sealed(tmp_path)
    wrong = _sealed(tmp_path, "other", marker="v2").archive()
    # The archive that arrives is not the bundle's.
    monkeypatch.setattr(WorkerBundle, "archive", lambda self: wrong)
    with pytest.raises(WorkerBundleError, match="did not match its checksums"):
        _backend(hpc, bundle).ensure_worker_bundle()
    assert _staged(hpc) == []
    assert list((hpc.base / "releases").glob(".incoming-*")) == []


def test_a_job_refuses_a_bundle_changed_after_staging(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    backend = _backend(hpc, bundle)
    backend.ensure_worker_bundle()
    target = hpc.base / "releases" / bundle.bundle_id / "site" / "nest" / "worker.py"
    target.chmod(0o644)
    target.write_text("raise SystemExit('should never run')\n")

    job_id, _ = backend.submit_payload(_payload(), gpu=0)
    assert hpc.job_state(job_id) == "FAILED"
    output = hpc.job_output(job_id)
    assert "does not match its checksums; nothing ran" in output
    assert hpc.calls("apptainer") == []


def test_concurrent_controllers_stage_one_copy(hpc, tmp_path):
    bundle = _sealed(tmp_path)
    backends = [_backend(hpc, bundle) for _ in range(4)]
    errors = []

    def stage(backend):
        try:
            backend.ensure_worker_bundle()
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=stage, args=(b,)) for b in backends]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert _staged(hpc) == [bundle.bundle_id]
    assert WorkerBundle.load(hpc.base / "releases" / bundle.bundle_id)
    assert list((hpc.base / "releases").glob(".incoming-*")) == []
    for backend in backends:
        _run(backend, hpc)


def test_deployments_with_separate_work_directories_stay_apart(hpc, tmp_path):
    """Main and Release share the account but not their work directories."""
    main_bundle, release_bundle = _sealed(tmp_path, "main"), _sealed(tmp_path, "rel", "v2")
    release_dir = tmp_path / "cluster" / "release"
    shutil.copytree(hpc.base / "images", release_dir / "images")
    (release_dir / "jobs").mkdir()
    _run(_backend(hpc, main_bundle), hpc)
    _run(_backend(hpc, release_bundle, release_dir), hpc)
    assert _staged(hpc) == [main_bundle.bundle_id]
    assert sorted(p.name for p in (release_dir / "releases").iterdir() if p.name[0] != ".") == [
        release_bundle.bundle_id
    ]


def test_garbage_collection_keeps_recent_and_referenced_bundles(hpc, tmp_path):
    bundles = [_sealed(tmp_path, f"v{i}", marker=f"v{i}") for i in range(KEEP_PREVIOUS + 3)]
    # A job of the oldest bundle is still queued.
    hpc.hold_jobs("PENDING", "Priority")
    _backend(hpc, bundles[0]).submit_payload(_payload(), gpu=0)
    (hpc.state / "hold-state").unlink()
    for index, bundle in enumerate(bundles[1:], start=1):
        _run(_backend(hpc, bundle), hpc)
        # Distinct use times, oldest first.
        stamp = hpc.base / "releases" / ".used" / bundle.bundle_id
        os.utime(stamp, (1_000_000 + index, 1_000_000 + index))
    os.utime(hpc.base / "releases" / ".used" / bundles[0].bundle_id, (1_000_000, 1_000_000))

    # One more Controller start collects: the current bundle, the KEEP_PREVIOUS most
    # recently used before it, and the referenced oldest one stay.
    current = _sealed(tmp_path, "current", marker="current")
    _backend(hpc, current).ensure_worker_bundle()
    kept = {current.bundle_id, bundles[0].bundle_id}
    kept |= {b.bundle_id for b in bundles[-KEEP_PREVIOUS:]}
    assert set(_staged(hpc)) == kept
    assert sorted(p.name for p in (hpc.base / "releases" / ".used").iterdir()) == sorted(kept)

    # Once that job has left the queue, the oldest bundle goes too.
    [queued] = [c["job_id"] for c in hpc.calls("sbatch") if c["args"][-1] == bundles[0].bundle_id]
    hpc.set_job_state(queued, "COMPLETED")
    _backend(hpc, current).ensure_worker_bundle()
    assert bundles[0].bundle_id not in _staged(hpc)
    assert current.bundle_id in _staged(hpc)


def test_garbage_collection_is_skipped_when_the_queue_cannot_be_read(hpc, tmp_path):
    bundles = [_sealed(tmp_path, f"v{i}", marker=f"v{i}") for i in range(KEEP_PREVIOUS + 3)]
    hpc.fail_squeue()
    for bundle in bundles:
        _run(_backend(hpc, bundle), hpc)
    assert len(_staged(hpc)) == len(bundles)


def test_no_bundle_keeps_the_legacy_checkout(tmp_path, monkeypatch):
    hpc = FakeHpc(tmp_path / "cluster")
    for key, value in hpc.controller_settings().items():
        if not key.startswith("NEST_"):
            monkeypatch.setenv(key, value)
    backend = _backend(hpc, None)
    assert backend.bundle_status().state == "legacy"
    assert backend.ensure_worker_bundle() is None
    job_id = _run(backend, hpc)
    [job] = hpc.calls("sbatch")
    assert job["script"] == "project/scripts/worker.sbatch"
    assert len(job["args"]) == 7
    assert "Worker bundle: none; running the project/ checkout" in hpc.job_output(job_id)
    assert not (hpc.base / "releases").exists()
    assert [c["argv"][0] for c in hpc.calls("uv")] == ["run"]


def test_a_distributed_call_on_a_legacy_checkout_syncs_once(tmp_path, monkeypatch):
    hpc = FakeHpc(tmp_path / "cluster")
    hpc.use_legacy_checkout()
    with controller_at_free_port(**hpc.controller_settings(), NEST_SLURM_MEMORY_PER_GPU="1G") as (
        _,
        _,
        address,
    ):
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)

        @nest.remote(nodes=2)
        def train():
            return os.environ["RANK"]

        assert train.remote() == "0"
    syncing = [c for c in hpc.calls("uv") if "--no-sync" not in c["argv"]]
    assert len(syncing) == 1
    assert hpc.calls("python") == []


def test_status_reports_and_stages_the_platforms_copy(hpc, monkeypatch, capsys):
    for key, value in hpc.controller_settings().items():
        monkeypatch.setenv(key, value)
    assert worker_bundle.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "state: absent" in out
    assert f"directory: {hpc.base}/releases/{hpc.bundle_id}" in out
    assert worker_bundle.main(["status", "--stage"]) == 0
    assert "state: staged" in capsys.readouterr().out
    assert worker_bundle.main(["status"]) == 0

    target = hpc.base / "releases" / hpc.bundle_id / "platform"
    target.chmod(0o644)
    target.write_text("aarch64 cpython-314\n")
    assert worker_bundle.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "state: mismatch" in out
    assert "remove the directory" in out


def test_status_reaches_a_platform_from_platforms_env(hpc, monkeypatch, capsys):
    # As a compose Controller whose Platform comes from platforms.env: the login
    # node is a plain host, with no NEST_SLURM_HOST and no `hpc` SSH alias.
    settings = hpc.controller_settings()
    for key in ("NEST_EXECUTOR", "NEST_WORKER_BUNDLE", "NEST_LOG_LEVEL"):
        monkeypatch.setenv(key, settings[key])
    for key in ("NEST_SLURM_HOST", "NEST_SLURM_ACCOUNT", "NEST_SLURM_WORKDIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(
        "NEST_PLATFORMS_ENV",
        "NEST_PLATFORMS=fake\n"
        "NEST_DEFAULT_PLATFORM=fake\n"
        f"NEST_PLATFORM_FAKE_LOGIN_NODES={hpc.host}\n"
        "NEST_PLATFORM_FAKE_ACCOUNT=test-account\n"
        f"NEST_PLATFORM_FAKE_WORKDIR={hpc.base}\n",
    )
    assert worker_bundle.main(["status", "--stage"]) == 0
    out = capsys.readouterr().out
    assert "platform: fake" in out
    assert f"bundle: worker bundle {hpc.bundle_id[:12]}" in out
    assert "state: staged" in out
    assert hpc.calls("ssh")
    assert all(hpc.host in call["argv"] for call in hpc.calls("ssh"))
    assert worker_bundle.main(["status"]) == 0


class _Exec(Exception):
    pass


def _as_root(monkeypatch, *, user: bool = True, gosu: str | None = "/usr/sbin/gosu"):
    """Makes `status` start as root in an image with or without a `nest` user and gosu."""
    import pwd

    calls: list[tuple[str, list[str]]] = []

    def getpwnam(name):
        if not user:
            raise KeyError(name)
        assert name == "nest"
        return pwd.struct_passwd(("nest", "x", 10001, 10001, "", "/home/nest", "/bin/sh"))

    def execv(path, args):
        calls.append((path, list(args)))
        raise _Exec

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(
        worker_bundle.shutil, "which", lambda name: gosu if name == "gosu" else None
    )
    monkeypatch.setattr(os, "execv", execv)
    return calls


def test_status_started_as_root_runs_as_the_controller_user(monkeypatch):
    # `docker compose exec` runs as root, without the SSH settings the entrypoint
    # gave the Controller's user; the command runs itself as that user instead.
    calls = _as_root(monkeypatch)
    with pytest.raises(_Exec):
        worker_bundle.main(["status", "--stage"])
    assert calls == [
        (
            "/usr/sbin/gosu",
            [
                "/usr/sbin/gosu",
                "nest",
                sys.executable,
                "-m",
                "nest.worker_bundle",
                "status",
                "--stage",
            ],
        )
    ]


@pytest.mark.parametrize("image", ["no user", "no gosu"])
def test_status_as_root_outside_the_image_runs_in_place(hpc, monkeypatch, capsys, image):
    calls = _as_root(
        monkeypatch, user=image != "no user", gosu=None if image == "no gosu" else "/x"
    )
    for key, value in hpc.controller_settings().items():
        monkeypatch.setenv(key, value)
    assert worker_bundle.main(["status", "--stage"]) == 0
    assert "state: staged" in capsys.readouterr().out
    assert calls == []


def test_status_not_root_runs_in_place(hpc, monkeypatch, capsys):
    calls = _as_root(monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 10001)
    for key, value in hpc.controller_settings().items():
        monkeypatch.setenv(key, value)
    assert worker_bundle.main(["status", "--stage"]) == 0
    assert calls == []


# The Controller


def test_the_controller_stages_its_bundle_at_startup(tmp_path, monkeypatch):
    hpc = FakeHpc(tmp_path / "cluster", project_checkout=False)
    with controller_at_free_port(**hpc.controller_settings()) as (_process, _stub, address):
        staged = hpc.base / "releases" / hpc.bundle_id
        for _ in range(200):
            if staged.is_dir() and (hpc.base / "releases" / ".used" / hpc.bundle_id).exists():
                break
            threading.Event().wait(0.05)
        assert WorkerBundle.load(staged).bundle_id == hpc.bundle_id
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)

        @nest.remote()
        def ping():
            return "pong"

        assert ping.remote() == "pong"
    assert len(_uploads(hpc)) == 1


def test_the_controller_reports_a_mismatched_copy_to_the_caller(tmp_path, monkeypatch):
    hpc = FakeHpc(tmp_path / "cluster", project_checkout=False)
    staged = hpc.base / "releases" / hpc.bundle_id
    shutil.copytree(hpc.bundle, staged)
    (staged / "site" / "marker.txt").write_text("unlisted\n")
    with controller_at_free_port(**hpc.controller_settings()) as (_, stub, _address):
        from nest.proto import execution_pb2

        with pytest.raises(grpc.RpcError) as caught:
            stub.Execute(execution_pb2.ExecuteRequest(payload=_payload()), timeout=30)
    call = cast(grpc.Call, caught.value)
    assert call.code() == grpc.StatusCode.FAILED_PRECONDITION
    metadata = dict(call.trailing_metadata() or ())
    assert metadata[ERROR_KIND_METADATA] == "worker_bundle_unavailable"
    assert re.search(r"worker files on this Platform could not be used", call.details())
    assert hpc.calls("sbatch") == []


def test_the_controller_refuses_to_start_with_a_broken_bundle(tmp_path):
    hpc = FakeHpc(tmp_path / "cluster", project_checkout=False)
    (hpc.bundle / "site" / "nest" / "worker.py").write_text("")
    env = {**os.environ, **hpc.controller_settings(), "NEST_CONTROLLER_BIND": "127.0.0.1:0"}
    result = subprocess.run(
        [sys.executable, "-m", "nest.controller"],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 3
    assert "NEST_WORKER_BUNDLE is unusable" in result.stdout + result.stderr


# Precompiled bytecode


def _compiled_bundle(directory: Path) -> Path:
    """A bundle whose `site/` holds `nest` and `cloudpickle`, sealed with bytecode."""
    root = directory
    (root / "scripts").mkdir(parents=True)
    for name in worker_bundle.SCRIPTS:
        shutil.copy2(REPOSITORY / "scripts" / name, root / "scripts" / name)
    for package in (nest, cloudpickle):
        shutil.copytree(
            Path(package.__file__).parent,
            root / "site" / package.__name__,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    seal(root, machine="x86_64", python=sys.implementation.cache_tag, precompile=True)
    return root


def test_a_compiled_bundle_lists_and_verifies_its_bytecode(tmp_path):
    root = _compiled_bundle(tmp_path / "bundle")
    bundle = WorkerBundle.load(root)
    tag = sys.implementation.cache_tag
    for module in ("nest/worker", "cloudpickle/cloudpickle"):
        directory, name = module.split("/")
        assert f"site/{directory}/__pycache__/{name}.{tag}.pyc" in bundle.files
    assert worker_bundle.main(["verify", str(root)]) == 0
    # Changing a pyc is a changed bundle.
    pyc = next((root / "site" / "nest" / "__pycache__").glob("worker.*.pyc"))
    pyc.write_bytes(pyc.read_bytes() + b"\0")
    with pytest.raises(BundleError, match="checksum"):
        WorkerBundle.load(root)


def test_compiled_bundles_are_reproducible(tmp_path):
    first = WorkerBundle.load(_compiled_bundle(tmp_path / "first"))
    second = WorkerBundle.load(_compiled_bundle(tmp_path / "elsewhere" / "second"))
    assert first.bundle_id == second.bundle_id
    assert first.archive() == second.archive()
    # Neither the build path nor a timestamp is in the bytecode.
    for path in (tmp_path / "first" / "site" / "nest" / "__pycache__").glob("*.pyc"):
        assert str(tmp_path).encode() not in path.read_bytes()


_IMPORT_FROM_BUNDLE = """
import sys
sys.path.insert(0, sys.argv[1])
import nest.worker, cloudpickle
assert sys.dont_write_bytecode
print(nest.worker.__file__, nest.worker.__cached__)
print(cloudpickle.__file__, cloudpickle.__cached__)
"""


def test_a_compiled_bundle_is_imported_from_its_bytecode(tmp_path):
    root = _compiled_bundle(tmp_path / "bundle")
    site = root / "site"
    # `unchecked-hash` bytecode is never revalidated, so a source that would fail
    # proves the import ran the bundle's bytecode, not the source.
    (site / "nest" / "worker.py").write_text("raise RuntimeError('source was used')\n")
    (site / "cloudpickle" / "__init__.py").write_text("raise RuntimeError('source was used')\n")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _IMPORT_FROM_BUNDLE, str(site)],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    for line in lines:
        source, cached = line.split()
        assert Path(source).is_relative_to(site)
        assert Path(cached).is_relative_to(site)
        assert cached.endswith(".pyc")


def test_compiling_refuses_an_unsafe_bundle_before_writing(tmp_path):
    root = tmp_path / "bundle"
    (root / "scripts").mkdir(parents=True)
    (root / "site").mkdir()
    (root / "site" / "m.py").write_text("")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "site" / "link").symlink_to(outside)
    with pytest.raises(BundleError, match="not a regular file"):
        seal(root, machine="x86_64", python=sys.implementation.cache_tag, precompile=True)
    assert not list(tmp_path.rglob("*.pyc"))


def test_compiling_refuses_a_symlinked_bundle_directory(tmp_path):
    real = tmp_path / "real"
    (real / "scripts").mkdir(parents=True)
    (real / "site").mkdir()
    (real / "site" / "m.py").write_text("")
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(BundleError, match="symlink"):
        seal(link, machine="x86_64", python=sys.implementation.cache_tag, precompile=True)
    assert not list(tmp_path.rglob("*.pyc"))
    assert not (real / "SHA256SUMS").exists()


def test_bytecode_is_not_written_for_another_python(tmp_path):
    root = tmp_path / "bundle"
    (root / "scripts").mkdir(parents=True)
    (root / "site").mkdir()
    (root / "site" / "m.py").write_text("")
    with pytest.raises(BundleError, match="runtime image's Python"):
        seal(root, machine="x86_64", python="cpython-299", precompile=True)
    assert not list(root.rglob("*.pyc"))
    assert not (root / "SHA256SUMS").exists()


def test_the_build_script_precompiles():
    script = (REPOSITORY / "scripts" / "build-worker-bundle.sh").read_text()
    assert "--compile" in script
    assert "--no-compile" in script
