import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { NO_FILTERS, type ExecutionRow, type Filters } from '#lib/executions.ts';
import { holdRequests, settled, type Asked } from '../../../../test-stubs/requests.ts';
import Page from './+page.svelte';
import type { PageProps } from './$types';

type Data = PageProps['data'];

const PROJECT = 'p1';
const FAILED: Filters = { ...NO_FILTERS, states: ['FAILED'] };
const RUNNING: Filters = { ...NO_FILTERS, states: ['RUNNING'] };

/** A run whose ID, as the table shows it, is `name` and zeros. */
const run = (name: string): ExecutionRow => ({
	execution_id: name.padEnd(32, '0'),
	kind: 'execution',
	detached: false,
	state: 'FAILED',
	stage: '',
	terminal: true,
	slurm_job_id: null,
	error_kind: null,
	cancel_requested: false,
	created_at: '2026-12-01T00:00:00Z',
	submitted_at: null,
	finished_at: null,
	resources: {},
	function: null,
	python_version: null,
	owner: null,
	mine: true,
	attempt: 1,
	matched_attempt: 0
});

const listing = (names: string[], next: string | null) => ({
	platform: 'nano',
	executions: names.map(run),
	next_page_token: next,
	reason: null
});

/** What the page's load brings: the first page for `filters`, its next one under `token`. */
const opened = (filters: Filters, first: string, token: string | null): Data =>
	({
		shell: {
			session: { user_id: 'u1', display_name: 'Ada', email: null },
			projects: [{ id: PROJECT, name: 'Lab', role: 'member' }],
			invitations: 0,
			admin: false
		},
		id: PROJECT,
		filters,
		now: Date.UTC(2026, 11, 1),
		first: { ok: true, value: listing([first], token) },
		members: null,
		failure: null
	}) as unknown as Data;

let asked: Asked[];

async function open(data: Data) {
	const view = render(Page, { data } as PageProps);
	await settled();
	const more = () =>
		[...view.container.querySelectorAll('button')].find((b) =>
			b.textContent?.includes('Show more')
		);
	return {
		view,
		/** The runs listed, in order, by the name each was given. */
		runs: () =>
			[...view.container.querySelectorAll('a[href*="/executions/"]')]
				.map((a) => /executions\/([a-f]+\d)0+$/.exec(a.getAttribute('href') ?? '')?.[1])
				.filter((name) => name !== undefined),
		more,
		/** Whether Show more is offered and can be pressed; null when it isn't offered. */
		ready: () => (more() ? !more()!.disabled : null),
		async showMore() {
			more()!.click();
			await settled();
		},
		async go(next: Data) {
			await view.rerender({ data: next } as PageProps);
			await settled();
		},
		text: () => view.container.textContent ?? ''
	};
}

beforeEach(() => {
	asked = holdRequests();
});
afterEach(() => vi.unstubAllGlobals());

describe('the execution list: an older read of a further page', () => {
	it('adds a further page and then offers the one after it', async () => {
		const page = await open(opened(FAILED, 'a1', 'A2'));
		await page.showMore();
		expect(page.ready()).toBe(false);
		expect(asked[0].path).toContain('page_token=A2');
		await asked[0].answer(listing(['a2'], 'A3'));
		expect(page.runs()).toEqual(['a1', 'a2']);
		expect(page.ready()).toBe(true);
	});

	it('is never added to the list of another filter, nor ends its loading', async () => {
		const page = await open(opened(FAILED, 'a1', 'A2'));
		await page.showMore();
		await page.go(opened(RUNNING, 'b1', 'B2'));
		// A new read is possible at once, though the older one has no answer yet.
		expect(page.ready()).toBe(true);
		await page.showMore();
		expect(asked).toHaveLength(2);
		await asked[0].answer(listing(['a2'], 'A3'));
		expect(page.runs()).toEqual(['b1']);
		expect(page.ready()).toBe(false);
		await asked[1].answer(listing(['b2'], 'B3'));
		expect(page.runs()).toEqual(['b1', 'b2']);
		expect(page.ready()).toBe(true);
		// The token is the newer list's own.
		await page.showMore();
		expect(asked[2].path).toContain('page_token=B3');
	});

	it('changes nothing when it answers after the newer one', async () => {
		const page = await open(opened(FAILED, 'a1', 'A2'));
		await page.showMore();
		await page.go(opened(RUNNING, 'b1', 'B2'));
		await page.showMore();
		await asked[1].answer(listing(['b2'], null));
		await asked[0].answer(listing(['a2'], 'A3'));
		expect(page.runs()).toEqual(['b1', 'b2']);
		expect(page.ready()).toBe(null);
	});

	it('shows no failure on another filter, and does not end its loading', async () => {
		const page = await open(opened(FAILED, 'a1', 'A2'));
		await page.showMore();
		await page.go(opened(RUNNING, 'b1', 'B2'));
		await page.showMore();
		await asked[0].answer({ error: 'listing_timeout' }, 503);
		expect(page.text()).not.toContain('took too long');
		expect(page.ready()).toBe(false);
		await asked[1].answer({ error: 'listing_timeout' }, 503);
		// The newest read's own failure is said, and it can be tried again.
		expect(page.text()).toContain('took too long');
		expect(page.runs()).toEqual(['b1']);
		expect(page.ready()).toBe(true);
	});

	it('is not taken up when the same filter is opened again (A, B, A)', async () => {
		const page = await open(opened(FAILED, 'a1', 'A2'));
		await page.showMore();
		await page.go(opened(RUNNING, 'b1', 'B2'));
		await page.go(opened(FAILED, 'a9', 'A9'));
		// A list read anew: its own first page, and Show more ready for its own next one.
		expect(page.runs()).toEqual(['a9']);
		expect(page.ready()).toBe(true);
		await asked[0].answer(listing(['a2'], 'A3'));
		expect(page.runs()).toEqual(['a9']);
		await page.showMore();
		expect(asked[1].path).toContain('page_token=A9');
		await asked[1].answer(listing(['a8'], null));
		expect(page.runs()).toEqual(['a9', 'a8']);
	});

	it('stays with the page when only the shell is read again', async () => {
		const data = opened(FAILED, 'a1', 'A2');
		const page = await open(data);
		await page.showMore();
		// The page gets a new `data` with the same first page in it.
		await page.go({ ...data });
		expect(page.ready()).toBe(false);
		await asked[0].answer(listing(['a2'], 'A3'));
		expect(page.runs()).toEqual(['a1', 'a2']);
		await page.go({ ...data });
		expect(page.runs()).toEqual(['a1', 'a2']);
		expect(page.ready()).toBe(true);
	});

	it('changes nothing once the page is left', async () => {
		const page = await open(opened(FAILED, 'a1', 'A2'));
		await page.showMore();
		page.view.unmount();
		const next = await open(opened(RUNNING, 'b1', 'B2'));
		await asked[0].answer(listing(['a2'], 'A3'));
		expect(next.runs()).toEqual(['b1']);
		expect(next.ready()).toBe(true);
	});
});
