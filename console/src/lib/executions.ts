/**
 * A Project's Executions, as `/api/projects/<id>/executions` and below answer them (see
 * `auth.executions_api`). The server decides every read and change; these only say it plainly.
 */

import type { StateTone } from '@cerulean-works/ui';
import { formatLocale } from './i18n.ts';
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
	attempt: number | null;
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
}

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
	environment_build: m.stage_environment_build,
	staging: m.stage_staging,
	submitting: m.stage_submitting
};

/** A live run's stage, said plainly; one this Console doesn't know, as the server names it. */
export const stageLabel = (stage: string): string =>
	Object.hasOwn(STAGES, stage) ? STAGES[stage]() : stage;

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

/** Builds the listing's query: only what is set. */
export function listQuery(f: {
	state?: string;
	mine?: boolean;
	since?: string;
	page?: string | null;
	limit?: number;
}): string {
	const q = new URLSearchParams();
	if (f.limit) q.set('limit', String(f.limit));
	if (f.state) q.set('state', f.state);
	if (f.mine) q.set('mine', '1');
	if (f.since) q.set('created_after', f.since);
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
