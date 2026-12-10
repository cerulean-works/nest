/**
 * A Project's Executions, as `/api/projects/<id>/executions` and below answer them (see
 * `auth.executions_api`). The server decides every read and change; these only say it plainly.
 */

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

export interface Owner {
	kind: 'user' | 'service';
	user_id: string | null;
	name: string | null;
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
}

/**
 * What Slurm accounting (sacct) recorded for an attempt's job, collected after it ended. A value
 * Slurm didn't report is `null`, never zero. The server never sends the Slurm account or the HPC
 * user.
 */
export interface Accounting {
	status: 'available' | 'unavailable' | 'pending';
	reason?: string | null;
	state?: string | null;
	exit_code?: number | null;
	exit_signal?: number | null;
	submit_time?: string | null;
	start_time?: string | null;
	end_time?: string | null;
	queue_wait_seconds?: number | null;
	elapsed_seconds?: number | null;
	alloc_tres?: string | null;
	alloc_cpus?: number | null;
	alloc_gpus?: number | null;
	gpu_type?: string | null;
	alloc_memory_bytes?: number | null;
	alloc_nodes?: number | null;
	node_list?: string | null;
	total_cpu_seconds?: number | null;
	max_rss_bytes?: number | null;
	recorded_at?: string | null;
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
	accounting: Accounting | null;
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
	};
	attempts: Attempt[];
	permissions: { read_output: boolean; cancel: boolean };
	output: { log: 'available' | 'batch'; result: 'available' | 'pending' | 'none' };
}

export interface ExecutionLog {
	status: 'available' | 'not_started' | 'not_yet_written' | 'missing';
	text: string;
	offset: number;
	size: number;
	truncated: boolean;
	limit: number;
	state: State;
	terminal: boolean;
	slurm_job_id: number | null;
}

export interface CancelOutcome {
	outcome: 'CANCELLED' | 'CANCEL_REQUESTED' | 'ALREADY_FINAL';
	signalled: boolean;
	state: State;
	terminal: boolean;
}

/** A state's dot (see `Status`): finished, failed, in progress, or not known. */
export function toneOf(state: string): 'ok' | 'bad' | 'warn' | 'info' | 'plain' {
	if (state === 'SUCCEEDED') return 'ok';
	if (state === 'FAILED') return 'bad';
	if (state === 'UNKNOWN') return 'warn';
	if (state === 'CANCELLED') return 'plain';
	return 'info';
}

/** A state in words. `UNKNOWN` is said as it is: Nest never guesses an outcome. */
export function stateLabel(state: string, cancelRequested = false): string {
	const words: Record<string, string> = {
		PREPARING: 'Preparing',
		QUEUED: 'Queued',
		RUNNING: 'Running',
		SUCCEEDED: 'Succeeded',
		FAILED: 'Failed',
		CANCELLED: 'Cancelled',
		UNKNOWN: 'Unknown'
	};
	const text = words[state] ?? state;
	return cancelRequested && !['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(state)
		? `${text} · cancel requested`
		: text;
}

export const STAGES: Record<string, string> = {
	preparing: 'Preparing',
	environment_build: 'Building the environment',
	staging: 'Staging the call',
	submitting: 'Submitting'
};

/** Where a state comes from (`ExecutionStatus.evidence`). */
export const EVIDENCE: Record<string, string> = {
	current: 'Just asked Slurm',
	recorded: 'From Nest’s records',
	unavailable: 'Slurm couldn’t be asked just now; showing Nest’s records',
	user_session_required: 'Needs the submitter’s own HPC session; showing Nest’s records',
	other_platform: 'Ran on another Platform; showing Nest’s records'
};

/** A span of time, as "3 s", "4 min 05 s" or "2 h 03 min". */
export function span(ms: number): string {
	if (!Number.isFinite(ms) || ms < 0) return '—';
	const s = Math.floor(ms / 1000);
	if (s < 60) return `${s} s`;
	const m = Math.floor(s / 60);
	if (m < 60) return `${m} min ${String(s % 60).padStart(2, '0')} s`;
	const h = Math.floor(m / 60);
	if (h < 48) return `${h} h ${String(m % 60).padStart(2, '0')} min`;
	return `${Math.floor(h / 24)} d ${h % 24} h`;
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

/** The shape in one line, such as "4 CPU · 2 × A100 · 2 nodes · gpu". */
export function shape(r: Resources): string {
	const parts: string[] = [];
	if (r.cpu) parts.push(`${r.cpu} CPU`);
	if (r.gpu) parts.push(r.gpu_type ? `${r.gpu} × ${r.gpu_type}` : `${r.gpu} GPU`);
	if (r.nodes && r.nodes > 1) parts.push(`${r.nodes} nodes`);
	if (r.partition) parts.push(r.partition);
	return parts.join(' · ') || '—';
}

/** A byte count, as "812 B", "64.0 KiB", "1.5 MiB" or "16.0 GiB". */
export function bytes(n: number): string {
	if (n < 1024) return `${n} B`;
	if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KiB`;
	if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MiB`;
	if (n < 1024 ** 4) return `${(n / 1024 ** 3).toFixed(1)} GiB`;
	return `${(n / 1024 ** 4).toFixed(1)} TiB`;
}

/** Why a job's accounting is unavailable (`Accounting.reason`). */
export const ACCOUNTING_UNAVAILABLE: Record<string, string> = {
	deadline: 'Slurm accounting didn’t report a final record for this job in time.',
	user_session_required:
		'It ran under the submitter’s own HPC session, so this Nest doesn’t read its accounting.',
	other_platform: 'It ran on another Platform, so this Nest doesn’t read its accounting.',
	attempt_missing: 'Nest no longer has this attempt’s record.'
};

/** A number of seconds as a span (see `span`), or "—" when Slurm didn't report it. */
export function seconds(n: number | null | undefined): string {
	return n === null || n === undefined ? '—' : span(n * 1000);
}

/**
 * CPUs allocated, and how busy they were on average (TotalCPU over run time), such as
 * "4 allocated · 2.5 used on average (62%)". Only what Slurm reported.
 */
export function cpuUse(a: Accounting): string {
	const allocated = a.alloc_cpus ?? null;
	const parts: string[] = [
		allocated !== null ? `${allocated} allocated` : 'Allocation not reported'
	];
	if (
		a.total_cpu_seconds !== null &&
		a.total_cpu_seconds !== undefined &&
		a.elapsed_seconds &&
		a.elapsed_seconds > 0
	) {
		const used = a.total_cpu_seconds / a.elapsed_seconds;
		const share = allocated ? ` (${Math.round((100 * used) / allocated)}%)` : '';
		parts.push(`${used.toFixed(1)} used on average${share}`);
	}
	return parts.join(' · ');
}

/** GPUs allocated, such as "2 × h100". Slurm accounting doesn't report GPU use. */
export function gpuUse(a: Accounting): string {
	if (a.alloc_gpus === null || a.alloc_gpus === undefined) return 'Not reported';
	if (a.alloc_gpus === 0) return 'None';
	return a.gpu_type ? `${a.alloc_gpus} × ${a.gpu_type}` : `${a.alloc_gpus} GPU`;
}

/** Memory allocated, and the largest resident set a step reached (MaxRSS). */
export function memoryUse(a: Accounting): string {
	const allocated =
		a.alloc_memory_bytes !== null && a.alloc_memory_bytes !== undefined
			? `${bytes(a.alloc_memory_bytes)} allocated`
			: 'Allocation not reported';
	if (a.max_rss_bytes === null || a.max_rss_bytes === undefined) return allocated;
	return `${allocated} · ${bytes(a.max_rss_bytes)} peak (MaxRSS)`;
}

/** Why there is no log text to show. */
export const NO_LOG: Record<string, string> = {
	not_started: 'No Slurm job yet, so there is no log. It appears once the job starts writing.',
	not_yet_written: 'The job hasn’t written any output yet.',
	missing:
		'The log file no longer exists on the HPC system. It was removed, or the site purged it. Nest keeps no copy.'
};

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
export const RANGES = [
	{ value: '0', label: 'Any time' },
	{ value: '24', label: 'Last 24 hours' },
	{ value: '168', label: 'Last 7 days' },
	{ value: '720', label: 'Last 30 days' }
] as const;

/** The start of a range, as RFC 3339 with an offset; undefined for every time. */
export function since(hours: string, now = Date.now()): string | undefined {
	const h = Number(hours);
	return h > 0 ? new Date(now - h * 3_600_000).toISOString() : undefined;
}
