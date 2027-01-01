/**
 * A Project's Executions, as `/api/projects/<id>/executions` and below answer them (see
 * `auth.executions_api`). The server decides every read and change; these only say it plainly.
 */

import type { StateTone } from '@cerulean-works/ui';
import { get, isRecord } from './api.ts';
import { formatLocale, gap } from './i18n.ts';
import { parseInterconnectReport, type InterconnectReport } from './interconnect.ts';
import { m } from './paraglide/messages.js';

export const STATES = [
	'PREPARING',
	'QUEUED',
	'RUNNING',
	'SUCCEEDED',
	'FAILED',
	'CANCELLED',
	'UNKNOWN'
] as const;
export type State = (typeof STATES)[number];

/** Rows a listing page asks for. */
export const PAGE_SIZE = 50;

/**
 * The CI access a service principal's run came from. `request_id` (for the link) and, on one
 * run, `run_id` and `sha` are given only to those who may see the Project's CI access.
 */
export interface CISubmitter {
	repository: string;
	workflow: string;
	ref: string;
	request_id: string | null;
	requested_by?: string | null;
	approved_by?: string | null;
	run_id?: string | null;
	sha?: string | null;
}

export interface Owner {
	kind: 'user' | 'service';
	user_id: string | null;
	name: string | null;
	ci?: CISubmitter | null;
}

/** The job's shape as resolved (or requested): only what the server shows. */
export interface Resources {
	cpu?: number;
	gpu?: number;
	gpu_type?: string;
	nodes?: number;
	partition?: string;
	time?: string;
	memory?: string;
	job_name?: string;
}

/** The called function's Python name, as the SDK sent it; `null` when not recorded. */
export interface FunctionName {
	module: string;
	qualname: string;
}

export interface ExecutionRow {
	execution_id: string;
	kind: 'execution' | 'batch';
	detached: boolean;
	state: State;
	stage: string;
	terminal: boolean;
	slurm_job_id: number | null;
	error_kind: string | null;
	cancel_requested: boolean;
	created_at: string | null;
	submitted_at: string | null;
	finished_at: string | null;
	resources: Resources;
	function: FunctionName | null;
	python_version: string | null;
	owner: Owner | null;
	mine: boolean;
	/** The latest attempt's number; null for a run from before attempts were numbered. */
	attempt: number | null;
	/**
	 * The attempt whose job ID a job ID search matched (0: none), as the run search reports it
	 * (#491). `attempt` is the latest one.
	 */
	matched_attempt: number;
}

/**
 * The download of a waiting run's packages, on a Platform whose compute nodes have no network.
 * `files` and `bytes` are the totals, null until they are known.
 */
export interface PackageDownload {
	/** `waiting`, `downloading` or `checking`; a newer server may send another. */
	phase: string;
	files: number | null;
	files_done: number;
	bytes: number | null;
	bytes_done: number;
}

/**
 * That an attempt's environment works but can't be built again on its Platform (#435). `names`
 * are part of the run's output: null for whoever may not read it.
 */
export interface RebuildNotice {
	packages: number;
	names: string[] | null;
}

/** What `readExecution` leaves in place of a value that has another shape than Nest sends. */
export type Malformed = 'malformed';

export interface ExecutionList {
	platform: string;
	executions: ExecutionRow[];
	next_page_token: string | null;
	/** `platform_not_granted`: the Project may not run on this Controller's Platform, so none are listed. */
	reason: 'platform_not_granted' | null;
}

/**
 * An attempt's environment build step, as Nest recorded it: a cache hit (no build job), or a
 * build job of its own (`env-<job>.out`). `null` on an attempt without an environment, or
 * one from before Nest recorded builds.
 */
export interface EnvironmentBuild {
	source: 'cache_hit' | 'build';
	state: 'pending' | 'running' | 'succeeded' | 'failed';
	slurm_job_id: number | null;
	environment_id: string;
	queued_at: string | null;
	started_at: string | null;
	finished_at: string | null;
	failure_reason: string | null;
	/** A failed build's last log lines, sanitized by the Controller (#234); null when not read. */
	log_tail?: string | null;
}

export interface Attempt {
	attempt: number;
	state: State;
	stage: string;
	slurm_job_id: number | null;
	slurm_state: string | null;
	error_kind: string | null;
	error_message: string | null;
	created_at: string | null;
	sbatch_started_at: string | null;
	/** When the Controller passed its fence for the worker's `sbatch` (submission began, not proof Slurm accepted a job); null for older records, never estimated. */
	worker_sbatch_at?: string | null;
	submitted_at: string | null;
	finished_at: string | null;
	cancel_requested_at: string | null;
	cancel_signalled_at: string | null;
	nodes: string[];
	environment_digest: string | null;
	runtime_digest: string | null;
	source_digest: string | null;
	worker_protocol: number | null;
	function: FunctionName | null;
	python_version: string | null;
	resources: Resources;
	environment_build: EnvironmentBuild | null;
	accounting: Accounting | null;
	/**
	 * The attempt's validated interconnect preflight report (migration 0056), `null` when none
	 * was stored; absent from an older Controller. Metadata under `run.read`.
	 */
	interconnect?: InterconnectReport | null;
	/** How far the packages the attempt waits for are (#435); null when it waits for none. */
	package_download: PackageDownload | Malformed | null;
	rebuild_notice: RebuildNotice | Malformed | null;
}

/**
 * Shape-checks every attempt's interconnect preflight report, leaving a malformed one out.
 * Extra fields (including legacy sensitive ones) are never passed on to the page.
 */
export function withInterconnectShape(detail: ExecutionDetail): ExecutionDetail {
	return {
		...detail,
		attempts: detail.attempts.map((attempt) => ({
			...attempt,
			interconnect: parseInterconnectReport(attempt.interconnect)
		}))
	};
}

/**
 * An attempt's Slurm accounting, as Nest's collector stored it after the job ended. Every value
 * Slurm didn't report is null, never zero. The Slurm account and HPC user are never sent.
 */
export interface Accounting {
	status: 'pending' | 'recorded' | 'unavailable';
	slurm_state: string | null;
	exit_code: string | null;
	submit_time: string | null;
	start_time: string | null;
	end_time: string | null;
	queue_wait_seconds: number | null;
	elapsed_seconds: number | null;
	alloc_tres: string | null;
	alloc_cpus: number | null;
	alloc_memory_mb: number | null;
	alloc_gpus: number | null;
	gpu_type: string | null;
	node_list: string | null;
	total_cpu_seconds: number | null;
	max_rss_bytes: number | null;
}

/** CPUs allocated, and how many were busy on average (TotalCPU ÷ run time) when both are known. */
export function cpuUse(a: Accounting): string {
	if (a.alloc_cpus === null) return m.exec_cpus_not_reported();
	const allocated = m.exec_cpus_allocated({ count: number(a.alloc_cpus) });
	if (a.total_cpu_seconds === null || !a.elapsed_seconds) return allocated;
	const busy = a.total_cpu_seconds / a.elapsed_seconds;
	const shown = number(busy, 1);
	if (!a.alloc_cpus) return m.exec_cpus_busy({ allocated, busy: shown });
	const share = new Intl.NumberFormat(formatLocale(), { style: 'percent' }).format(
		busy / a.alloc_cpus
	);
	return m.exec_cpus_busy_share({ allocated, busy: shown, share });
}

/** Memory allocated, and the largest resident set Slurm measured (MaxRSS) when reported. */
export function memoryUse(a: Accounting): string {
	const allocated =
		a.alloc_memory_mb === null
			? null
			: m.exec_memory_allocated({ size: memory(a.alloc_memory_mb * 1024 * 1024) });
	const peak =
		a.max_rss_bytes === null ? null : m.exec_memory_peak({ size: memory(a.max_rss_bytes) });
	return [allocated, peak].filter(Boolean).join(' · ') || m.exec_cpus_not_reported();
}

/** GPUs allocated, such as "2 × a100", from AllocTRES. */
export function gpuUse(a: Accounting): string {
	if (a.alloc_gpus === null) return m.exec_gpus_none();
	return a.gpu_type ? `${number(a.alloc_gpus)} × ${a.gpu_type}` : number(a.alloc_gpus);
}

/** A memory size, as "512 MiB" or "1.5 GiB". */
export function memory(n: number): string {
	if (n >= 1024 ** 3) return `${number(n / 1024 ** 3, 1)} GiB`;
	return bytes(n);
}

export interface ExecutionDetail {
	execution: ExecutionRow & {
		acknowledgement: string;
		evidence: string;
		slurm_state: string | null;
		error_message: string | null;
		exit_code: number | null;
		exit_signal: number | null;
		outcome: string | null;
		updated_at: string | null;
		/**
		 * Why a finished run failed when its Platform's compute nodes have no network and its recorded
		 * failure is a network error or a build whose offline sync failed (#435); null otherwise, and
		 * for a caller who may not read the run's output. Absent from an older server.
		 */
		failure_hint?: string | null;
		/** The latest attempt's. */
		package_download: PackageDownload | Malformed | null;
	};
	/** Whether the run's Platform's compute nodes reach the network (#435). Absent from an older server. */
	compute_network?: 'full' | 'none';
	attempts: Attempt[];
	/**
	 * `read_output`: the submitter or a Project admin may read the output. `read_worker_log` and
	 * `build_log`: a platform administrator with any Project role may read the worker log and the
	 * environment build log, whether or not they may read the output.
	 */
	permissions: {
		read_output: boolean;
		read_worker_log: boolean;
		cancel: boolean;
		build_log: boolean;
		/**
		 * Why the worker log tab, and the build log tab with it unless `build_log`, is left out, as
		 * the routes refuse: `platform_admin_required`, `scope`, or `role` (the worker log of a run
		 * from before worker protocol 7 may hold its output or error text). `null` when offered.
		 */
		platform_logs_refused: string | null;
	};
	output: {
		log: 'available' | 'batch';
		/** Whether the latest attempt keeps the function's output apart from the worker log. */
		separated: boolean;
		distributed: boolean;
		result: 'available' | 'pending' | 'none';
	};
}

const isCount = (value: unknown): value is number =>
	Number.isSafeInteger(value) && Number(value) >= 0;

const isTotal = (value: unknown): value is number | null => value === null || isCount(value);

/** A `package_download` as the server sent it; null when there is none, as from an older server. */
export function checkDownload(value: unknown): PackageDownload | Malformed | null {
	if (value === undefined || value === null) return null;
	if (!isRecord(value)) return 'malformed';
	const { phase, files, files_done, bytes, bytes_done } = value;
	if (typeof phase !== 'string') return 'malformed';
	if (!isTotal(files) || !isTotal(bytes)) return 'malformed';
	if (!isCount(files_done) || !isCount(bytes_done)) return 'malformed';
	return { phase, files, files_done, bytes, bytes_done };
}

/** A `rebuild_notice` as the server sent it; null when there is none. */
export function checkNotice(value: unknown): RebuildNotice | Malformed | null {
	if (value === undefined || value === null) return null;
	if (!isRecord(value)) return 'malformed';
	const { packages, names } = value;
	if (!isCount(packages) || packages === 0) return 'malformed';
	if (names === null) return { packages, names };
	if (!Array.isArray(names) || !names.every((name) => typeof name === 'string')) return 'malformed';
	return { packages, names };
}

/**
 * A run with its state asked now. The only place that reads one, so that its package fields are
 * checked once: whatever they hold, the rest of the page works.
 */
export async function readExecution(
	path: string,
	fetch: typeof globalThis.fetch = globalThis.fetch,
	timeoutMs?: number
): Promise<ExecutionDetail> {
	const detail = await get<ExecutionDetail>(path, fetch, timeoutMs);
	const { execution, attempts } = detail;
	if (isRecord(execution)) execution.package_download = checkDownload(execution.package_download);
	for (const attempt of attempts) {
		attempt.package_download = checkDownload(attempt.package_download);
		attempt.rebuild_notice = checkNotice(attempt.rebuild_notice);
	}
	return detail;
}

/** `output`: what the function wrote to stdout and stderr. `worker`: the whole worker job log. */
export type LogStream = 'output' | 'worker';

export interface ExecutionLog {
	status:
		'available' | 'not_started' | 'cache_hit' | 'not_yet_written' | 'missing' | 'not_separated';
	/** `build` for an environment build's log (#288). */
	stream: LogStream | 'build';
	rank: number | null;
	text: string;
	offset: number;
	size: number;
	truncated: boolean;
	limit: number;
	/** The run's state; for the build log, the build's (`EnvironmentBuild.state`). */
	state: string;
	terminal: boolean;
	slurm_job_id: number | null;
}

export interface CancelOutcome {
	outcome: 'CANCELLED' | 'CANCEL_REQUESTED' | 'ALREADY_FINAL';
	signalled: boolean;
	state: State;
	terminal: boolean;
}

/**
 * Who submitted a run, in words: "You", a member's name, "CI · owner/name (workflow.yml)" for
 * approved CI access, or a service principal's operator-given name ("Service" without one).
 */
export function submitter(row: Pick<ExecutionRow, 'mine' | 'owner'>): string {
	if (row.mine) return m.exec_submitter_you();
	const owner = row.owner;
	if (!owner) return '—';
	if (owner.kind === 'service') {
		if (owner.ci)
			return m.exec_submitter_ci({ repository: owner.ci.repository, workflow: owner.ci.workflow });
		return owner.name || m.exec_submitter_service();
	}
	return owner.name || m.exec_submitter_former();
}

/**
 * Who requested and approved CI access, as far as the server names them. A name it doesn't give
 * (no longer a member, or no display name) is said as not shown, never guessed.
 */
export function accessPeople(ci: Pick<CISubmitter, 'requested_by' | 'approved_by'>): string {
	const requested = ci.requested_by;
	const approved = ci.approved_by;
	if (requested && approved) return m.exec_access_both({ requested, approved });
	if (requested) return m.exec_access_requested({ requested });
	if (approved) return m.exec_access_approved({ approved });
	return '';
}

/** The pinned branch or tag of CI access, as "main" or "tag v1.2". */
export function refLabel(ref: string): string {
	if (ref.startsWith('refs/heads/')) return ref.slice('refs/heads/'.length);
	if (ref.startsWith('refs/tags/')) return m.exec_ref_tag({ tag: ref.slice('refs/tags/'.length) });
	return ref;
}

/** A state's dot, as a StateMark's state: finished, failed, in progress, or not known. */
export function toneOf(state: string): StateTone {
	if (state === 'SUCCEEDED') return 'finished';
	if (state === 'FAILED') return 'failed';
	if (state === 'UNKNOWN') return 'preempting';
	if (state === 'CANCELLED') return 'idle';
	return 'running';
}

/** A state in words. `UNKNOWN` is said as it is: Nest never guesses an outcome. */
export function stateLabel(state: string, cancelRequested = false): string {
	const words: Record<string, () => string> = {
		PREPARING: m.state_preparing,
		QUEUED: m.state_queued,
		RUNNING: m.state_running,
		SUCCEEDED: m.state_succeeded,
		FAILED: m.state_failed,
		CANCELLED: m.state_cancelled,
		UNKNOWN: m.state_unknown
	};
	const text = Object.hasOwn(words, state) ? words[state]() : state;
	return cancelRequested && !['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(state)
		? m.state_cancel_requested({ state: text })
		: text;
}

const STAGES: Record<string, () => string> = {
	preparing: m.stage_preparing,
	downloading_packages: m.stage_downloading_packages,
	environment_build: m.stage_environment_build,
	staging: m.stage_staging,
	submitting: m.stage_submitting
};

/** A live run's stage, said plainly; one this Console doesn't know, as the server names it. */
export const stageLabel = (stage: string): string =>
	Object.hasOwn(STAGES, stage) ? STAGES[stage]() : stage;

/** To the nearest, an exact half to the even digit, as Python's `format` rounds. */
function rounded(value: number, digits: 0 | 1): string {
	const scale = 10 ** digits;
	const half = 0.5 / 2 ** digits;
	const tie = value % (2 * half) === half;
	return number(
		tie ? (2 * Math.round((value * scale) / 2)) / scale : Number(value.toFixed(digits)),
		digits
	);
}

/** A download's size as the CLI gives it (`package_status._amount`), as package indexes do:
 * decimal units, "312 MB" or "1.2 GB". A log's size is `bytes`. */
export function downloadSize(n: number): string {
	if (n < 1_000_000) return `${number(Math.floor(n / 1000))} kB`;
	if (n < 999_500_000) return `${rounded(n / 1e6, 0)} MB`;
	return `${rounded(n / 1e9, 1)} GB`;
}

/** A run's or attempt's stage. While its packages wait or are checked, that in its place. */
export function stageText(row: {
	stage: string;
	package_download: PackageDownload | Malformed | null;
}): string {
	const download = row.package_download;
	if (row.stage !== 'downloading_packages' || !download) return stageLabel(row.stage);
	if (download === 'malformed') return m.exec_package_other();
	if (download.phase === 'checking') return m.exec_package_checking();
	if (!['waiting', 'downloading'].includes(download.phase)) return m.exec_package_other();
	if (download.phase === 'waiting' || download.files === null) return m.exec_package_waiting();
	return stageLabel(row.stage);
}

/** How far a run's download is; empty while there is nothing to count. */
export function packageProgress(download: PackageDownload | Malformed | null): string {
	if (!download || download === 'malformed') return '';
	const { phase, files, files_done, bytes, bytes_done } = download;
	if (phase !== 'downloading' || files === null) return '';
	if (bytes !== null)
		return m.exec_package_bytes({ done: downloadSize(bytes_done), total: downloadSize(bytes) });
	return (files === 1 ? m.exec_package_files_one : m.exec_package_files_other)({
		done: number(files_done),
		total: number(files)
	});
}

/** Most package names a notice shows until every one is asked for. */
const SHOWN_NAMES = 5;

/** Whether the notice has names it shows only when asked. */
export const hidesNames = (notice: RebuildNotice | Malformed): boolean =>
	notice !== 'malformed' && (notice.names?.length ?? 0) > SHOWN_NAMES;

/** The notice that an environment can't be built again, with every name when `all`. */
export function rebuildText(notice: RebuildNotice | Malformed, all = false): string {
	if (notice === 'malformed') return m.exec_rebuild_malformed();
	const one = notice.packages === 1;
	if (!notice.names?.length) {
		const count = number(notice.packages);
		const text = (one ? m.exec_rebuild_count_one : m.exec_rebuild_count_other)({ count });
		if (notice.names !== null) return text;
		const who = one ? m.exec_rebuild_withheld_one() : m.exec_rebuild_withheld_other();
		return text + gap(text) + who;
	}
	const shown = all ? notice.names : notice.names.slice(0, SHOWN_NAMES);
	const names = shown.join(m.exec_rebuild_separator());
	const rest = Math.max(notice.packages, notice.names.length) - shown.length;
	if (rest) return m.exec_rebuild_names_more({ names, rest: number(rest) });
	return (one ? m.exec_rebuild_names_one : m.exec_rebuild_names_other)({ names });
}

/** Where a state comes from (`ExecutionStatus.evidence`). */
const EVIDENCE: Record<string, () => string> = {
	current: m.evidence_current,
	recorded: m.evidence_recorded,
	unavailable: m.evidence_unavailable,
	user_session_required: m.evidence_user_session_required,
	other_platform: m.evidence_other_platform
};

/** Where a run's state came from, said plainly; an unknown one as the server names it. */
export const evidenceLabel = (evidence: string): string =>
	Object.hasOwn(EVIDENCE, evidence) ? EVIDENCE[evidence]() : evidence;

/** A span of time, as "3 s", "4 min 05 s" or "2 h 03 min". */
export function span(ms: number): string {
	if (!Number.isFinite(ms) || ms < 0) return '—';
	const s = Math.floor(ms / 1000);
	if (s < 60) return m.unit_seconds({ s: String(s) });
	const min = Math.floor(s / 60);
	const pad = (n: number) => String(n).padStart(2, '0');
	if (min < 60) return m.unit_minutes_seconds({ m: String(min), s: pad(s % 60) });
	const h = Math.floor(min / 60);
	if (h < 48) return m.unit_hours_minutes({ h: String(h), m: pad(min % 60) });
	return m.unit_days_hours({ d: String(Math.floor(h / 24)), h: String(h % 24) });
}

/**
 * From acceptance to the end, or until now while it runs. Slurm's own start time isn't recorded,
 * so this includes any time in the queue.
 */
export function elapsed(
	row: Pick<ExecutionRow, 'created_at' | 'finished_at' | 'terminal'>,
	now = Date.now()
): string {
	if (!row.created_at) return '—';
	const start = new Date(row.created_at).getTime();
	if (row.finished_at) return span(new Date(row.finished_at).getTime() - start);
	return row.terminal ? '—' : span(now - start);
}

/** The shape without its partition (the one part with no bound on its length), as "4 CPU · 2 × A100". */
export function shapeCore(r: Resources): string {
	const parts: string[] = [];
	if (r.cpu) parts.push(m.exec_shape_cpu({ count: number(r.cpu) }));
	if (r.gpu)
		parts.push(
			r.gpu_type ? `${number(r.gpu)} × ${r.gpu_type}` : m.exec_shape_gpu({ count: number(r.gpu) })
		);
	if (r.nodes && r.nodes > 1) parts.push(m.exec_shape_nodes({ count: number(r.nodes) }));
	return parts.join(' · ');
}

/** The shape in one line, such as "4 CPU · 2 × A100 · 2 nodes · gpu". */
export function shape(r: Resources): string {
	return [shapeCore(r), r.partition].filter(Boolean).join(' · ') || '—';
}

/** A byte count, as "812 B", "64.0 KiB" or "1.5 MiB". */
export function bytes(n: number): string {
	if (n < 1024) return `${number(n)} B`;
	if (n < 1024 * 1024) return `${number(n / 1024, 1)} KiB`;
	return `${number(n / (1024 * 1024), 1)} MiB`;
}

/**
 * Why there is no log text to show. A run that ended is never told its log is still
 * coming: one that ended before Slurm had a job never gets a log, and one whose job
 * ended leaves no file when the job never wrote one or the file was removed since.
 */
export function noLog(log: Pick<ExecutionLog, 'status' | 'terminal'>, workerLog = false): string {
	if (log.status === 'cache_hit') return m.exec_no_log_cache_hit();
	if (log.status === 'not_separated') {
		return workerLog ? m.exec_no_log_not_separated_worker() : m.exec_no_log_not_separated();
	}
	if (log.status === 'not_started') {
		return log.terminal ? m.exec_no_log_not_started_ended() : m.exec_no_log_not_started();
	}
	if (log.status === 'not_yet_written' && !log.terminal) return m.exec_no_log_not_yet_written();
	return m.exec_no_log_missing();
}

/**
 * The environment build as one timeline step: a cache hit, built in N, failed with its reason,
 * or still queued or running. A build whose attempt ended without its outcome (`ended`) is said
 * to be unknown, never guessed.
 */
export function buildStep(
	b: EnvironmentBuild,
	ended: boolean,
	now = Date.now()
): { at: string | null; text: string; tone: StateTone } {
	const job = b.slurm_job_id ? m.exec_step_job({ id: String(b.slurm_job_id) }) : '';
	if (b.source === 'cache_hit')
		return { at: b.queued_at, text: m.exec_step_env_cache_hit(), tone: 'finished' };
	const from = b.started_at ?? b.queued_at;
	const took = (end: number) => (from ? span(end - new Date(from).getTime()) : '—');
	if (b.state === 'succeeded')
		return {
			at: b.finished_at,
			text: m.exec_step_env_built({
				took: b.finished_at ? took(new Date(b.finished_at).getTime()) : '—',
				job
			}),
			tone: 'finished'
		};
	if (b.state === 'failed')
		return {
			at: b.finished_at,
			text: b.failure_reason
				? m.exec_step_env_failed_reason({ job, reason: b.failure_reason })
				: m.exec_step_env_failed({ job }),
			tone: 'failed'
		};
	if (ended)
		return {
			at: null,
			text:
				b.state === 'running'
					? m.exec_step_env_unknown_running({ job })
					: m.exec_step_env_unknown_queued({ job }),
			tone: 'preempting'
		};
	if (b.state === 'running')
		return {
			at: b.started_at,
			text: m.exec_step_env_running({ took: took(now), job }),
			tone: 'running'
		};
	return {
		at: b.queued_at,
		text: b.slurm_job_id ? m.exec_step_env_submitted({ job }) : m.exec_step_env_pending(),
		tone: 'running'
	};
}

/** A `datetime-local` input's value, in the browser's zone. */
const LOCAL_TIME = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/;
/** An instant, as the page URL carries one: ISO 8601 with a UTC offset or `Z`. */
const ABSOLUTE_TIME =
	/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:\d{2})$/;

/** Whether the calendar has this date, whatever any zone does that day. */
function isDate(year: number, month: number, day: number): boolean {
	const date = new Date(Date.UTC(year, month - 1, day));
	return (
		date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day
	);
}

/**
 * A time entered in the browser's zone, as an absolute instant (ISO 8601, RFC 3339). The offset
 * is the one in force on that date, so a time either side of a daylight-saving change is kept
 * apart. A time the clocks show twice, as they go back, is the earlier instant as a start and
 * the later one as an end, so the range leaves out no run; a time they skip, as they go forward,
 * is the first one they do show. `''` or a value that isn't a date and time gives undefined.
 */
export function localToIso(value: string, side: 'from' | 'to' = 'from'): string | undefined {
	const parts = LOCAL_TIME.exec(value);
	if (!parts) return undefined;
	const [year, month, day, hour, minute] = parts.slice(1).map(Number);
	if (hour > 23 || minute > 59 || !isDate(year, month, day)) return undefined;
	// For a time shown twice `new Date` takes the earlier instant; a skipped one it moves on by
	// as much as was skipped.
	const date = new Date(year, month - 1, day, hour, minute);
	// The date too: a skip can carry a time into the next day.
	const reads = (d: Date) =>
		d.getFullYear() === year &&
		d.getMonth() === month - 1 &&
		d.getDate() === day &&
		d.getHours() === hour &&
		d.getMinutes() === minute;
	const offset = date.getTimezoneOffset();
	if (!reads(date)) {
		// Back to where the clocks went forward.
		let time = date.getTime();
		while (new Date(time - 60_000).getTimezoneOffset() === offset) time -= 60_000;
		return new Date(time).toISOString();
	}
	if (side === 'to') {
		const back = new Date(date.getTime() + 86_400_000).getTimezoneOffset() - offset;
		const later = new Date(date.getTime() + back * 60_000);
		if (back > 0 && reads(later)) return later.toISOString();
	}
	return date.toISOString();
}

/** An instant as a `datetime-local` value in the browser's zone; '' for what is not a time. */
function isoToLocal(iso: string | null): string {
	if (!iso || !ABSOLUTE_TIME.test(iso)) return '';
	// Nor is hour 24 one to carry into the next day: it can't be typed either.
	if (iso.slice(11, 13) === '24') return '';
	const [year, month, day] = iso.slice(0, 10).split('-').map(Number);
	// `new Date` would carry an impossible date into the next month.
	if (!isDate(year, month, day)) return '';
	const date = new Date(iso);
	if (Number.isNaN(date.getTime())) return '';
	const pad = (n: number) => String(n).padStart(2, '0');
	return (
		[
			String(date.getFullYear()).padStart(4, '0'),
			pad(date.getMonth() + 1),
			pad(date.getDate())
		].join('-') + `T${pad(date.getHours())}:${pad(date.getMinutes())}`
	);
}

/**
 * The instant a custom bound stands for: the one its link named while the field still reads as
 * that instant, else the time in the field. A field can't say which of the two 01:30s of a
 * night the clocks go back it means, nor carry seconds.
 */
export function boundIso(
	f: Pick<Filters, 'from' | 'to' | 'exact'>,
	side: 'from' | 'to'
): string | undefined {
	const named = f.exact?.[side];
	return named && isoToLocal(named) === f[side] ? named : localToIso(f[side], side);
}

/** The browser's time zone, as its IANA name ("Europe/Berlin"); UTC where it names none. */
export function timeZone(): string {
	return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
}

/** The page URL's parameters that carry a filter. */
export const URL_FILTERS = [
	'q',
	'state',
	'range',
	'from',
	'to',
	'mine',
	'submitter',
	'partition',
	'gpu_type',
	'environment_digest'
] as const;
export type UrlFilter = (typeof URL_FILTERS)[number];

/**
 * What narrows the listing (#491, #609). `range` is one of `ranges()`'s values (hours back from
 * now, `0` every time) or `custom`, whose bounds `from` and `to` are `datetime-local` values in
 * the browser's zone, either of which may be '' (no bound on that side).
 */
export interface Filters {
	q: string;
	states: State[];
	range: string;
	from: string;
	to: string;
	/** The instants of the bounds `from` and `to` can't say by themselves (see `boundIso`). */
	exact?: { from?: string; to?: string };
	/**
	 * Filters that were named or typed and can't be used, each with what the page URL gave for
	 * it. A filter that is '' or unset is "none" only when it isn't here.
	 */
	invalid?: Partial<Record<UrlFilter, string[]>>;
	mine: boolean;
	/** The User ID of the member whose runs are listed. */
	submitter: string;
	partition: string;
	/** The recorded GPU type of the run's latest attempt, or the type it requested when none was resolved. */
	gpu_type: string;
	/** The exact environment digest recorded on the run's latest attempt. */
	environment_digest: string;
}

/** No filter: every run of the Project. */
export const NO_FILTERS: Filters = {
	q: '',
	states: [],
	range: '0',
	from: '',
	to: '',
	mine: false,
	submitter: '',
	partition: '',
	gpu_type: '',
	environment_digest: ''
};

/** Whether a listing with these filters shows fewer runs than one with none. */
export function isFiltered(f: Filters): boolean {
	return (
		f.q.trim() !== '' ||
		f.states.length > 0 ||
		(f.range === 'custom' ? f.from !== '' || f.to !== '' : f.range !== '0') ||
		f.mine ||
		f.submitter !== '' ||
		f.partition !== '' ||
		f.gpu_type !== '' ||
		f.environment_digest !== '' ||
		Object.keys(f.invalid ?? {}).length > 0 ||
		unusable(f, 'from') ||
		unusable(f, 'to')
	);
}

/**
 * Whether a bound is one that can't be asked for: a link named one that can't be used, or a
 * custom range's field holds what is no time.
 */
export function unusable(
	f: Pick<Filters, 'range' | 'from' | 'to' | 'invalid'>,
	side: 'from' | 'to'
): boolean {
	if (f.invalid?.[side] !== undefined) return true;
	return f.range === 'custom' && f[side] !== '' && !localToIso(f[side], side);
}

/**
 * Whether no listing may be read for these filters: without the one that can't be used it would
 * answer a wider question than was asked, and a range that runs backwards asks none.
 */
export function blocked(f: Filters): boolean {
	return (
		Object.keys(f.invalid ?? {}).length > 0 ||
		unusable(f, 'from') ||
		unusable(f, 'to') ||
		reversed(f)
	);
}

/** Whether what is typed can only be a Slurm job ID or an Execution ID: the server is asked. */
export function idLike(q: string): boolean {
	const term = q.trim();
	return /^[0-9]{1,19}$/.test(term) || /^[0-9a-fA-F]{8,32}$/.test(term);
}

/** Whether a range is one `ranges()` offers, so not `custom` and not a value nobody chose. */
const isPreset = (range: string): boolean => ranges().some((r) => r.value === range);

/**
 * The filters as the page URL carries them, so a search can be shared, reloaded and stepped back
 * into. Only what is set appears; `from` and `to` are absolute instants, so the link means the
 * same instants wherever it is opened. Reading the result back gives the same filters.
 */
export function filtersToUrl(f: Filters): URLSearchParams {
	const p = new URLSearchParams();
	if (f.q !== '') p.set('q', f.q);
	if (f.states.length > 0) p.set('state', f.states.join(','));
	if (f.range !== '0') p.set('range', f.range);
	if (f.range === 'custom') {
		const from = boundIso(f, 'from');
		const to = boundIso(f, 'to');
		if (from) p.set('from', from);
		if (to) p.set('to', to);
	}
	if (f.mine) p.set('mine', '1');
	if (f.submitter !== '') p.set('submitter', f.submitter);
	if (f.partition !== '') p.set('partition', f.partition);
	if (f.gpu_type !== '') p.set('gpu_type', f.gpu_type);
	if (f.environment_digest !== '') p.set('environment_digest', f.environment_digest);
	// What can't be used stays in the address as it was, so a reload or Back can't drop it.
	for (const key of URL_FILTERS) {
		const named = f.invalid?.[key];
		if (named === undefined) continue;
		p.delete(key);
		for (const value of named) p.append(key, value);
	}
	return p;
}

/** The submitter as the server reads one: a User ID, with or without its hyphens. */
const USER_ID = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i;
/** A Slurm partition's name, as the server takes one. */
const PARTITION = /^[A-Za-z0-9_.-]{1,64}$/;
/** A recorded logical GPU type, as the server takes one. */
const GPU_TYPE = /^[a-z0-9][a-z0-9_.-]{0,31}$/;
/** A canonical environment digest, as the server takes one. */
const ENVIRONMENT_DIGEST = /^sha256:[0-9a-f]{64}$/;
/** The most characters the server searches for. */
const MAX_QUERY = 200;

/**
 * The filters a page URL names; the instants of a custom range become times in this browser's
 * zone, and stay as named for as long as those times aren't edited. A parameter that is absent
 * or empty is no filter. One that can't be used, or is given twice, is never ignored: it is in
 * `invalid`. Bounds with no `range` are a custom one.
 */
export function filtersFromUrl(params: URLSearchParams): Filters {
	const invalid: NonNullable<Filters['invalid']> = {};
	const refuse = (key: UrlFilter) => void (invalid[key] = params.getAll(key));
	for (const key of URL_FILTERS) if (params.getAll(key).length > 1) refuse(key);
	const read = (key: UrlFilter) => params.get(key) ?? '';

	const range =
		read('range') || (read('from') !== '' || read('to') !== '' ? 'custom' : NO_FILTERS.range);
	const chosen = range === 'custom' || isPreset(range) ? range : NO_FILTERS.range;
	if (chosen !== range) refuse('range');

	const states: State[] = [];
	// An empty parameter is no filter; an empty name inside one that says something is not.
	const named = read('state');
	for (const s of named === '' ? [] : named.split(',')) {
		if (!(STATES as readonly string[]).includes(s)) refuse('state');
		else if (!states.includes(s as State)) states.push(s as State);
	}
	const mine = read('mine');
	if (!['', '1', 'true', '0', 'false'].includes(mine)) refuse('mine');
	const q = read('q');
	if ([...q.trim()].length > MAX_QUERY || q.includes('\0')) refuse('q');
	const submitter = read('submitter');
	if (submitter !== '' && !USER_ID.test(submitter)) refuse('submitter');
	const partition = read('partition');
	if (partition !== '' && !PARTITION.test(partition)) refuse('partition');
	const gpu_type = read('gpu_type');
	if (gpu_type !== '' && !GPU_TYPE.test(gpu_type)) refuse('gpu_type');
	const environment_digest = read('environment_digest');
	if (environment_digest !== '' && !ENVIRONMENT_DIGEST.test(environment_digest)) {
		refuse('environment_digest');
	}

	const filters: Filters = {
		q,
		states,
		range: chosen,
		from: '',
		to: '',
		mine: mine === '1' || mine === 'true',
		submitter,
		partition,
		gpu_type,
		environment_digest
	};
	for (const side of ['from', 'to'] as const) {
		const written = read(side);
		if (written === '') continue;
		const local = isoToLocal(written);
		// A preset range has its own times: one given beside it would go unused.
		if (chosen !== 'custom' || local === '' || !localToIso(local, side)) {
			refuse(side);
			continue;
		}
		filters[side] = local;
		const named = new Date(written).toISOString();
		if (named !== localToIso(local, side)) filters.exact = { ...filters.exact, [side]: named };
	}
	if (Object.keys(invalid).length > 0) filters.invalid = invalid;
	return filters;
}

/**
 * A custom range with both bounds whose start is not before its end: nothing was created in
 * such a span.
 */
export function reversed(f: Pick<Filters, 'range' | 'from' | 'to' | 'exact'>): boolean {
	if (f.range !== 'custom') return false;
	const from = boundIso(f, 'from');
	const to = boundIso(f, 'to');
	if (from === undefined || to === undefined) return false;
	return new Date(from).getTime() >= new Date(to).getTime();
}

/**
 * Builds the listing's query: only what is set. A preset range asks for runs created since it
 * began (at `now`); a custom one for those created between its bounds. Give the same `now` for
 * every page of one listing: the server gives a page token only to the filters it was made for.
 */
export function listQuery(
	f: Partial<Filters> & { page?: string | null; limit?: number },
	now = Date.now()
): string {
	const q = new URLSearchParams();
	if (f.limit) q.set('limit', String(f.limit));
	if (f.q) q.set('q', f.q);
	if (f.states?.length) q.set('state', f.states.join(','));
	const range = f.range ?? '0';
	if (range === 'custom') {
		const bounds = { from: f.from ?? '', to: f.to ?? '', exact: f.exact };
		const from = boundIso(bounds, 'from');
		const to = boundIso(bounds, 'to');
		if (from) q.set('created_after', from);
		if (to) q.set('created_before', to);
	} else if (isPreset(range)) {
		const after = since(range, now);
		if (after) q.set('created_after', after);
	}
	if (f.mine) q.set('mine', '1');
	if (f.submitter) q.set('submitter', f.submitter);
	if (f.partition) q.set('partition', f.partition);
	if (f.gpu_type) q.set('gpu_type', f.gpu_type);
	if (f.environment_digest) q.set('environment_digest', f.environment_digest);
	if (f.page) q.set('page_token', f.page);
	const s = q.toString();
	return s ? `?${s}` : '';
}

/** The time ranges offered, as hours back from now; 0 is every time. */
export const ranges = () =>
	[
		{ value: '0', label: m.exec_range_any() },
		{ value: '24', label: m.exec_range_24h() },
		{ value: '168', label: m.exec_range_7d() },
		{ value: '720', label: m.exec_range_30d() }
	] as const;

/** The start of a range, as RFC 3339 with an offset; undefined for every time. */
export function since(hours: string, now = Date.now()): string | undefined {
	const h = Number(hours);
	return h > 0 ? new Date(now - h * 3_600_000).toISOString() : undefined;
}

export interface TimelineStep {
	at: string | null;
	text: string;
	tone: StateTone;
}

/**
 * An attempt's timeline up to its outcome, in one order whether the environment was built or
 * came from the cache: Accepted, then the environment (build submitted, built, or cache hit),
 * then the worker's `sbatch`, then the Slurm job Nest recorded. That time is when Nest recorded the job ID, which a
 * reconciliation after a lost answer sets later than Slurm's own submit, so it is not called
 * Slurm's acceptance. `sbatch_started_at` is the attempt's
 * first `sbatch`, so with a build it is the build job's; the worker's own time is
 * `worker_sbatch_at`, absent on attempts from before it was recorded: that row is then
 * shown without a time, never with a guessed one.
 */
export function submissionSteps(a: Attempt): TimelineStep[] {
	const out: TimelineStep[] = [{ at: a.created_at, text: m.exec_step_accepted(), tone: 'idle' }];
	const env = a.environment_build;
	const ended = ['SUCCEEDED', 'FAILED', 'CANCELLED', 'UNKNOWN'].includes(a.state);
	const built = env?.source === 'build';
	if (built && env) {
		// Only a recorded build job ID says Slurm has it; before that the fence has only passed.
		const sent = a.sbatch_started_at ?? env.queued_at;
		if (sent && env.slurm_job_id)
			out.push({
				at: sent,
				text: m.exec_step_env_submitted_job({ id: String(env.slurm_job_id) }),
				tone: 'idle'
			});
		const b = buildStep(env, ended);
		// A build that Slurm has is already said by the row above; a pending one has no job yet.
		if (!(env.state === 'pending' && env.slurm_job_id && !ended)) out.push(b);
	} else if (env) {
		out.push(buildStep(env, ended));
	}
	// "Worker" only where the environment step says there was one; batch and older records
	// have no such evidence, so the row is neutral.
	const workerAt = a.worker_sbatch_at ?? (built ? null : a.sbatch_started_at);
	const workerSent = built
		? !!a.worker_sbatch_at || (env?.state === 'succeeded' && !!a.submitted_at)
		: !!workerAt;
	if (workerSent)
		out.push({
			at: workerAt,
			text: m.exec_step_sbatch(),
			tone: 'idle'
		});
	if (a.submitted_at)
		out.push({
			at: a.submitted_at,
			text: a.slurm_job_id
				? m.exec_step_job_recorded_id({ id: String(a.slurm_job_id) })
				: m.exec_step_job_recorded(),
			tone: 'running'
		});
	if (a.cancel_requested_at)
		out.push({
			at: a.cancel_requested_at,
			text: m.exec_step_cancel_requested(),
			tone: 'preempting'
		});
	if (a.cancel_signalled_at)
		out.push({ at: a.cancel_signalled_at, text: m.exec_step_scancel(), tone: 'preempting' });
	return out;
}

/** A count or measure in the page's language, with `digits` decimals when given. */
export function number(n: number, digits?: number): string {
	return new Intl.NumberFormat(formatLocale(), {
		minimumFractionDigits: digits,
		maximumFractionDigits: digits ?? 3,
		useGrouping: false
	}).format(n);
}
