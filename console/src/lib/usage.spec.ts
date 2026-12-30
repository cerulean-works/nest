/* eslint-disable @typescript-eslint/no-explicit-any -- malformed fixtures assign wrong JSON types */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './api.ts';
import { m } from './paraglide/messages.js';
import { overwriteGetLocale } from './paraglide/runtime.js';
import {
	elsewhereText,
	hours,
	initialRange,
	leftOutDifferently,
	rangeQuery,
	sumUncounted,
	uncountedText,
	parseOwnUsage,
	readOwnUsage,
	USAGE_TIMEOUT_MS,
	UsageAnswerError,
	type Figures
} from './usage.ts';

const NOW = new Date('2026-12-21T15:00:00Z');

describe('initialRange', () => {
	const zone = process.env.TZ;
	afterEach(() => {
		if (zone === undefined) delete process.env.TZ;
		else process.env.TZ = zone;
	});

	it.each([
		['just before midnight', '2026-12-21T23:59:59.999Z', '2026-11-22', '2026-12-21'],
		['at midnight', '2026-12-22T00:00:00Z', '2026-11-23', '2026-12-22'],
		['over the end of February', '2026-03-01T12:00:00Z', '2026-01-31', '2026-03-01'],
		['over that of a leap year', '2028-03-01T12:00:00Z', '2028-02-01', '2028-03-01'],
		['over the new year', '2027-01-01T00:00:00Z', '2026-12-03', '2027-01-01']
	])('prefills 30 UTC days, today included: %s', (_, now, from, to) => {
		// West and east of UTC: the reader's own day may be the one before or after.
		for (const [name, offset] of [
			['Pacific/Pago_Pago', 660],
			['UTC', 0],
			['Pacific/Kiritimati', -840]
		] as const) {
			process.env.TZ = name;
			expect(new Date(now).getTimezoneOffset()).toBe(offset);
			const range = initialRange(new Date(now));
			expect(range).toEqual({ kind: '30d', from, to });
			const query = new URLSearchParams(rangeQuery({ ...range, kind: 'custom' })!);
			const days = Date.parse(query.get('to')!) - Date.parse(query.get('from')!);
			expect(days / 86_400_000).toBe(30);
		}
	});
});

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

	describe('in Projects one left', () => {
		afterEach(() => overwriteGetLocale(() => 'en'));
		const pending = { ...none, pending: 1, total: 1 };
		const incomplete = { ...none, incomplete: 2, total: 2 };
		const used = (gpu: number, cpu: number, left: Partial<Figures> = {}): Figures => ({
			...figures(gpu, 0),
			cpu_hours: cpu,
			cpu_seconds: cpu * 3600,
			...left
		});
		const both = 'And 2 GPU-hours and 5 CPU-hours in Projects you no longer belong to.';
		const nothing = 'And 0 GPU-hours and 0 CPU-hours in Projects you no longer belong to.';

		it.each([
			['nothing', used(0, 0), null, null],
			[
				'CPU-hours only',
				used(0, 5),
				'And 0 GPU-hours and 5 CPU-hours in Projects you no longer belong to.',
				'另有 0 GPU 小時和 5 CPU 小時來自你已不再隸屬的專案。'
			],
			[
				'GPU-hours only',
				used(2, 0),
				'And 2 GPU-hours and 0 CPU-hours in Projects you no longer belong to.',
				'另有 2 GPU 小時和 0 CPU 小時來自你已不再隸屬的專案。'
			],
			['both', used(2, 5), both, '另有 2 GPU 小時和 5 CPU 小時來自你已不再隸屬的專案。'],
			[
				'work both figures leave out, said once',
				used(0, 0, { uncounted: pending, cpu_uncounted: pending }),
				`${nothing} There: 1 attempt isn’t counted: 1 waiting for Slurm accounting.`,
				'另有 0 GPU 小時和 0 CPU 小時來自你已不再隸屬的專案。其中有 1 次嘗試未計入，其中 1 次在等待 Slurm 資源使用紀錄。'
			],
			[
				'work only the CPU-hours leave out',
				used(0, 0, { cpu_uncounted: incomplete }),
				`${nothing} For the CPU-hours: 2 attempts aren’t counted: 2 without a complete Slurm record.`,
				'另有 0 GPU 小時和 0 CPU 小時來自你已不再隸屬的專案。就 CPU 小時而言：有 2 次嘗試未計入，其中 2 次沒有完整的 Slurm 紀錄。'
			],
			[
				'work only the GPU-hours leave out',
				used(2, 5, { uncounted: incomplete }),
				`${both} For the GPU-hours: 2 attempts aren’t counted: 2 without a complete Slurm record.`,
				'另有 2 GPU 小時和 5 CPU 小時來自你已不再隸屬的專案。就 GPU 小時而言：有 2 次嘗試未計入，其中 2 次沒有完整的 Slurm 紀錄。'
			],
			[
				'work each leaves out by its own rule',
				used(2, 5, { uncounted: pending, cpu_uncounted: incomplete }),
				`${both} For the GPU-hours: 1 attempt isn’t counted: 1 waiting for Slurm accounting. ` +
					'For the CPU-hours: 2 attempts aren’t counted: 2 without a complete Slurm record.',
				'另有 2 GPU 小時和 5 CPU 小時來自你已不再隸屬的專案。就 GPU 小時而言：有 1 次嘗試未計入，其中 1 次在等待 Slurm 資源使用紀錄。就 CPU 小時而言：有 2 次嘗試未計入，其中 2 次沒有完整的 Slurm 紀錄。'
			],
			[
				'incomplete work of each, which may not be the same',
				used(2, 5, { uncounted: incomplete, cpu_uncounted: incomplete }),
				`${both} For the GPU-hours: 2 attempts aren’t counted: 2 without a complete Slurm record. ` +
					'For the CPU-hours: 2 attempts aren’t counted: 2 without a complete Slurm record.',
				'另有 2 GPU 小時和 5 CPU 小時來自你已不再隸屬的專案。就 GPU 小時而言：有 2 次嘗試未計入，其中 2 次沒有完整的 Slurm 紀錄。就 CPU 小時而言：有 2 次嘗試未計入，其中 2 次沒有完整的 Slurm 紀錄。'
			]
		])('names %s', (_, elsewhere, en, zh) => {
			expect(elsewhereText(elsewhere)).toBe(en);
			overwriteGetLocale(() => 'zh-TW');
			expect(elsewhereText(elsewhere)).toBe(zh);
		});
	});
});

describe('the own usage answer', () => {
	const count = { running: 0, pending: 1, unavailable: 0, incomplete: 0, total: 1 };
	const lab = { id: '3f0a6f9c-9f9f-4b8e-8d59-0f3f1a2b3c4e', slug: 'lab', name: 'Lab' };
	const figures = () => ({
		gpu_hours: 6.0,
		gpu_seconds: 21_600,
		attempts: 2,
		uncounted: { ...count },
		breakdown: [
			{ platform: lab, gpu_type: 'a100', gpu_hours: 6.0, gpu_seconds: 21_600, attempts: 2 }
		],
		cpu_hours: 8.0,
		cpu_seconds: 28_800,
		cpu_attempts: 3,
		cpu_uncounted: { ...count, running: 1 },
		cpu_breakdown: [{ platform: null, cpu_hours: 8.0, cpu_seconds: 28_800, attempts: 3 }]
	});
	const project = '6f6f0a52-4f0b-4ef1-9a2e-58d4a4f1b7c1';
	const answer = () => ({
		from: '2026-11-28T00:00:00Z',
		to: '2026-12-28T00:00:00Z',
		own: figures(),
		elsewhere: figures(),
		projects: [{ id: project, name: 'Sky', role: 'member', own: figures(), total: figures() }]
	});
	/** A place in the answer: a field's name, or a row's place in a list. */
	type Place = (string | number)[];
	/** A fresh copy of the answer with one place changed: `changed(['own', 'gpu_hours'], 'six')`. */
	const changed = (path: Place, value: unknown): any => {
		const copy: any = structuredClone(answer());
		let at = copy;
		for (const key of path.slice(0, -1)) at = at[key];
		at[path[path.length - 1]] = value;
		return copy;
	};
	/** A fresh copy of the answer without one place. */
	const without = (path: Place): any => {
		const copy: any = structuredClone(answer());
		let at = copy;
		for (const key of path.slice(0, -1)) at = at[key];
		delete at[path[path.length - 1]];
		return copy;
	};
	const json = (status: number, body: unknown) =>
		new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

	it('is read whole into a fresh object that leaves extra fields out', () => {
		expect(parseOwnUsage({ ...answer(), cpu_hours_new: 1 })).toEqual(answer());
		expect(parseOwnUsage(answer())).not.toBe(answer());
	});

	it('is refused when it is not an object', () => {
		for (const body of [null, 'usage', 7, [], {}]) expect(parseOwnUsage(body)).toBeNull();
	});

	const wrong: [string, Place, unknown][] = [
		['a figure is text', ['own', 'gpu_hours'], 'six'],
		['a figure is negative', ['own', 'cpu_hours'], -1],
		['a count is not whole', ['own', 'attempts'], 1.5],
		['a left-out count is text', ['projects', 0, 'total', 'uncounted', 'pending'], '1'],
		['a breakdown row has a number where its type goes', ['own', 'breakdown', 0, 'gpu_type'], 4],
		[
			'a breakdown platform lacks its name',
			['own', 'breakdown', 0, 'platform'],
			{ id: lab.id, slug: lab.slug }
		],
		['a CPU breakdown row is not an object', ['elsewhere', 'cpu_breakdown', 0], 'cpu'],
		['a Project row has no role', ['projects', 0, 'role'], null],
		['the Projects are not a list', ['projects'], {}],
		['the range has no end', ['to'], null]
	];
	it.each(wrong)('is refused when %s', (_name, path, value) => {
		expect(parseOwnUsage(changed(path, value))).toBeNull();
	});

	it('is refused when a field the page draws is missing', () => {
		expect(parseOwnUsage(without(['own', 'cpu_hours']))).toBeNull();
		expect(parseOwnUsage(without(['projects', 0, 'total']))).toBeNull();
	});

	it('reads a breakdown row without a Platform as such', () => {
		expect(parseOwnUsage(answer())?.own.cpu_breakdown[0].platform).toBeNull();
	});

	it('reads the range asked for', async () => {
		const fetch = vi.fn<typeof globalThis.fetch>(async () => json(200, answer()));
		const usage = await readOwnUsage(fetch, 500, '?from=2026-12-01');
		expect(usage).toEqual(answer());
		expect(fetch.mock.calls[0][0]).toBe('/api/usage?from=2026-12-01');
	});

	it('waits 30 seconds by default', () => {
		expect(USAGE_TIMEOUT_MS).toBe(30_000);
	});

	it('ends a read that never answers with a timeout', async () => {
		const hang: typeof globalThis.fetch = () => new Promise<Response>(() => {});
		const reading = readOwnUsage(hang, 20);
		await expect(reading).rejects.toBeInstanceOf(UsageAnswerError);
		await expect(reading).rejects.toMatchObject({
			kind: 'timeout',
			message: m.usage_load_timeout()
		});
	});

	it('reports a 200 answer that is not JSON as malformed', async () => {
		const fetch = vi.fn(async () => new Response('not json'));
		await expect(readOwnUsage(fetch)).rejects.toMatchObject({
			name: 'UsageAnswerError',
			kind: 'malformed',
			message: m.usage_load_malformed()
		});
	});

	it('reports a 200 answer of the wrong shape as malformed', async () => {
		const fetch = vi.fn(async () => json(200, changed(['own', 'gpu_hours'], 'six')));
		await expect(readOwnUsage(fetch)).rejects.toMatchObject({
			name: 'UsageAnswerError',
			kind: 'malformed'
		});
	});

	it('keeps a server refusal as an ApiError', async () => {
		const fetch = vi.fn(async () => json(503, { error: 'usage_unavailable' }));
		await expect(readOwnUsage(fetch)).rejects.toBeInstanceOf(ApiError);
	});
});
