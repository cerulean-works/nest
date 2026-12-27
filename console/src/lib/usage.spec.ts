import { describe, expect, it } from 'vitest';
import {
	elsewhereText,
	hours,
	initialRange,
	leftOutDifferently,
	rangeQuery,
	sumUncounted,
	uncountedText,
	type Figures
} from './usage.ts';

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

describe('left-out work', () => {
	const none = { running: 0, pending: 0, unavailable: 0, incomplete: 0, total: 0 };
	const figures = (gpu_hours: number, pending: number): Figures => ({
		gpu_hours,
		gpu_seconds: gpu_hours * 3600,
		attempts: gpu_hours ? 1 : 0,
		uncounted: { ...none, pending, total: pending },
		breakdown: [],
		cpu_hours: 0,
		cpu_seconds: 0,
		cpu_attempts: 0,
		cpu_uncounted: none,
		cpu_breakdown: []
	});

	it('asks for a second notice only where the CPU-hours leave out other attempts', () => {
		const incomplete = { ...none, incomplete: 1, total: 1 };
		expect(leftOutDifferently(none, none)).toBe(false);
		// An attempt that is still running is left out of both figures: one notice says it.
		expect(
			leftOutDifferently({ ...none, running: 1, total: 1 }, { ...none, running: 1, total: 1 })
		).toBe(false);
		expect(leftOutDifferently(incomplete, none)).toBe(true);
		// One GPU-incomplete attempt and another, CPU-incomplete one give equal counts.
		// The page does not know the attempts, so equal counts of incomplete ones ask
		// for both notices.
		expect(leftOutDifferently(incomplete, incomplete)).toBe(true);
		expect(leftOutDifferently(none, incomplete)).toBe(true);
		expect(
			leftOutDifferently(
				{ ...none, running: 1, pending: 1, total: 2 },
				{ ...none, running: 1, pending: 1, total: 2 }
			)
		).toBe(false);
	});

	it('adds up what several figures leave out', () => {
		expect(sumUncounted([])).toEqual(none);
		expect(
			sumUncounted([
				{ ...none, pending: 1, total: 1 },
				{ ...none, running: 2, incomplete: 1, total: 3 }
			])
		).toEqual({ running: 2, pending: 1, unavailable: 0, incomplete: 1, total: 4 });
	});

	it('mentions Projects one left when they hold hours or unsettled work only', () => {
		expect(elsewhereText(figures(0, 0))).toBeNull();
		expect(elsewhereText(figures(2, 0))).toBe(
			'And 2 GPU-hours in Projects you no longer belong to.'
		);
		expect(elsewhereText(figures(0, 1))).toBe(
			'And 0 GPU-hours in Projects you no longer belong to. ' +
				'There: 1 attempt isn’t counted: 1 waiting for Slurm accounting.'
		);
	});
});
