import { describe, expect, it } from 'vitest';
import {
	accessPeople,
	bytes,
	cpuUse,
	elapsed,
	gpuUse,
	listQuery,
	memoryUse,
	noLog,
	refLabel,
	shape,
	since,
	span,
	stateLabel,
	submitter,
	toneOf,
	type Accounting
} from './executions.ts';

describe('executions', () => {
	it('names a CI run by its repository and workflow, and an operator principal by its name', () => {
		const ci = {
			repository: 'example-org/pipeline',
			workflow: 'nest.yml',
			ref: 'refs/heads/main',
			request_id: null
		};
		const service = { kind: 'service' as const, user_id: null };
		expect(submitter({ mine: false, owner: { ...service, name: null, ci } })).toBe(
			'CI · example-org/pipeline (nest.yml)'
		);
		expect(submitter({ mine: false, owner: { ...service, name: 'nightly', ci: null } })).toBe(
			'nightly'
		);
		expect(submitter({ mine: false, owner: { ...service, name: null } })).toBe('Service');
		expect(submitter({ mine: false, owner: { kind: 'user', user_id: 'u', name: 'Ada' } })).toBe(
			'Ada'
		);
		expect(submitter({ mine: false, owner: { kind: 'user', user_id: null, name: null } })).toBe(
			'Former member'
		);
		expect(submitter({ mine: true, owner: null })).toBe('You');
		expect(submitter({ mine: false, owner: null })).toBe('—');
		expect(refLabel('refs/heads/main')).toBe('main');
		// A name the server doesn't give is never guessed.
		expect(accessPeople({ requested_by: 'Ada', approved_by: 'Root' })).toBe(
			'Access requested by Ada, approved by Root'
		);
		expect(accessPeople({ requested_by: 'Ada', approved_by: null })).toBe(
			'Access requested by Ada; approver not shown'
		);
		expect(accessPeople({ requested_by: null, approved_by: 'Root' })).toBe(
			'Access approved by Root; requester not shown'
		);
		expect(accessPeople({ requested_by: null, approved_by: null })).toBe('');
		expect(refLabel('refs/tags/v1.2')).toBe('tag v1.2');
	});

	it('never tells a run that ended its log is still coming', () => {
		expect(noLog({ status: 'not_started', terminal: false })).toBe(
			'No Slurm job yet, so there is no log. It appears once the job starts writing.'
		);
		expect(noLog({ status: 'not_started', terminal: true })).toBe(
			'This run ended before a Slurm job started, so there is no log.'
		);
		expect(noLog({ status: 'not_yet_written', terminal: false })).toBe(
			'The job hasn’t written any output yet.'
		);
		const ended =
			'The Slurm job left no log file on the HPC system. It wrote none, or the file was removed or purged since. Nest keeps no copy.';
		expect(noLog({ status: 'missing', terminal: true })).toBe(ended);
		// A run read as live by the log but final by the time it is shown is not told to wait.
		expect(noLog({ status: 'not_yet_written', terminal: true })).toBe(ended);
		for (const status of ['not_started', 'not_yet_written', 'missing'] as const) {
			expect(noLog({ status, terminal: true })).not.toMatch(/\b(yet|appears once)\b/);
		}
	});

	it('tells an older run apart, and points only an administrator to the worker log', () => {
		const member = noLog({ status: 'not_separated', terminal: true });
		expect(member).toContain('isn’t available here');
		expect(member).not.toContain('Worker log');
		expect(noLog({ status: 'not_separated', terminal: true }, true)).toContain(
			'only in the Worker log'
		);
	});

	it('says states plainly and never guesses an unknown one', () => {
		expect(stateLabel('SUCCEEDED')).toBe('Succeeded');
		expect(stateLabel('UNKNOWN')).toBe('Unknown');
		expect(stateLabel('RUNNING', true)).toBe('Running · cancel requested');
		expect(stateLabel('CANCELLED', true)).toBe('Cancelled');
		expect(toneOf('SUCCEEDED')).toBe('ok');
		expect(toneOf('FAILED')).toBe('bad');
		expect(toneOf('UNKNOWN')).toBe('warn');
		expect(toneOf('RUNNING')).toBe('info');
	});

	it('formats spans, sizes and shapes', () => {
		expect(span(3_400)).toBe('3 s');
		expect(span(245_000)).toBe('4 min 05 s');
		expect(span(2 * 3_600_000 + 3 * 60_000)).toBe('2 h 03 min');
		expect(span(-1)).toBe('—');
		expect(bytes(812)).toBe('812 B');
		expect(bytes(65_536)).toBe('64.0 KiB');
		expect(bytes(1_572_864)).toBe('1.5 MiB');
		expect(shape({ cpu: 4, gpu: 2, gpu_type: 'a100', nodes: 2, partition: 'gpu' })).toBe(
			'4 CPU · 2 × a100 · 2 nodes · gpu'
		);
		expect(shape({ cpu: 1, gpu: 0, nodes: 0 })).toBe('1 CPU');
		expect(shape({})).toBe('—');
	});

	it('measures from acceptance to the end, or to now while live', () => {
		const created_at = '2026-12-09T10:00:00+00:00';
		expect(elapsed({ created_at, finished_at: '2026-12-09T10:01:30+00:00', terminal: true })).toBe(
			'1 min 30 s'
		);
		const now = new Date('2026-12-09T10:00:05+00:00').getTime();
		expect(elapsed({ created_at, finished_at: null, terminal: false }, now)).toBe('5 s');
		expect(elapsed({ created_at, finished_at: null, terminal: true }, now)).toBe('—');
	});

	it('builds only the query parts that are set', () => {
		expect(listQuery({})).toBe('');
		expect(listQuery({ limit: 50, state: 'FAILED', mine: true, page: 'abc=' })).toBe(
			'?limit=50&state=FAILED&mine=1&page_token=abc%3D'
		);
		const now = new Date('2026-12-09T12:00:00Z').getTime();
		expect(since('0', now)).toBeUndefined();
		expect(since('24', now)).toBe('2026-12-08T12:00:00.000Z');
	});
	it('compares allocated with used and never assumes what Slurm did not report', () => {
		const none: Accounting = {
			status: 'recorded',
			slurm_state: 'COMPLETED',
			exit_code: '0:0',
			submit_time: null,
			start_time: null,
			end_time: null,
			queue_wait_seconds: null,
			elapsed_seconds: null,
			alloc_tres: null,
			alloc_cpus: null,
			alloc_memory_mb: null,
			alloc_gpus: null,
			gpu_type: null,
			node_list: null,
			total_cpu_seconds: null,
			max_rss_bytes: null
		};
		expect(cpuUse(none)).toBe('Not reported');
		expect(memoryUse(none)).toBe('Not reported');
		expect(gpuUse(none)).toBe('None reported');
		const used = {
			...none,
			elapsed_seconds: 100,
			alloc_cpus: 4,
			total_cpu_seconds: 300,
			alloc_memory_mb: 16384,
			max_rss_bytes: 1_572_864,
			alloc_gpus: 2,
			gpu_type: 'a100'
		};
		expect(cpuUse(used)).toBe('4 allocated · 3.0 busy on average (75%)');
		expect(cpuUse({ ...used, total_cpu_seconds: null })).toBe('4 allocated');
		expect(memoryUse(used)).toBe('16.0 GiB allocated · 1.5 MiB peak');
		expect(gpuUse(used)).toBe('2 × a100');
		expect(gpuUse({ ...used, gpu_type: null })).toBe('2');
	});
});
