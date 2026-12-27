import { describe, expect, it } from 'vitest';
import {
	chronologicalInterconnect,
	countText,
	diskHint,
	diskLabel,
	diskTone,
	gpuLabel,
	interconnectHint,
	interconnectLabel,
	interconnectTone,
	latestInterconnect,
	percentText,
	platformSource,
	platformStatus,
	summarizeInterconnect
} from './platforms.ts';
import type { InterconnectResult } from './types.ts';

const result = (over: Partial<InterconnectResult>): InterconnectResult => ({
	attempt_id: 'a1',
	execution_id: 'e1',
	project_id: 'p1',
	project_name: 'Project One',
	attempt: 1,
	status: 'PASS',
	reason_code: null,
	node_count: 2,
	recorded_at: '2026-12-10T10:00:00Z',
	...over
});

describe('counts and percentages', () => {
	it('writes whole counts and percentages in the page language', () => {
		expect(countText(0)).toBe('0');
		expect(countText(12345)).toBe('12,345');
		expect(percentText(0)).toBe('0%');
		expect(percentText(85)).toBe('85%');
		expect(percentText(87.25)).toBe('87.3%');
	});
});

describe('Platform labels', () => {
	it('maps active and disabled to their marks, and capitalises an unknown status', () => {
		expect(platformStatus('active')).toEqual({ tone: 'finished', label: 'Active' });
		expect(platformStatus('disabled')).toEqual({ tone: 'idle', label: 'Disabled' });
		expect(platformStatus('draining')).toEqual({ tone: 'idle', label: 'Draining' });
	});

	it('names where the Platform record comes from', () => {
		expect(platformSource('operator')).toBe('Operator');
		expect(platformSource('env')).toBe('Environment');
		expect(platformSource('manual')).toBe('Manual');
	});

	it('marks CPU-only Platforms and says nothing for an older server', () => {
		expect(gpuLabel('none')).toBe('CPU only');
		expect(gpuLabel('available')).toBe('Available');
		expect(gpuLabel(undefined)).toBe('');
	});
});

describe('disk check labels', () => {
	it('maps each known level to a tone, a word and a hint', () => {
		expect(diskTone('ok')).toBe('finished');
		expect(diskTone('high')).toBe('preempting');
		expect(diskTone('critical')).toBe('failed');
		expect(diskTone('unknown')).toBe('idle');
		expect(diskTone('future')).toBe('idle');

		expect(diskLabel('ok')).toBe('OK');
		expect(diskLabel('high')).toBe('High');
		expect(diskLabel('critical')).toBe('Critical');
		expect(diskLabel('unknown')).toBe('Unknown');
		expect(diskLabel('stale')).toBe('Stale');

		expect(diskHint('ok')).toBe('Disk use is below the high threshold.');
		expect(diskHint('high')).toBe('Disk use is at or above the high threshold.');
		expect(diskHint('critical')).toBe('Disk use is at or above the critical threshold.');
		expect(diskHint('unknown')).toBe('The login node didn’t answer the latest disk check.');
		expect(diskHint('stale')).toBeNull();
	});
});

describe('interconnect preflight labels', () => {
	it('maps the protocol statuses and leaves an unknown one quiet', () => {
		expect(interconnectTone('PASS')).toBe('finished');
		expect(interconnectTone('WARN')).toBe('preempting');
		expect(interconnectTone('UNSUPPORTED')).toBe('failed');
		expect(interconnectTone('INCONCLUSIVE')).toBe('preempting');
		expect(interconnectTone('SKIPPED')).toBe('idle');
		expect(interconnectTone('FUTURE')).toBe('idle');

		for (const status of ['PASS', 'WARN', 'UNSUPPORTED', 'INCONCLUSIVE', 'SKIPPED'])
			expect(interconnectLabel(status)).toBe(status);
		expect(interconnectLabel('FUTURE')).toBe('FUTURE');
		expect(interconnectLabel('stale')).toBe('Stale');
		expect(interconnectLabel('')).toBe('Unknown');

		expect(interconnectHint('PASS')).toContain('HCAs are visible');
		expect(interconnectHint('WARN')).toContain('TCP sockets');
		expect(interconnectHint('UNSUPPORTED')).toContain('No RDMA device');
		expect(interconnectHint('INCONCLUSIVE')).toContain('couldn’t finish');
		expect(interconnectHint('SKIPPED')).toContain('Not checked');
		expect(interconnectHint('FUTURE')).toBeNull();
		expect(interconnectHint('')).toBeNull();
	});
});

describe('summarizeInterconnect', () => {
	it('is empty without results', () => {
		expect(summarizeInterconnect([])).toEqual([]);
	});

	it('counts each status over the returned set, known ones in protocol order', () => {
		const results = [
			result({ attempt_id: '1', status: 'SKIPPED' }),
			result({ attempt_id: '2', status: 'PASS' }),
			result({ attempt_id: '3', status: 'FUTURE' }),
			result({ attempt_id: '4', status: 'WARN' }),
			result({ attempt_id: '5', status: 'PASS' }),
			result({ attempt_id: '6', status: 'FUTURE' }),
			result({ attempt_id: '7', status: 'UNSUPPORTED' })
		];
		expect(summarizeInterconnect(results)).toEqual([
			{ status: 'PASS', count: 2, tone: 'finished' },
			{ status: 'WARN', count: 1, tone: 'preempting' },
			{ status: 'UNSUPPORTED', count: 1, tone: 'failed' },
			{ status: 'SKIPPED', count: 1, tone: 'idle' },
			{ status: 'FUTURE', count: 2, tone: 'idle' }
		]);
	});
});

describe('latestInterconnect', () => {
	it('picks the most recent time even when the list is out of order', () => {
		const old = result({ attempt_id: 'old', recorded_at: '2026-12-09T10:00:00Z' });
		const newest = result({ attempt_id: 'newest', recorded_at: '2026-12-11T10:00:00Z' });
		const middle = result({ attempt_id: 'middle', recorded_at: '2026-12-10T10:00:00Z' });
		expect(latestInterconnect([middle, newest, old])).toBe(newest);
		expect(latestInterconnect([old])).toBe(old);
		expect(latestInterconnect([])).toBeNull();
	});

	it('keeps the first result when no time can be read', () => {
		const first = result({ attempt_id: 'first', recorded_at: 'not a time' });
		const second = result({ attempt_id: 'second', recorded_at: 'also not a time' });
		expect(latestInterconnect([first, second])).toBe(first);
	});
});

describe('chronologicalInterconnect', () => {
	it('orders oldest first without changing the input', () => {
		const old = result({ attempt_id: 'old', recorded_at: '2026-12-09T10:00:00Z' });
		const middle = result({ attempt_id: 'middle', recorded_at: '2026-12-10T10:00:00Z' });
		const newest = result({ attempt_id: 'newest', recorded_at: '2026-12-11T10:00:00Z' });
		const input = [newest, old, middle];
		expect(chronologicalInterconnect(input).map((r) => r.attempt_id)).toEqual([
			'old',
			'middle',
			'newest'
		]);
		expect(input.map((r) => r.attempt_id)).toEqual(['newest', 'old', 'middle']);
	});

	it('puts readable times first, oldest first, and unreadable ones last in arrival order', () => {
		const first = result({ attempt_id: 'first', recorded_at: 'not a time' });
		const second = result({ attempt_id: 'second', recorded_at: 'not a time' });
		const old = result({ attempt_id: 'old', recorded_at: '2026-12-09T10:00:00Z' });
		const newer = result({ attempt_id: 'newer', recorded_at: '2026-12-12T10:00:00Z' });
		expect(chronologicalInterconnect([first, newer, old, second]).map((r) => r.attempt_id)).toEqual(
			['old', 'newer', 'first', 'second']
		);
	});
});
