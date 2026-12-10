import { describe, expect, it } from 'vitest';
import {
	bytes,
	ciApproval,
	elapsed,
	listQuery,
	noLog,
	shape,
	since,
	span,
	stateLabel,
	submitter,
	toneOf
} from './executions.ts';

describe('executions', () => {
	it('names a run’s submitter: a member, a CI workflow or a service principal', () => {
		const service = { kind: 'service' as const, user_id: null, name: null };
		const ci = {
			repository: 'example-org/pipeline',
			workflow: '.github/workflows/nest.yml',
			ref: 'refs/heads/main'
		};
		expect(submitter({ mine: true, owner: null })).toBe('You');
		expect(submitter({ mine: false, owner: null })).toBe('—');
		expect(submitter({ mine: false, owner: { ...service, ci } })).toBe(
			'CI · example-org/pipeline (nest.yml)'
		);
		expect(submitter({ mine: false, owner: { ...service, name: 'nightly-ops', ci: null } })).toBe(
			'nightly-ops'
		);
		expect(submitter({ mine: false, owner: service })).toBe('Service');
		expect(submitter({ mine: false, owner: { kind: 'user', user_id: 'u', name: 'Ada' } })).toBe(
			'Ada'
		);
		expect(submitter({ mine: false, owner: { kind: 'user', user_id: null, name: null } })).toBe(
			'Former member'
		);
		// Without CI access, no request: nothing about who asked or approved.
		expect(ciApproval(ci)).toBeNull();
		expect(ciApproval(null)).toBeNull();
		expect(ciApproval({ ...ci, request_id: 'r', requested_by: 'Ada', approved_by: 'Root' })).toBe(
			'Access requested by Ada, approved by Root'
		);
		expect(ciApproval({ ...ci, request_id: 'r', requested_by: null, approved_by: null })).toBe(
			'Access requested by a former member, approved by a platform administrator'
		);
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
});
