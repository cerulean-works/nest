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
    __slots__ = ("execution_id", "state", "acknowledgement", "attempt", "slurm_job_id", "slurm_state", "platform", "error_kind", "error_message", "cancel_requested", "evidence", "terminal", "created_at", "updated_at", "exit_code_known", "exit_code", "exit_signal", "outcome", "python_version", "function", "runtime_digest", "accounting", "stage", "environment_build", "observed_gpu_type", "observed_slurm", "placement", "package_download", "rebuild_notice")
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
    package_download: PackageDownload
    rebuild_notice: RebuildNotice
    def __init__(self, execution_id: _Optional[str] = ..., state: _Optional[str] = ..., acknowledgement: _Optional[str] = ..., attempt: _Optional[int] = ..., slurm_job_id: _Optional[int] = ..., slurm_state: _Optional[str] = ..., platform: _Optional[str] = ..., error_kind: _Optional[str] = ..., error_message: _Optional[str] = ..., cancel_requested: _Optional[bool] = ..., evidence: _Optional[str] = ..., terminal: _Optional[bool] = ..., created_at: _Optional[str] = ..., updated_at: _Optional[str] = ..., exit_code_known: _Optional[bool] = ..., exit_code: _Optional[int] = ..., exit_signal: _Optional[int] = ..., outcome: _Optional[str] = ..., python_version: _Optional[str] = ..., function: _Optional[_Union[FunctionName, _Mapping]] = ..., runtime_digest: _Optional[str] = ..., accounting: _Optional[_Union[AttemptAccounting, _Mapping]] = ..., stage: _Optional[str] = ..., environment_build: _Optional[_Union[EnvironmentBuild, _Mapping]] = ..., observed_gpu_type: _Optional[str] = ..., observed_slurm: _Optional[_Union[ObservedSlurm, _Mapping]] = ..., placement: _Optional[_Union[PartitionPlacement, _Mapping]] = ..., package_download: _Optional[_Union[PackageDownload, _Mapping]] = ..., rebuild_notice: _Optional[_Union[RebuildNotice, _Mapping]] = ...) -> None: ...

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
    __slots__ = ("states", "limit", "created_after", "created_before", "page_token", "query", "slurm_job_id", "name", "partition", "submitter")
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
    def __init__(self, states: _Optional[_Iterable[str]] = ..., limit: _Optional[int] = ..., created_after: _Optional[str] = ..., created_before: _Optional[str] = ..., page_token: _Optional[str] = ..., query: _Optional[str] = ..., slurm_job_id: _Optional[int] = ..., name: _Optional[str] = ..., partition: _Optional[str] = ..., submitter: _Optional[str] = ...) -> None: ...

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
