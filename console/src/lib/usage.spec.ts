import { describe, expect, it } from 'vitest';
import { hours, initialRange, rangeQuery, uncountedText } from './usage.ts';

const NOW = new Date('2026-12-21T15:00:00Z');

describe('rangeQuery', () => {
	it('leaves the last 30 days to the server', () => {
		expect(rangeQuery({ ...initialRange(NOW), kind: '30d' }, NOW)).toBe('');
	});

	it('starts this month on its first UTC day', () => {
		expect(rangeQuery({ ...initialRange(NOW), kind: 'month' }, NOW)).toBe('?from=2026-12-01');
	});

	it('includes a custom end day', () => {
		expect(rangeQuery({ kind: 'custom', from: '2026-11-01', to: '2026-11-30' }, NOW)).toBe(
			'?from=2026-11-01&to=2026-12-01'
		);
		expect(rangeQuery({ kind: 'custom', from: '2026-11-01', to: '2026-11-01' }, NOW)).toBe(
			'?from=2026-11-01&to=2026-11-02'
		);
	});

	it('asks nothing while custom dates are missing or reversed', () => {
		expect(rangeQuery({ kind: 'custom', from: '', to: '2026-11-30' }, NOW)).toBeNull();
		expect(rangeQuery({ kind: 'custom', from: '2026-12-02', to: '2026-12-01' }, NOW)).toBeNull();
	});
});

describe('figures', () => {
	it('reads hours with at most one decimal', () => {
		expect(hours(14)).toBe('14');
		expect(hours(1234.56)).toBe('1,234.6');
	});

	it('says what is left out, or nothing', () => {
		const none = { running: 0, pending: 0, unavailable: 0, incomplete: 0, total: 0 };
		expect(uncountedText(none)).toBeNull();
		expect(uncountedText({ ...none, pending: 1, total: 1 })).toBe(
			'1 attempt isn’t counted: 1 waiting for Slurm accounting.'
		);
		expect(uncountedText({ running: 2, pending: 0, unavailable: 1, incomplete: 1, total: 4 })).toBe(
			'4 attempts aren’t counted: 2 still running, 2 without a complete Slurm record.'
		);
	});
});
