import { describe, expect, it } from 'vitest';
import {
	bytes,
	elapsed,
	listQuery,
	shape,
	shortFunctionName,
	since,
	span,
	stateLabel,
	toneOf
} from './executions.ts';

describe('executions', () => {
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

	it('shortens a function name to its qualified part, and shows nothing unrecorded', () => {
		expect(shortFunctionName('train:main.<locals>.step')).toBe('main.<locals>.step');
		expect(shortFunctionName('__main__:compute')).toBe('compute');
		expect(shortFunctionName(null)).toBe('');
		expect(shortFunctionName('')).toBe('');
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
