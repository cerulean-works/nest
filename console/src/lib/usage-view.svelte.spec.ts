import { flushSync } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { UsageView } from './usage-view.svelte.ts';
import type { Range } from './usage.ts';

const LAST_30_DAYS: Range = { kind: '30d', from: '', to: '' };
const MONTH: Range = { kind: 'month', from: '', to: '' };
const CUSTOM: Range = { kind: 'custom', from: '2026-11-01', to: '2026-11-30' };

interface Reading {
	query: string;
	/** Ends the read with an answer or with a failure; the view has handled it on return. */
	answer: (value: string) => Promise<void>;
	fail: () => Promise<void>;
}

/**
 * A view whose reads the test ends itself: each read waits until the test answers or fails it,
 * so no test waits for time to pass. The figures are the text of the answer; the load's are
 * `load`.
 */
function page(initial = () => 'load') {
	const reads: Reading[] = [];
	let view!: UsageView<string>;
	const root = $effect.root(() => {
		view = new UsageView<string>(
			() => '/api/usage',
			initial,
			(_path, query) =>
				new Promise<string>((answer, refuse) => {
					reads.push({
						query,
						answer: async (value) => {
							answer(value);
							await flushSync();
						},
						fail: async () => {
							refuse(new Error('unreadable'));
							await flushSync();
						}
					});
				})
		);
	});
	flushSync();
	return {
		view,
		reads,
		/** Picks a range; the effects of the view have run when it returns. */
		pick(range: Range) {
			view.range = { ...range };
			flushSync();
		},
		stop: () => root()
	};
}

afterEach(() => flushSync());

describe('UsageView: only the newest read counts', () => {
	it('keeps the newer figures when an older read of the same range answers later (A, B, A)', async () => {
		const { view, reads, pick, stop } = page();
		// The range A, then B, then A again: the second read of A answers first; the first
		// answers after it, although the range picked is still A.
		pick(MONTH);
		pick(CUSTOM);
		pick(MONTH);
		await reads[2].answer('new');
		expect(view.value).toBe('new');
		await reads[0].answer('old');
		expect(view.value).toBe('new');
		expect(view.failed).toBe(false);
		expect(view.stale).toBe(false);
		stop();
	});

	it('shows no failure when an older read of the same range fails later (A, B, A)', async () => {
		const { view, reads, pick, stop } = page();
		pick(MONTH);
		pick(CUSTOM);
		pick(MONTH);
		await reads[2].answer('new');
		await reads[0].fail();
		expect(view.value).toBe('new');
		expect(view.failed).toBe(false);
		stop();
	});

	it('shows no failure when a read of a range no longer picked fails later (case A)', async () => {
		const { view, reads, pick, stop } = page();
		// This month is read; custom dates are picked and answered; then the read of this month
		// ends with a failure, as a read that timed out does.
		pick(MONTH);
		pick(CUSTOM);
		await reads[1].answer('custom');
		await reads[0].fail();
		expect(view.value).toBe('custom');
		expect(view.failed).toBe(false);
		expect(view.stale).toBe(false);
		stop();
	});

	it('shows no failure once the range picked is the one whose figures are shown (case B)', async () => {
		const { view, reads, pick, stop } = page();
		// This month is read and fails; the last 30 days, whose figures are shown, are picked again.
		pick(MONTH);
		await reads[0].fail();
		expect(view.failed).toBe(true);
		expect(view.stale).toBe(true);
		pick(LAST_30_DAYS);
		expect(reads).toHaveLength(1);
		expect(view.value).toBe('load');
		expect(view.failed).toBe(false);
		expect(view.stale).toBe(false);
		stop();
	});

	it('counts a pending read out of date when the reader goes back to the range shown', async () => {
		const { view, reads, pick, stop } = page();
		// No read starts for the range shown, and the read made before it ends uncounted.
		pick(MONTH);
		pick(LAST_30_DAYS);
		expect(reads).toHaveLength(1);
		await reads[0].answer('month');
		expect(view.value).toBe('load');
		expect(view.query).toBe('');
		expect(view.stale).toBe(false);
		stop();
	});

	it('starts exactly one read on Try again while the error shows, and its answer clears the error', async () => {
		const { view, reads, pick, stop } = page();
		pick(MONTH);
		await reads[0].fail();
		expect(view.failed).toBe(true);
		view.retry();
		flushSync();
		expect(reads).toHaveLength(2);
		expect(view.failed).toBe(false);
		expect(view.stale).toBe(true);
		await reads[1].answer('month');
		expect(view.value).toBe('month');
		expect(view.failed).toBe(false);
		expect(view.stale).toBe(false);
		stop();
	});

	it('shows the failure again when the read made again fails', async () => {
		const { view, reads, pick, stop } = page();
		pick(MONTH);
		await reads[0].fail();
		view.retry();
		flushSync();
		expect(reads).toHaveLength(2);
		await reads[1].fail();
		expect(view.failed).toBe(true);
		stop();
	});

	// The two custom ranges that ask for nothing: a date is missing, or the end lies before the
	// start. The same dates, complete and in order, ask for a range.
	const NO_QUERY = [
		{ which: 'with a date missing', noQuery: { kind: 'custom', from: '2026-11-01', to: '' } },
		{
			which: 'with its dates reversed',
			noQuery: { kind: 'custom', from: '2026-11-30', to: '2026-11-01' }
		}
	] as const;

	it.each(NO_QUERY)(
		'shows no failure and starts no read while the range picked has no query $which; dates in order start one',
		async ({ noQuery }) => {
			const { view, reads, pick, stop } = page();
			// This month is read and fails; then custom dates that ask for nothing are picked.
			pick(MONTH);
			await reads[0].fail();
			expect(view.failed).toBe(true);
			pick(noQuery);
			expect(view.failed).toBe(false);
			expect(view.stale).toBe(false);
			expect(view.value).toBe('load');
			expect(reads).toHaveLength(1);
			// The page draws Try again from `failed` alone; a retry asked for all the same starts
			// no read.
			view.retry();
			flushSync();
			expect(reads).toHaveLength(1);
			expect(view.failed).toBe(false);
			// The dates are complete and in order: exactly one read starts. While it is pending no
			// error shows, the figures shown are still those of the range before, and the view says
			// so.
			pick(CUSTOM);
			expect(reads).toHaveLength(2);
			expect(view.failed).toBe(false);
			expect(view.stale).toBe(true);
			expect(view.value).toBe('load');
			await reads[1].answer('custom');
			expect(view.value).toBe('custom');
			expect(view.failed).toBe(false);
			expect(view.stale).toBe(false);
			stop();
		}
	);
});

describe('UsageView: a load made again', () => {
	it("counts the load's figures as the newest: a read started before them ends uncounted", async () => {
		const figures = $state({ usage: 'load' });
		const { view, reads, pick, stop } = page(() => figures.usage);
		// A range is picked and its read is pending when the page's load brings new figures.
		pick(MONTH);
		expect(reads).toHaveLength(1);
		figures.usage = 'load again';
		flushSync();
		expect(view.value).toBe('load again');
		// The range picked is still not the one shown, so it is read again.
		expect(reads).toHaveLength(2);
		await reads[0].answer('month, old read');
		expect(view.value).toBe('load again');
		expect(view.failed).toBe(false);
		await reads[1].answer('month');
		expect(view.value).toBe('month');
		stop();
	});

	it("shows no failure of a read that fails after the load's new figures", async () => {
		const figures = $state({ usage: 'load' });
		const { view, reads, pick, stop } = page(() => figures.usage);
		pick(MONTH);
		figures.usage = 'load again';
		flushSync();
		await reads[0].fail();
		expect(view.value).toBe('load again');
		expect(view.failed).toBe(false);
		expect(view.stale).toBe(true);
		stop();
	});
});

describe('UsageView: a range picked and taken back at once', () => {
	it('is read again: the read that was on its way no longer counts', async () => {
		const { view, reads, pick, stop } = page();
		pick(MONTH);
		// Both changes come before the view's effects run.
		view.range = { ...CUSTOM };
		view.range = { ...MONTH };
		flushSync();
		await reads[0].answer('older read');
		expect(view.value).toBe('load');
		expect(reads).toHaveLength(2);
		expect(view.failed).toBe(false);
		await reads[1].answer('month');
		expect(view.value).toBe('month');
		expect(view.stale).toBe(false);
		stop();
	});
});

describe('UsageView: a month that ends while it is read', () => {
	afterEach(() => void vi.useRealTimers());

	/** This month picked in the last second of December, UTC; its read ends in January. */
	function december() {
		vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-12-31T23:59:59Z') });
		const shown = page();
		shown.pick(MONTH);
		expect(shown.reads.map((r) => r.query)).toEqual(['?from=2026-12-01']);
		vi.setSystemTime(new Date('2027-01-01T00:00:00.100Z'));
		return shown;
	}

	it('shows the figures of the month that was picked', async () => {
		const { view, reads, stop } = december();
		await reads[0].answer('december');
		expect(view.value).toBe('december');
		expect(view.query).toBe('?from=2026-12-01');
		expect(view.stale).toBe(false);
		expect(view.failed).toBe(false);
		stop();
	});

	it('shows a failure, and Try again reads the month it is by then', async () => {
		const { view, reads, stop } = december();
		await reads[0].fail();
		expect(view.value).toBe('load');
		expect(view.stale).toBe(true);
		expect(view.failed).toBe(true);
		view.retry();
		flushSync();
		expect(reads.map((r) => r.query)).toEqual(['?from=2026-12-01', '?from=2027-01-01']);
		await reads[1].answer('january');
		expect(view.value).toBe('january');
		expect(view.stale).toBe(false);
		expect(view.failed).toBe(false);
		stop();
	});

	it('reads the new month when it is picked again', async () => {
		const { view, reads, pick, stop } = december();
		await reads[0].answer('december');
		pick(LAST_30_DAYS);
		await reads[1].answer('last 30 days');
		pick(MONTH);
		expect(reads[2].query).toBe('?from=2027-01-01');
		await reads[2].answer('january');
		expect(view.value).toBe('january');
		expect(view.stale).toBe(false);
		stop();
	});

	it.each(['answers', 'fails'])(
		'changes nothing when the read %s just before another range is picked',
		async (how) => {
			const { view, reads, stop } = december();
			// The read has ended, but the page hears of it only after the new range was picked and
			// before the view's effects have run.
			const ended = how === 'answers' ? reads[0].answer('december') : reads[0].fail();
			view.range = { ...CUSTOM };
			await ended;
			expect(view.value).toBe('load');
			expect(view.failed).toBe(false);
			expect(view.stale).toBe(true);
			stop();
		}
	);
});

describe('UsageView: whether the figures shown are the answer for the range picked', () => {
	const NO_QUERY = [
		{ which: 'with a date missing', noQuery: { kind: 'custom', from: '2026-11-01', to: '' } },
		{
			which: 'with its dates reversed',
			noQuery: { kind: 'custom', from: '2026-11-30', to: '2026-11-01' }
		}
	] as const;

	it('is current for the load, not while another range is pending or failed, and again on its answer', async () => {
		const { view, reads, pick, stop } = page();
		expect(view.current).toBe(true);
		expect(view.stale).toBe(false);
		pick(MONTH);
		expect(view.current).toBe(false);
		expect(view.stale).toBe(true);
		await reads[0].fail();
		expect(view.current).toBe(false);
		expect(view.failed).toBe(true);
		view.retry();
		flushSync();
		expect(view.current).toBe(false);
		await reads[1].answer('month');
		expect(view.current).toBe(true);
		expect(view.stale).toBe(false);
		expect(view.failed).toBe(false);
		stop();
	});

	it.each(NO_QUERY)(
		'is false while custom dates have no query ($which), even though nothing is stale or failed',
		async ({ noQuery }) => {
			const { view, reads, pick, stop } = page();
			pick(MONTH);
			await reads[0].answer('month');
			expect(view.current).toBe(true);
			pick(noQuery);
			expect(view.current).toBe(false);
			expect(view.stale).toBe(false);
			expect(view.failed).toBe(false);
			expect(view.value).toBe('month');
			pick(CUSTOM);
			expect(view.current).toBe(false);
			await reads[1].answer('custom');
			expect(view.current).toBe(true);
			stop();
		}
	);

	it('is current again when the range shown is picked back, and a late answer changes nothing', async () => {
		const { view, reads, pick, stop } = page();
		pick(MONTH);
		await reads[0].answer('month');
		const monthQuery = reads[0].query;
		expect(monthQuery).toMatch(/^\?from=\d{4}-\d{2}-01$/);
		expect(view.query).toBe(monthQuery);
		expect(view.current).toBe(true);
		pick(CUSTOM);
		expect(view.current).toBe(false);
		pick(MONTH);
		expect(reads).toHaveLength(2);
		expect(view.value).toBe('month');
		expect(view.query).toBe(monthQuery);
		expect(view.current).toBe(true);
		expect(view.stale).toBe(false);
		await reads[1].answer('custom, late');
		expect(view.value).toBe('month');
		expect(view.current).toBe(true);
		stop();
	});

	it('is false while the load’s range is read again, and a late answer of another range changes nothing', async () => {
		const { view, reads, pick, stop } = page();
		pick(MONTH);
		await reads[0].answer('month');
		const monthQuery = reads[0].query;
		expect(view.current).toBe(true);
		pick(CUSTOM);
		pick(LAST_30_DAYS);
		expect(reads.map((read) => read.query)).toEqual([
			monthQuery,
			'?from=2026-11-01&to=2026-12-01',
			''
		]);
		expect(view.current).toBe(false);
		expect(view.stale).toBe(true);
		expect(view.value).toBe('month');
		// The abandoned custom read ends late: the figures shown are still not those asked for.
		await reads[1].answer('custom, late');
		expect(view.current).toBe(false);
		expect(view.value).toBe('month');
		await reads[2].answer('load again');
		expect(view.current).toBe(true);
		expect(view.stale).toBe(false);
		expect(view.value).toBe('load again');
		stop();
	});

	it('stays current for the month that ended while its answer is shown', async () => {
		vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-12-31T23:59:59Z') });
		try {
			const { view, reads, pick, stop } = page();
			pick(MONTH);
			vi.setSystemTime(new Date('2027-01-01T00:00:00.100Z'));
			await reads[0].answer('december');
			expect(view.query).toBe('?from=2026-12-01');
			expect(view.stale).toBe(false);
			expect(view.current).toBe(true);
			stop();
		} finally {
			vi.useRealTimers();
		}
	});
});
