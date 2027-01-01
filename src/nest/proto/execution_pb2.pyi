from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class CapabilitiesRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class Capabilities(_message.Message):
    __slots__ = ("features", "platform")
    FEATURES_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    features: _containers.RepeatedScalarFieldContainer[str]
    platform: str
    def __init__(self, features: _Optional[_Iterable[str]] = ..., platform: _Optional[str] = ...) -> None: ...

class ExecuteRequest(_message.Message):
    __slots__ = ("payload", "gpu", "cpu", "environment", "nodes", "source", "time", "slurm", "partition", "gpu_type", "memory", "job_name", "python_version", "function")
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    GPU_FIELD_NUMBER: _ClassVar[int]
    CPU_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    TIME_FIELD_NUMBER: _ClassVar[int]
    SLURM_FIELD_NUMBER: _ClassVar[int]
    PARTITION_FIELD_NUMBER: _ClassVar[int]
    GPU_TYPE_FIELD_NUMBER: _ClassVar[int]
    MEMORY_FIELD_NUMBER: _ClassVar[int]
    JOB_NAME_FIELD_NUMBER: _ClassVar[int]
    PYTHON_VERSION_FIELD_NUMBER: _ClassVar[int]
    FUNCTION_FIELD_NUMBER: _ClassVar[int]
    payload: bytes
    gpu: int
    cpu: int
    environment: EnvironmentFiles
    nodes: int
    source: SourceArchive
    time: str
    slurm: SlurmOptions
    partition: str
    gpu_type: str
    memory: str
    job_name: str
    python_version: str
    function: FunctionName
    def __init__(self, payload: _Optional[bytes] = ..., gpu: _Optional[int] = ..., cpu: _Optional[int] = ..., environment: _Optional[_Union[EnvironmentFiles, _Mapping]] = ..., nodes: _Optional[int] = ..., source: _Optional[_Union[SourceArchive, _Mapping]] = ..., time: _Optional[str] = ..., slurm: _Optional[_Union[SlurmOptions, _Mapping]] = ..., partition: _Optional[str] = ..., gpu_type: _Optional[str] = ..., memory: _Optional[str] = ..., job_name: _Optional[str] = ..., python_version: _Optional[str] = ..., function: _Optional[_Union[FunctionName, _Mapping]] = ...) -> None: ...

class SlurmOptions(_message.Message):
    __slots__ = ("sbatch", "srun", "profile")
    class SbatchEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class SrunEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    SBATCH_FIELD_NUMBER: _ClassVar[int]
    SRUN_FIELD_NUMBER: _ClassVar[int]
    PROFILE_FIELD_NUMBER: _ClassVar[int]
    sbatch: _containers.ScalarMap[str, str]
    srun: _containers.ScalarMap[str, str]
    profile: str
    def __init__(self, sbatch: _Optional[_Mapping[str, str]] = ..., srun: _Optional[_Mapping[str, str]] = ..., profile: _Optional[str] = ...) -> None: ...

class FunctionName(_message.Message):
    __slots__ = ("module", "qualname")
    MODULE_FIELD_NUMBER: _ClassVar[int]
    QUALNAME_FIELD_NUMBER: _ClassVar[int]
    module: str
    qualname: str
    def __init__(self, module: _Optional[str] = ..., qualname: _Optional[str] = ...) -> None: ...

class EnvironmentFiles(_message.Message):
    __slots__ = ("pyproject_toml", "uv_lock")
    PYPROJECT_TOML_FIELD_NUMBER: _ClassVar[int]
    UV_LOCK_FIELD_NUMBER: _ClassVar[int]
    pyproject_toml: bytes
    uv_lock: bytes
    def __init__(self, pyproject_toml: _Optional[bytes] = ..., uv_lock: _Optional[bytes] = ...) -> None: ...

class SourceArchive(_message.Message):
    __slots__ = ("archive", "digest", "python_paths")
    ARCHIVE_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    PYTHON_PATHS_FIELD_NUMBER: _ClassVar[int]
    archive: bytes
    digest: str
    python_paths: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, archive: _Optional[bytes] = ..., digest: _Optional[str] = ..., python_paths: _Optional[_Iterable[str]] = ...) -> None: ...

class ExecuteResponse(_message.Message):
    __slots__ = ("result",)
    RESULT_FIELD_NUMBER: _ClassVar[int]
    result: bytes
    def __init__(self, result: _Optional[bytes] = ...) -> None: ...

class JobStatusRequest(_message.Message):
    __slots__ = ("job_id",)
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    job_id: int
    def __init__(self, job_id: _Optional[int] = ...) -> None: ...

class JobStatusResponse(_message.Message):
    __slots__ = ("state",)
    STATE_FIELD_NUMBER: _ClassVar[int]
    state: str
    def __init__(self, state: _Optional[str] = ...) -> None: ...

class SubmitJobRequest(_message.Message):
    __slots__ = ("workdir", "script", "gpu", "account", "partition", "time", "cpu", "script_args")
    WORKDIR_FIELD_NUMBER: _ClassVar[int]
    SCRIPT_FIELD_NUMBER: _ClassVar[int]
    GPU_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_FIELD_NUMBER: _ClassVar[int]
    PARTITION_FIELD_NUMBER: _ClassVar[int]
    TIME_FIELD_NUMBER: _ClassVar[int]
    CPU_FIELD_NUMBER: _ClassVar[int]
    SCRIPT_ARGS_FIELD_NUMBER: _ClassVar[int]
    workdir: str
    script: str
    gpu: int
    account: str
    partition: str
    time: str
    cpu: int
    script_args: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, workdir: _Optional[str] = ..., script: _Optional[str] = ..., gpu: _Optional[int] = ..., account: _Optional[str] = ..., partition: _Optional[str] = ..., time: _Optional[str] = ..., cpu: _Optional[int] = ..., script_args: _Optional[_Iterable[str]] = ...) -> None: ...

class SubmitJobResponse(_message.Message):
    __slots__ = ("job_id",)
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    job_id: int
    def __init__(self, job_id: _Optional[int] = ...) -> None: ...

class CancelJobRequest(_message.Message):
    __slots__ = ("job_id",)
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    job_id: int
    def __init__(self, job_id: _Optional[int] = ...) -> None: ...

class CancelJobResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ListEligibleProjectsRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class EligibleProject(_message.Message):
    __slots__ = ("id", "name", "role")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    ROLE_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    role: str
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., role: _Optional[str] = ...) -> None: ...

class ListEligibleProjectsResponse(_message.Message):
    __slots__ = ("projects", "projects_required")
    PROJECTS_FIELD_NUMBER: _ClassVar[int]
    PROJECTS_REQUIRED_FIELD_NUMBER: _ClassVar[int]
    projects: _containers.RepeatedCompositeFieldContainer[EligibleProject]
    projects_required: bool
    def __init__(self, projects: _Optional[_Iterable[_Union[EligibleProject, _Mapping]]] = ..., projects_required: _Optional[bool] = ...) -> None: ...

class ExecutionRef(_message.Message):
    __slots__ = ("execution_id", "idempotency_key")
    EXECUTION_ID_FIELD_NUMBER: _ClassVar[int]
    IDEMPOTENCY_KEY_FIELD_NUMBER: _ClassVar[int]
    execution_id: str
    idempotency_key: str
    def __init__(self, execution_id: _Optional[str] = ..., idempotency_key: _Optional[str] = ...) -> None: ...

class ExecutionStatus(_message.Message):
    __slots__ = ("execution_id", "state", "acknowledgement", "attempt", "slurm_job_id", "slurm_state", "platform", "error_kind", "error_message", "cancel_requested", "evidence", "terminal", "created_at", "updated_at", "exit_code_known", "exit_code", "exit_signal", "outcome", "python_version", "function", "runtime_digest", "accounting", "stage", "environment_build", "observed_gpu_type", "observed_slurm", "placement", "interconnect", "package_download", "rebuild_notice")
    EXECUTION_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    ACKNOWLEDGEMENT_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    SLURM_JOB_ID_FIELD_NUMBER: _ClassVar[int]
    SLURM_STATE_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    ERROR_KIND_FIELD_NUMBER: _ClassVar[int]
    ERROR_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    CANCEL_REQUESTED_FIELD_NUMBER: _ClassVar[int]
    EVIDENCE_FIELD_NUMBER: _ClassVar[int]
    TERMINAL_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    UPDATED_AT_FIELD_NUMBER: _ClassVar[int]
    EXIT_CODE_KNOWN_FIELD_NUMBER: _ClassVar[int]
    EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    EXIT_SIGNAL_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    PYTHON_VERSION_FIELD_NUMBER: _ClassVar[int]
    FUNCTION_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_DIGEST_FIELD_NUMBER: _ClassVar[int]
    ACCOUNTING_FIELD_NUMBER: _ClassVar[int]
    STAGE_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_BUILD_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_GPU_TYPE_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_SLURM_FIELD_NUMBER: _ClassVar[int]
    PLACEMENT_FIELD_NUMBER: _ClassVar[int]
    INTERCONNECT_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_DOWNLOAD_FIELD_NUMBER: _ClassVar[int]
    REBUILD_NOTICE_FIELD_NUMBER: _ClassVar[int]
    execution_id: str
    state: str
    acknowledgement: str
    attempt: int
    slurm_job_id: int
    slurm_state: str
    platform: str
    error_kind: str
    error_message: str
    cancel_requested: bool
    evidence: str
    terminal: bool
    created_at: str
    updated_at: str
    exit_code_known: bool
    exit_code: int
    exit_signal: int
    outcome: str
    python_version: str
    function: FunctionName
    runtime_digest: str
    accounting: AttemptAccounting
    stage: str
    environment_build: EnvironmentBuild
    observed_gpu_type: str
    observed_slurm: ObservedSlurm
    placement: PartitionPlacement
    interconnect: ExecutionInterconnect
    package_download: PackageDownload
    rebuild_notice: RebuildNotice
    def __init__(self, execution_id: _Optional[str] = ..., state: _Optional[str] = ..., acknowledgement: _Optional[str] = ..., attempt: _Optional[int] = ..., slurm_job_id: _Optional[int] = ..., slurm_state: _Optional[str] = ..., platform: _Optional[str] = ..., error_kind: _Optional[str] = ..., error_message: _Optional[str] = ..., cancel_requested: _Optional[bool] = ..., evidence: _Optional[str] = ..., terminal: _Optional[bool] = ..., created_at: _Optional[str] = ..., updated_at: _Optional[str] = ..., exit_code_known: _Optional[bool] = ..., exit_code: _Optional[int] = ..., exit_signal: _Optional[int] = ..., outcome: _Optional[str] = ..., python_version: _Optional[str] = ..., function: _Optional[_Union[FunctionName, _Mapping]] = ..., runtime_digest: _Optional[str] = ..., accounting: _Optional[_Union[AttemptAccounting, _Mapping]] = ..., stage: _Optional[str] = ..., environment_build: _Optional[_Union[EnvironmentBuild, _Mapping]] = ..., observed_gpu_type: _Optional[str] = ..., observed_slurm: _Optional[_Union[ObservedSlurm, _Mapping]] = ..., placement: _Optional[_Union[PartitionPlacement, _Mapping]] = ..., interconnect: _Optional[_Union[ExecutionInterconnect, _Mapping]] = ..., package_download: _Optional[_Union[PackageDownload, _Mapping]] = ..., rebuild_notice: _Optional[_Union[RebuildNotice, _Mapping]] = ...) -> None: ...

class ExecutionInterconnect(_message.Message):
    __slots__ = ("status", "reason", "reason_code", "mode", "node_count", "recorded_at", "started_at", "finished_at", "platform_id", "slurm_job_id", "image_sha256", "nodes", "dropped_values")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    REASON_CODE_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    NODE_COUNT_FIELD_NUMBER: _ClassVar[int]
    RECORDED_AT_FIELD_NUMBER: _ClassVar[int]
    STARTED_AT_FIELD_NUMBER: _ClassVar[int]
    FINISHED_AT_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_ID_FIELD_NUMBER: _ClassVar[int]
    SLURM_JOB_ID_FIELD_NUMBER: _ClassVar[int]
    IMAGE_SHA256_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    DROPPED_VALUES_FIELD_NUMBER: _ClassVar[int]
    status: str
    reason: str
    reason_code: str
    mode: str
    node_count: int
    recorded_at: str
    started_at: str
    finished_at: str
    platform_id: str
    slurm_job_id: str
    image_sha256: str
    nodes: _containers.RepeatedCompositeFieldContainer[ExecutionInterconnectNode]
    dropped_values: int
    def __init__(self, status: _Optional[str] = ..., reason: _Optional[str] = ..., reason_code: _Optional[str] = ..., mode: _Optional[str] = ..., node_count: _Optional[int] = ..., recorded_at: _Optional[str] = ..., started_at: _Optional[str] = ..., finished_at: _Optional[str] = ..., platform_id: _Optional[str] = ..., slurm_job_id: _Optional[str] = ..., image_sha256: _Optional[str] = ..., nodes: _Optional[_Iterable[_Union[ExecutionInterconnectNode, _Mapping]]] = ..., dropped_values: _Optional[int] = ...) -> None: ...

class ExecutionInterconnectNode(_message.Message):
    __slots__ = ("node", "status", "reason", "reason_code", "started_at", "finished_at", "devices", "hcas", "verbs_loaded", "verbs_devices", "node_gpus", "gpu", "ecc", "xid", "nvlink", "peermem", "checks", "libraries", "nccl_env")
    class ChecksEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    NODE_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    REASON_CODE_FIELD_NUMBER: _ClassVar[int]
    STARTED_AT_FIELD_NUMBER: _ClassVar[int]
    FINISHED_AT_FIELD_NUMBER: _ClassVar[int]
    DEVICES_FIELD_NUMBER: _ClassVar[int]
    HCAS_FIELD_NUMBER: _ClassVar[int]
    VERBS_LOADED_FIELD_NUMBER: _ClassVar[int]
    VERBS_DEVICES_FIELD_NUMBER: _ClassVar[int]
    NODE_GPUS_FIELD_NUMBER: _ClassVar[int]
    GPU_FIELD_NUMBER: _ClassVar[int]
    ECC_FIELD_NUMBER: _ClassVar[int]
    XID_FIELD_NUMBER: _ClassVar[int]
    NVLINK_FIELD_NUMBER: _ClassVar[int]
    PEERMEM_FIELD_NUMBER: _ClassVar[int]
    CHECKS_FIELD_NUMBER: _ClassVar[int]
    LIBRARIES_FIELD_NUMBER: _ClassVar[int]
    NCCL_ENV_FIELD_NUMBER: _ClassVar[int]
    node: int
    status: str
    reason: str
    reason_code: str
    started_at: str
    finished_at: str
    devices: _containers.RepeatedScalarFieldContainer[str]
    hcas: _containers.RepeatedCompositeFieldContainer[ExecutionInterconnectHca]
    verbs_loaded: bool
    verbs_devices: _containers.RepeatedScalarFieldContainer[str]
    node_gpus: int
    gpu: ExecutionInterconnectGpu
    ecc: ExecutionInterconnectEcc
    xid: ExecutionInterconnectXid
    nvlink: ExecutionInterconnectNvlink
    peermem: ExecutionInterconnectPeermem
    checks: _containers.ScalarMap[str, str]
    libraries: _containers.RepeatedCompositeFieldContainer[ExecutionInterconnectLibrary]
    nccl_env: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, node: _Optional[int] = ..., status: _Optional[str] = ..., reason: _Optional[str] = ..., reason_code: _Optional[str] = ..., started_at: _Optional[str] = ..., finished_at: _Optional[str] = ..., devices: _Optional[_Iterable[str]] = ..., hcas: _Optional[_Iterable[_Union[ExecutionInterconnectHca, _Mapping]]] = ..., verbs_loaded: _Optional[bool] = ..., verbs_devices: _Optional[_Iterable[str]] = ..., node_gpus: _Optional[int] = ..., gpu: _Optional[_Union[ExecutionInterconnectGpu, _Mapping]] = ..., ecc: _Optional[_Union[ExecutionInterconnectEcc, _Mapping]] = ..., xid: _Optional[_Union[ExecutionInterconnectXid, _Mapping]] = ..., nvlink: _Optional[_Union[ExecutionInterconnectNvlink, _Mapping]] = ..., peermem: _Optional[_Union[ExecutionInterconnectPeermem, _Mapping]] = ..., checks: _Optional[_Mapping[str, str]] = ..., libraries: _Optional[_Iterable[_Union[ExecutionInterconnectLibrary, _Mapping]]] = ..., nccl_env: _Optional[_Iterable[str]] = ...) -> None: ...

class ExecutionInterconnectHca(_message.Message):
    __slots__ = ("name", "ports")
    NAME_FIELD_NUMBER: _ClassVar[int]
    PORTS_FIELD_NUMBER: _ClassVar[int]
    name: str
    ports: _containers.RepeatedCompositeFieldContainer[ExecutionInterconnectPort]
    def __init__(self, name: _Optional[str] = ..., ports: _Optional[_Iterable[_Union[ExecutionInterconnectPort, _Mapping]]] = ...) -> None: ...

class ExecutionInterconnectPort(_message.Message):
    __slots__ = ("port", "state", "link_layer", "rate")
    PORT_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    LINK_LAYER_FIELD_NUMBER: _ClassVar[int]
    RATE_FIELD_NUMBER: _ClassVar[int]
    port: str
    state: str
    link_layer: str
    rate: str
    def __init__(self, port: _Optional[str] = ..., state: _Optional[str] = ..., link_layer: _Optional[str] = ..., rate: _Optional[str] = ...) -> None: ...

class ExecutionInterconnectGpu(_message.Message):
    __slots__ = ("requested", "expected", "count", "driver", "cuda", "visible", "models", "names")
    REQUESTED_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_FIELD_NUMBER: _ClassVar[int]
    COUNT_FIELD_NUMBER: _ClassVar[int]
    DRIVER_FIELD_NUMBER: _ClassVar[int]
    CUDA_FIELD_NUMBER: _ClassVar[int]
    VISIBLE_FIELD_NUMBER: _ClassVar[int]
    MODELS_FIELD_NUMBER: _ClassVar[int]
    NAMES_FIELD_NUMBER: _ClassVar[int]
    requested: int
    expected: int
    count: int
    driver: str
    cuda: str
    visible: _containers.RepeatedScalarFieldContainer[str]
    models: _containers.RepeatedScalarFieldContainer[str]
    names: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, requested: _Optional[int] = ..., expected: _Optional[int] = ..., count: _Optional[int] = ..., driver: _Optional[str] = ..., cuda: _Optional[str] = ..., visible: _Optional[_Iterable[str]] = ..., models: _Optional[_Iterable[str]] = ..., names: _Optional[_Iterable[str]] = ...) -> None: ...

class ExecutionInterconnectEcc(_message.Message):
    __slots__ = ("readable", "uncorrected", "corrected")
    READABLE_FIELD_NUMBER: _ClassVar[int]
    UNCORRECTED_FIELD_NUMBER: _ClassVar[int]
    CORRECTED_FIELD_NUMBER: _ClassVar[int]
    readable: bool
    uncorrected: int
    corrected: int
    def __init__(self, readable: _Optional[bool] = ..., uncorrected: _Optional[int] = ..., corrected: _Optional[int] = ...) -> None: ...

class ExecutionInterconnectXid(_message.Message):
    __slots__ = ("readable", "errors", "codes")
    READABLE_FIELD_NUMBER: _ClassVar[int]
    ERRORS_FIELD_NUMBER: _ClassVar[int]
    CODES_FIELD_NUMBER: _ClassVar[int]
    readable: bool
    errors: int
    codes: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, readable: _Optional[bool] = ..., errors: _Optional[int] = ..., codes: _Optional[_Iterable[int]] = ...) -> None: ...

class ExecutionInterconnectNvlink(_message.Message):
    __slots__ = ("readable", "links", "active")
    READABLE_FIELD_NUMBER: _ClassVar[int]
    LINKS_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    readable: bool
    links: int
    active: int
    def __init__(self, readable: _Optional[bool] = ..., links: _Optional[int] = ..., active: _Optional[int] = ...) -> None: ...

class ExecutionInterconnectPeermem(_message.Message):
    __slots__ = ("readable", "loaded")
    READABLE_FIELD_NUMBER: _ClassVar[int]
    LOADED_FIELD_NUMBER: _ClassVar[int]
    readable: bool
    loaded: bool
    def __init__(self, readable: _Optional[bool] = ..., loaded: _Optional[bool] = ...) -> None: ...

class ExecutionInterconnectLibrary(_message.Message):
    __slots__ = ("name", "loaded", "version", "providers")
    NAME_FIELD_NUMBER: _ClassVar[int]
    LOADED_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    PROVIDERS_FIELD_NUMBER: _ClassVar[int]
    name: str
    loaded: bool
    version: str
    providers: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, name: _Optional[str] = ..., loaded: _Optional[bool] = ..., version: _Optional[str] = ..., providers: _Optional[_Iterable[str]] = ...) -> None: ...

class PackageDownload(_message.Message):
    __slots__ = ("phase", "files", "files_done", "bytes", "bytes_done")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    FILES_DONE_FIELD_NUMBER: _ClassVar[int]
    BYTES_FIELD_NUMBER: _ClassVar[int]
    BYTES_DONE_FIELD_NUMBER: _ClassVar[int]
    phase: str
    files: int
    files_done: int
    bytes: int
    bytes_done: int
    def __init__(self, phase: _Optional[str] = ..., files: _Optional[int] = ..., files_done: _Optional[int] = ..., bytes: _Optional[int] = ..., bytes_done: _Optional[int] = ...) -> None: ...

class RebuildNotice(_message.Message):
    __slots__ = ("environment_id", "packages", "names")
    ENVIRONMENT_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGES_FIELD_NUMBER: _ClassVar[int]
    NAMES_FIELD_NUMBER: _ClassVar[int]
    environment_id: str
    packages: int
    names: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, environment_id: _Optional[str] = ..., packages: _Optional[int] = ..., names: _Optional[_Iterable[str]] = ...) -> None: ...

class PartitionPlacement(_message.Message):
    __slots__ = ("mode", "candidates", "submitted_partitions", "gpu_type", "gpu_type_origin", "observation_source", "observed_at", "inventory_version", "exclusions")
    MODE_FIELD_NUMBER: _ClassVar[int]
    CANDIDATES_FIELD_NUMBER: _ClassVar[int]
    SUBMITTED_PARTITIONS_FIELD_NUMBER: _ClassVar[int]
    GPU_TYPE_FIELD_NUMBER: _ClassVar[int]
    GPU_TYPE_ORIGIN_FIELD_NUMBER: _ClassVar[int]
    OBSERVATION_SOURCE_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_AT_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_VERSION_FIELD_NUMBER: _ClassVar[int]
    EXCLUSIONS_FIELD_NUMBER: _ClassVar[int]
    mode: str
    candidates: _containers.RepeatedScalarFieldContainer[str]
    submitted_partitions: _containers.RepeatedScalarFieldContainer[str]
    gpu_type: str
    gpu_type_origin: str
    observation_source: str
    observed_at: str
    inventory_version: int
    exclusions: _containers.RepeatedCompositeFieldContainer[PlacementExclusion]
    def __init__(self, mode: _Optional[str] = ..., candidates: _Optional[_Iterable[str]] = ..., submitted_partitions: _Optional[_Iterable[str]] = ..., gpu_type: _Optional[str] = ..., gpu_type_origin: _Optional[str] = ..., observation_source: _Optional[str] = ..., observed_at: _Optional[str] = ..., inventory_version: _Optional[int] = ..., exclusions: _Optional[_Iterable[_Union[PlacementExclusion, _Mapping]]] = ...) -> None: ...

class PlacementExclusion(_message.Message):
    __slots__ = ("partition", "reason")
    PARTITION_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    partition: str
    reason: str
    def __init__(self, partition: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class ObservedSlurm(_message.Message):
    __slots__ = ("source", "observed_at", "partition", "qos", "node_list", "account_matches", "mismatches")
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_AT_FIELD_NUMBER: _ClassVar[int]
    PARTITION_FIELD_NUMBER: _ClassVar[int]
    QOS_FIELD_NUMBER: _ClassVar[int]
    NODE_LIST_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_MATCHES_FIELD_NUMBER: _ClassVar[int]
    MISMATCHES_FIELD_NUMBER: _ClassVar[int]
    source: str
    observed_at: str
    partition: str
    qos: str
    node_list: str
    account_matches: bool
    mismatches: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, source: _Optional[str] = ..., observed_at: _Optional[str] = ..., partition: _Optional[str] = ..., qos: _Optional[str] = ..., node_list: _Optional[str] = ..., account_matches: _Optional[bool] = ..., mismatches: _Optional[_Iterable[str]] = ...) -> None: ...

class EnvironmentBuild(_message.Message):
    __slots__ = ("source", "state", "slurm_job_id", "environment_id", "queued_at", "started_at", "finished_at", "failure_reason", "log_tail")
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    SLURM_JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_ID_FIELD_NUMBER: _ClassVar[int]
    QUEUED_AT_FIELD_NUMBER: _ClassVar[int]
    STARTED_AT_FIELD_NUMBER: _ClassVar[int]
    FINISHED_AT_FIELD_NUMBER: _ClassVar[int]
    FAILURE_REASON_FIELD_NUMBER: _ClassVar[int]
    LOG_TAIL_FIELD_NUMBER: _ClassVar[int]
    source: str
    state: str
    slurm_job_id: int
    environment_id: str
    queued_at: str
    started_at: str
    finished_at: str
    failure_reason: str
    log_tail: str
    def __init__(self, source: _Optional[str] = ..., state: _Optional[str] = ..., slurm_job_id: _Optional[int] = ..., environment_id: _Optional[str] = ..., queued_at: _Optional[str] = ..., started_at: _Optional[str] = ..., finished_at: _Optional[str] = ..., failure_reason: _Optional[str] = ..., log_tail: _Optional[str] = ...) -> None: ...

class AttemptAccounting(_message.Message):
    __slots__ = ("status", "slurm_state", "exit_code", "submit_time", "start_time", "end_time", "queue_wait_seconds", "elapsed_seconds", "alloc_tres", "alloc_cpus", "alloc_memory_mb", "alloc_gpus", "gpu_type", "node_list", "total_cpu_seconds", "max_rss_bytes")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    SLURM_STATE_FIELD_NUMBER: _ClassVar[int]
    EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    SUBMIT_TIME_FIELD_NUMBER: _ClassVar[int]
    START_TIME_FIELD_NUMBER: _ClassVar[int]
    END_TIME_FIELD_NUMBER: _ClassVar[int]
    QUEUE_WAIT_SECONDS_FIELD_NUMBER: _ClassVar[int]
    ELAPSED_SECONDS_FIELD_NUMBER: _ClassVar[int]
    ALLOC_TRES_FIELD_NUMBER: _ClassVar[int]
    ALLOC_CPUS_FIELD_NUMBER: _ClassVar[int]
    ALLOC_MEMORY_MB_FIELD_NUMBER: _ClassVar[int]
    ALLOC_GPUS_FIELD_NUMBER: _ClassVar[int]
    GPU_TYPE_FIELD_NUMBER: _ClassVar[int]
    NODE_LIST_FIELD_NUMBER: _ClassVar[int]
    TOTAL_CPU_SECONDS_FIELD_NUMBER: _ClassVar[int]
    MAX_RSS_BYTES_FIELD_NUMBER: _ClassVar[int]
    status: str
    slurm_state: str
    exit_code: str
    submit_time: str
    start_time: str
    end_time: str
    queue_wait_seconds: int
    elapsed_seconds: int
    alloc_tres: str
    alloc_cpus: int
    alloc_memory_mb: int
    alloc_gpus: int
    gpu_type: str
    node_list: str
    total_cpu_seconds: float
    max_rss_bytes: int
    def __init__(self, status: _Optional[str] = ..., slurm_state: _Optional[str] = ..., exit_code: _Optional[str] = ..., submit_time: _Optional[str] = ..., start_time: _Optional[str] = ..., end_time: _Optional[str] = ..., queue_wait_seconds: _Optional[int] = ..., elapsed_seconds: _Optional[int] = ..., alloc_tres: _Optional[str] = ..., alloc_cpus: _Optional[int] = ..., alloc_memory_mb: _Optional[int] = ..., alloc_gpus: _Optional[int] = ..., gpu_type: _Optional[str] = ..., node_list: _Optional[str] = ..., total_cpu_seconds: _Optional[float] = ..., max_rss_bytes: _Optional[int] = ...) -> None: ...

class ExecutionLogRequest(_message.Message):
    __slots__ = ("execution_id", "offset", "limit", "stream", "rank")
    EXECUTION_ID_FIELD_NUMBER: _ClassVar[int]
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    STREAM_FIELD_NUMBER: _ClassVar[int]
    RANK_FIELD_NUMBER: _ClassVar[int]
    execution_id: str
    offset: int
    limit: int
    stream: str
    rank: int
    def __init__(self, execution_id: _Optional[str] = ..., offset: _Optional[int] = ..., limit: _Optional[int] = ..., stream: _Optional[str] = ..., rank: _Optional[int] = ...) -> None: ...

class ExecutionLog(_message.Message):
    __slots__ = ("execution_id", "exists", "data", "offset", "next_offset", "size", "slurm_job_id", "state", "terminal", "stream", "source")
    EXECUTION_ID_FIELD_NUMBER: _ClassVar[int]
    EXISTS_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    NEXT_OFFSET_FIELD_NUMBER: _ClassVar[int]
    SIZE_FIELD_NUMBER: _ClassVar[int]
    SLURM_JOB_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    TERMINAL_FIELD_NUMBER: _ClassVar[int]
    STREAM_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    execution_id: str
    exists: bool
    data: bytes
    offset: int
    next_offset: int
    size: int
    slurm_job_id: int
    state: str
    terminal: bool
    stream: str
    source: str
    def __init__(self, execution_id: _Optional[str] = ..., exists: _Optional[bool] = ..., data: _Optional[bytes] = ..., offset: _Optional[int] = ..., next_offset: _Optional[int] = ..., size: _Optional[int] = ..., slurm_job_id: _Optional[int] = ..., state: _Optional[str] = ..., terminal: _Optional[bool] = ..., stream: _Optional[str] = ..., source: _Optional[str] = ...) -> None: ...

class CancelExecutionResponse(_message.Message):
    __slots__ = ("outcome", "signalled", "execution")
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    SIGNALLED_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_FIELD_NUMBER: _ClassVar[int]
    outcome: str
    signalled: bool
    execution: ExecutionStatus
    def __init__(self, outcome: _Optional[str] = ..., signalled: _Optional[bool] = ..., execution: _Optional[_Union[ExecutionStatus, _Mapping]] = ...) -> None: ...

class ListExecutionsRequest(_message.Message):
    __slots__ = ("states", "limit", "created_after", "created_before", "page_token", "query", "slurm_job_id", "name", "partition", "submitter", "gpu_type", "environment_digest")
    STATES_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    CREATED_AFTER_FIELD_NUMBER: _ClassVar[int]
    CREATED_BEFORE_FIELD_NUMBER: _ClassVar[int]
    PAGE_TOKEN_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    SLURM_JOB_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARTITION_FIELD_NUMBER: _ClassVar[int]
    SUBMITTER_FIELD_NUMBER: _ClassVar[int]
    GPU_TYPE_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_DIGEST_FIELD_NUMBER: _ClassVar[int]
    states: _containers.RepeatedScalarFieldContainer[str]
    limit: int
    created_after: str
    created_before: str
    page_token: str
    query: str
    slurm_job_id: int
    name: str
    partition: str
    submitter: str
    gpu_type: str
    environment_digest: str
    def __init__(self, states: _Optional[_Iterable[str]] = ..., limit: _Optional[int] = ..., created_after: _Optional[str] = ..., created_before: _Optional[str] = ..., page_token: _Optional[str] = ..., query: _Optional[str] = ..., slurm_job_id: _Optional[int] = ..., name: _Optional[str] = ..., partition: _Optional[str] = ..., submitter: _Optional[str] = ..., gpu_type: _Optional[str] = ..., environment_digest: _Optional[str] = ...) -> None: ...

class ExecutionSummary(_message.Message):
    __slots__ = ("status", "stage", "owner_kind", "owner_user_id", "owner_name", "kind", "gpu", "nodes", "matched_attempt")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    STAGE_FIELD_NUMBER: _ClassVar[int]
    OWNER_KIND_FIELD_NUMBER: _ClassVar[int]
    OWNER_USER_ID_FIELD_NUMBER: _ClassVar[int]
    OWNER_NAME_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    GPU_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    MATCHED_ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    status: ExecutionStatus
    stage: str
    owner_kind: str
    owner_user_id: str
    owner_name: str
    kind: str
    gpu: int
    nodes: int
    matched_attempt: int
    def __init__(self, status: _Optional[_Union[ExecutionStatus, _Mapping]] = ..., stage: _Optional[str] = ..., owner_kind: _Optional[str] = ..., owner_user_id: _Optional[str] = ..., owner_name: _Optional[str] = ..., kind: _Optional[str] = ..., gpu: _Optional[int] = ..., nodes: _Optional[int] = ..., matched_attempt: _Optional[int] = ...) -> None: ...

class ListExecutionsResponse(_message.Message):
    __slots__ = ("executions", "next_page_token")
    EXECUTIONS_FIELD_NUMBER: _ClassVar[int]
    NEXT_PAGE_TOKEN_FIELD_NUMBER: _ClassVar[int]
    executions: _containers.RepeatedCompositeFieldContainer[ExecutionSummary]
    next_page_token: str
    def __init__(self, executions: _Optional[_Iterable[_Union[ExecutionSummary, _Mapping]]] = ..., next_page_token: _Optional[str] = ...) -> None: ...

class ListPartitionsRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class PartitionInfo(_message.Message):
    __slots__ = ("name", "is_default", "entitled", "cpus_per_node", "max_gpus", "max_nodes", "max_time")
    NAME_FIELD_NUMBER: _ClassVar[int]
    IS_DEFAULT_FIELD_NUMBER: _ClassVar[int]
    ENTITLED_FIELD_NUMBER: _ClassVar[int]
    CPUS_PER_NODE_FIELD_NUMBER: _ClassVar[int]
    MAX_GPUS_FIELD_NUMBER: _ClassVar[int]
    MAX_NODES_FIELD_NUMBER: _ClassVar[int]
    MAX_TIME_FIELD_NUMBER: _ClassVar[int]
    name: str
    is_default: bool
    entitled: bool
    cpus_per_node: int
    max_gpus: int
    max_nodes: int
    max_time: str
    def __init__(self, name: _Optional[str] = ..., is_default: _Optional[bool] = ..., entitled: _Optional[bool] = ..., cpus_per_node: _Optional[int] = ..., max_gpus: _Optional[int] = ..., max_nodes: _Optional[int] = ..., max_time: _Optional[str] = ...) -> None: ...

class ListPartitionsResponse(_message.Message):
    __slots__ = ("platform", "partitions")
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    PARTITIONS_FIELD_NUMBER: _ClassVar[int]
    platform: str
    partitions: _containers.RepeatedCompositeFieldContainer[PartitionInfo]
    def __init__(self, platform: _Optional[str] = ..., partitions: _Optional[_Iterable[_Union[PartitionInfo, _Mapping]]] = ...) -> None: ...

class ListGpuTypesRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class GpuTypeInfo(_message.Message):
    __slots__ = ("gpu_type", "partition", "default_partition", "architecture", "max_gpus_per_node", "max_gpus_per_project", "max_gpus", "project_gpus_in_use", "project_gpus_counted")
    GPU_TYPE_FIELD_NUMBER: _ClassVar[int]
    PARTITION_FIELD_NUMBER: _ClassVar[int]
    DEFAULT_PARTITION_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    MAX_GPUS_PER_NODE_FIELD_NUMBER: _ClassVar[int]
    MAX_GPUS_PER_PROJECT_FIELD_NUMBER: _ClassVar[int]
    MAX_GPUS_FIELD_NUMBER: _ClassVar[int]
    PROJECT_GPUS_IN_USE_FIELD_NUMBER: _ClassVar[int]
    PROJECT_GPUS_COUNTED_FIELD_NUMBER: _ClassVar[int]
    gpu_type: str
    partition: str
    default_partition: bool
    architecture: str
    max_gpus_per_node: int
    max_gpus_per_project: int
    max_gpus: int
    project_gpus_in_use: int
    project_gpus_counted: int
    def __init__(self, gpu_type: _Optional[str] = ..., partition: _Optional[str] = ..., default_partition: _Optional[bool] = ..., architecture: _Optional[str] = ..., max_gpus_per_node: _Optional[int] = ..., max_gpus_per_project: _Optional[int] = ..., max_gpus: _Optional[int] = ..., project_gpus_in_use: _Optional[int] = ..., project_gpus_counted: _Optional[int] = ...) -> None: ...

class ListGpuTypesResponse(_message.Message):
    __slots__ = ("platform", "inventory_version", "inventory_stale", "gpu_types")
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_VERSION_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_STALE_FIELD_NUMBER: _ClassVar[int]
    GPU_TYPES_FIELD_NUMBER: _ClassVar[int]
    platform: str
    inventory_version: int
    inventory_stale: bool
    gpu_types: _containers.RepeatedCompositeFieldContainer[GpuTypeInfo]
    def __init__(self, platform: _Optional[str] = ..., inventory_version: _Optional[int] = ..., inventory_stale: _Optional[bool] = ..., gpu_types: _Optional[_Iterable[_Union[GpuTypeInfo, _Mapping]]] = ...) -> None: ...

class GetProjectLimitsRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ProjectLimit(_message.Message):
    __slots__ = ("name", "limit", "scope", "source", "in_use")
    NAME_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    IN_USE_FIELD_NUMBER: _ClassVar[int]
    name: str
    limit: int
    scope: str
    source: str
    in_use: int
    def __init__(self, name: _Optional[str] = ..., limit: _Optional[int] = ..., scope: _Optional[str] = ..., source: _Optional[str] = ..., in_use: _Optional[int] = ...) -> None: ...

class ResourceUsage(_message.Message):
    __slots__ = ("active_runs", "cpus", "gpus")
    ACTIVE_RUNS_FIELD_NUMBER: _ClassVar[int]
    CPUS_FIELD_NUMBER: _ClassVar[int]
    GPUS_FIELD_NUMBER: _ClassVar[int]
    active_runs: int
    cpus: int
    gpus: int
    def __init__(self, active_runs: _Optional[int] = ..., cpus: _Optional[int] = ..., gpus: _Optional[int] = ...) -> None: ...

class GetProjectLimitsResponse(_message.Message):
    __slots__ = ("platform", "admission_policy", "limits", "usage", "platform_usage")
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    ADMISSION_POLICY_FIELD_NUMBER: _ClassVar[int]
    LIMITS_FIELD_NUMBER: _ClassVar[int]
    USAGE_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_USAGE_FIELD_NUMBER: _ClassVar[int]
    platform: str
    admission_policy: str
    limits: _containers.RepeatedCompositeFieldContainer[ProjectLimit]
    usage: ResourceUsage
    platform_usage: ResourceUsage
    def __init__(self, platform: _Optional[str] = ..., admission_policy: _Optional[str] = ..., limits: _Optional[_Iterable[_Union[ProjectLimit, _Mapping]]] = ..., usage: _Optional[_Union[ResourceUsage, _Mapping]] = ..., platform_usage: _Optional[_Union[ResourceUsage, _Mapping]] = ...) -> None: ...

class FileSet(_message.Message):
    __slots__ = ("file_set_id", "project_id", "kind", "state", "files", "bytes", "pages", "manifest_bytes", "created_at", "label", "manifest_sha256", "kept", "expires_at")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    PROJECT_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    BYTES_FIELD_NUMBER: _ClassVar[int]
    PAGES_FIELD_NUMBER: _ClassVar[int]
    MANIFEST_BYTES_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    MANIFEST_SHA256_FIELD_NUMBER: _ClassVar[int]
    KEPT_FIELD_NUMBER: _ClassVar[int]
    EXPIRES_AT_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    project_id: str
    kind: str
    state: str
    files: int
    bytes: int
    pages: int
    manifest_bytes: int
    created_at: str
    label: str
    manifest_sha256: str
    kept: bool
    expires_at: str
    def __init__(self, file_set_id: _Optional[str] = ..., project_id: _Optional[str] = ..., kind: _Optional[str] = ..., state: _Optional[str] = ..., files: _Optional[int] = ..., bytes: _Optional[int] = ..., pages: _Optional[int] = ..., manifest_bytes: _Optional[int] = ..., created_at: _Optional[str] = ..., label: _Optional[str] = ..., manifest_sha256: _Optional[str] = ..., kept: _Optional[bool] = ..., expires_at: _Optional[str] = ...) -> None: ...

class CreateFileSetRequest(_message.Message):
    __slots__ = ("kind", "label")
    KIND_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    kind: str
    label: str
    def __init__(self, kind: _Optional[str] = ..., label: _Optional[str] = ...) -> None: ...

class GetFileSetRequest(_message.Message):
    __slots__ = ("file_set_id",)
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    def __init__(self, file_set_id: _Optional[str] = ...) -> None: ...

class PutFileSetPageRequest(_message.Message):
    __slots__ = ("file_set_id", "data")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    data: bytes
    def __init__(self, file_set_id: _Optional[str] = ..., data: _Optional[bytes] = ...) -> None: ...

class FileRecord(_message.Message):
    __slots__ = ("place", "path", "size", "sha256")
    PLACE_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    SIZE_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    place: int
    path: str
    size: int
    sha256: str
    def __init__(self, place: _Optional[int] = ..., path: _Optional[str] = ..., size: _Optional[int] = ..., sha256: _Optional[str] = ...) -> None: ...

class FileLink(_message.Message):
    __slots__ = ("place", "path", "size", "sha256", "url", "headers")
    class HeadersEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PLACE_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    SIZE_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    URL_FIELD_NUMBER: _ClassVar[int]
    HEADERS_FIELD_NUMBER: _ClassVar[int]
    place: int
    path: str
    size: int
    sha256: str
    url: str
    headers: _containers.ScalarMap[str, str]
    def __init__(self, place: _Optional[int] = ..., path: _Optional[str] = ..., size: _Optional[int] = ..., sha256: _Optional[str] = ..., url: _Optional[str] = ..., headers: _Optional[_Mapping[str, str]] = ...) -> None: ...

class GetFileSetUploadLinksRequest(_message.Message):
    __slots__ = ("file_set_id", "number", "after")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    NUMBER_FIELD_NUMBER: _ClassVar[int]
    AFTER_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    number: int
    after: int
    def __init__(self, file_set_id: _Optional[str] = ..., number: _Optional[int] = ..., after: _Optional[int] = ...) -> None: ...

class FileSetLinks(_message.Message):
    __slots__ = ("links", "next_after")
    LINKS_FIELD_NUMBER: _ClassVar[int]
    NEXT_AFTER_FIELD_NUMBER: _ClassVar[int]
    links: _containers.RepeatedCompositeFieldContainer[FileLink]
    next_after: int
    def __init__(self, links: _Optional[_Iterable[_Union[FileLink, _Mapping]]] = ..., next_after: _Optional[int] = ...) -> None: ...

class GetFileSetMissingFilesRequest(_message.Message):
    __slots__ = ("file_set_id", "number")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    NUMBER_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    number: int
    def __init__(self, file_set_id: _Optional[str] = ..., number: _Optional[int] = ...) -> None: ...

class FileSetFiles(_message.Message):
    __slots__ = ("files",)
    FILES_FIELD_NUMBER: _ClassVar[int]
    files: _containers.RepeatedCompositeFieldContainer[FileRecord]
    def __init__(self, files: _Optional[_Iterable[_Union[FileRecord, _Mapping]]] = ...) -> None: ...

class SealFileSetRequest(_message.Message):
    __slots__ = ("file_set_id", "manifest_sha256", "kept")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    MANIFEST_SHA256_FIELD_NUMBER: _ClassVar[int]
    KEPT_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    manifest_sha256: str
    kept: bool
    def __init__(self, file_set_id: _Optional[str] = ..., manifest_sha256: _Optional[str] = ..., kept: _Optional[bool] = ...) -> None: ...

class FileSetList(_message.Message):
    __slots__ = ("file_sets", "next_after", "held_bytes")
    FILE_SETS_FIELD_NUMBER: _ClassVar[int]
    NEXT_AFTER_FIELD_NUMBER: _ClassVar[int]
    HELD_BYTES_FIELD_NUMBER: _ClassVar[int]
    file_sets: _containers.RepeatedCompositeFieldContainer[FileSet]
    next_after: str
    held_bytes: int
    def __init__(self, file_sets: _Optional[_Iterable[_Union[FileSet, _Mapping]]] = ..., next_after: _Optional[str] = ..., held_bytes: _Optional[int] = ...) -> None: ...

class ListFileSetsRequest(_message.Message):
    __slots__ = ("after",)
    AFTER_FIELD_NUMBER: _ClassVar[int]
    after: str
    def __init__(self, after: _Optional[str] = ...) -> None: ...

class FileSetPages(_message.Message):
    __slots__ = ("page_sha256",)
    PAGE_SHA256_FIELD_NUMBER: _ClassVar[int]
    page_sha256: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, page_sha256: _Optional[_Iterable[str]] = ...) -> None: ...

class GetFileSetPagesRequest(_message.Message):
    __slots__ = ("file_set_id",)
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    def __init__(self, file_set_id: _Optional[str] = ...) -> None: ...

class GetFileSetDownloadLinksRequest(_message.Message):
    __slots__ = ("file_set_id", "number", "after")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    NUMBER_FIELD_NUMBER: _ClassVar[int]
    AFTER_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    number: int
    after: int
    def __init__(self, file_set_id: _Optional[str] = ..., number: _Optional[int] = ..., after: _Optional[int] = ...) -> None: ...

class SetFileSetKeptRequest(_message.Message):
    __slots__ = ("file_set_id", "kept")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    KEPT_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    kept: bool
    def __init__(self, file_set_id: _Optional[str] = ..., kept: _Optional[bool] = ...) -> None: ...

class GetProjectFileDaysRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ProjectFileDays(_message.Message):
    __slots__ = ("retention_days", "own")
    RETENTION_DAYS_FIELD_NUMBER: _ClassVar[int]
    OWN_FIELD_NUMBER: _ClassVar[int]
    retention_days: int
    own: bool
    def __init__(self, retention_days: _Optional[int] = ..., own: _Optional[bool] = ...) -> None: ...

class DeleteFileSetRequest(_message.Message):
    __slots__ = ("file_set_id", "remove_names")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    REMOVE_NAMES_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    remove_names: bool
    def __init__(self, file_set_id: _Optional[str] = ..., remove_names: _Optional[bool] = ...) -> None: ...

class GetFileSetFilesRequest(_message.Message):
    __slots__ = ("file_set_id", "number")
    FILE_SET_ID_FIELD_NUMBER: _ClassVar[int]
    NUMBER_FIELD_NUMBER: _ClassVar[int]
    file_set_id: str
    number: int
    def __init__(self, file_set_id: _Optional[str] = ..., number: _Optional[int] = ...) -> None: ...

class FileSetFilesPage(_message.Message):
    __slots__ = ("files", "next_number")
    FILES_FIELD_NUMBER: _ClassVar[int]
    NEXT_NUMBER_FIELD_NUMBER: _ClassVar[int]
    files: _containers.RepeatedCompositeFieldContainer[FileRecord]
    next_number: int
    def __init__(self, files: _Optional[_Iterable[_Union[FileRecord, _Mapping]]] = ..., next_number: _Optional[int] = ...) -> None: ...
