import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { filtersFromUrl, NO_FILTERS, type ExecutionRow, type Filters } from '#lib/executions.ts';
import { holdRequests, settled, type Asked } from '../../../../test-stubs/requests.ts';
import Page from './+page.svelte';
import type { PageProps } from './$types';

type Data = PageProps['data'];

const navigation = vi.hoisted(() => ({ goto: [] as string[] }));
vi.mock('$app/navigation', () => ({
	invalidate: async () => {},
	invalidateAll: async () => {},
	goto: async (url: string) => {
		navigation.goto.push(url);
	}
}));

const PROJECT = 'p1';
const DIGEST = `sha256:${'ab'.repeat(32)}`;
const FAILED: Filters = { ...NO_FILTERS, states: ['FAILED'] };
const RUNNING: Filters = { ...NO_FILTERS, states: ['RUNNING'] };
const RECORDED: Filters = { ...NO_FILTERS, gpu_type: 'h200', environment_digest: DIGEST };

/** The query a navigation opened, as the hash router carries it. */
function queryOf(url: string): URLSearchParams {
	const hash = new URL(url, 'http://localhost').hash.slice(1);
	const at = hash.indexOf('?');
	return new URLSearchParams(at < 0 ? '' : hash.slice(at + 1));
}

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
const opened = (
	filters: Filters,
	first: string,
	token: string | null,
	now = Date.UTC(2026, 11, 1)
): Data =>
	({
		shell: {
			session: { user_id: 'u1', display_name: 'Ada', email: null },
			projects: [{ id: PROJECT, name: 'Lab', role: 'member' }],
			invitations: 0,
			admin: false
		},
		id: PROJECT,
		filters,
		now,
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
	navigation.goto = [];
});
afterEach(() => {
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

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

describe('the execution list: recorded GPU type and environment digest filters', () => {
	/** Types into an input as the browser does: value and input event. */
	function type(input: HTMLInputElement, value: string) {
		input.value = value;
		input.dispatchEvent(new Event('input', { bubbles: true }));
	}

	/** Presses a key in an input. */
	function key(input: HTMLInputElement, name: string) {
		input.dispatchEvent(
			new KeyboardEvent('keydown', { key: name, bubbles: true, cancelable: true })
		);
	}

	const field = (page: Awaited<ReturnType<typeof open>>, id: string) =>
		page.view.container.querySelector<HTMLInputElement>(`#${id}`)!;

	it('shows both filters and asks the server for them on every page', async () => {
		const page = await open(opened(RECORDED, 'c1', 'C2'));
		expect(page.view.container.querySelector('label[for="executions-gpu-type"]')?.textContent).toBe(
			'GPU type'
		);
		expect(
			page.view.container.querySelector('label[for="executions-environment-digest"]')?.textContent
		).toBe('Environment digest');
		expect(field(page, 'executions-gpu-type').value).toBe('h200');
		expect(field(page, 'executions-environment-digest').value).toBe(DIGEST);
		expect(page.text()).toContain(`GPU type h200`);
		expect(page.text()).toContain(`environment digest ${DIGEST}`);
		await page.showMore();
		expect(asked[0].path).toContain('gpu_type=h200');
		expect(asked[0].path).toContain(`environment_digest=${encodeURIComponent(DIGEST)}`);
		expect(asked[0].path).toContain('page_token=C2');
	});

	it('applies both typed fields after a pause or Enter, and Escape clears one', async () => {
		const page = await open(opened(NO_FILTERS, 'a1', null));
		const gpu = field(page, 'executions-gpu-type');
		const digest = field(page, 'executions-environment-digest');

		type(gpu, 'h200');
		key(gpu, 'Enter');
		await settled();
		expect(navigation.goto).toHaveLength(1);
		expect(queryOf(navigation.goto[0]).get('gpu_type')).toBe('h200');
		expect(page.view.container.querySelector('[aria-busy="true"]')).not.toBeNull();

		type(digest, DIGEST);
		await new Promise((resolve) => setTimeout(resolve, 350));
		await settled();
		expect(navigation.goto).toHaveLength(2);
		expect(queryOf(navigation.goto[1]).get('gpu_type')).toBe('h200');
		expect(queryOf(navigation.goto[1]).get('environment_digest')).toBe(DIGEST);

		key(digest, 'Escape');
		await settled();
		expect(navigation.goto).toHaveLength(3);
		expect(queryOf(navigation.goto[2]).get('gpu_type')).toBe('h200');
		expect(queryOf(navigation.goto[2]).has('environment_digest')).toBe(false);
		expect(digest.value).toBe('');

		key(gpu, 'Escape');
		await settled();
		expect(navigation.goto).toHaveLength(4);
		expect(queryOf(navigation.goto[3]).toString()).toBe('');
		expect(gpu.value).toBe('');
	});

	it('marks invalid recorded filters from the address, reads nothing, and clears them', async () => {
		const invalid = filtersFromUrl(
			new URLSearchParams('gpu_type=H200&environment_digest=sha256%3Aabc')
		);
		const data = { ...opened(invalid, 'a1', null), first: null } as Data;
		const page = await open(data);
		const gpu = field(page, 'executions-gpu-type');
		const digest = field(page, 'executions-environment-digest');
		expect(gpu.value).toBe('H200');
		expect(digest.value).toBe('sha256:abc');
		expect(gpu.getAttribute('aria-invalid')).toBe('true');
		expect(digest.getAttribute('aria-invalid')).toBe('true');
		expect(gpu.getAttribute('aria-describedby')).toBe('executions-filter-errors');
		expect(digest.getAttribute('aria-describedby')).toBe('executions-filter-errors');
		expect(page.text()).toContain(
			'The GPU type isn’t a lowercase type name of up to 32 characters.'
		);
		expect(page.text()).toContain(
			'The environment digest isn’t sha256: followed by 64 lowercase hexadecimal characters.'
		);
		expect(page.runs()).toEqual([]);

		const clear = [...page.view.container.querySelectorAll('button')].find((b) =>
			b.textContent?.includes('Clear the invalid filters')
		);
		clear!.click();
		await settled();
		expect(navigation.goto).toHaveLength(1);
		expect(queryOf(navigation.goto[0]).toString()).toBe('');
		expect(gpu.value).toBe('');
		expect(digest.value).toBe('');
	});

	it('clears both recorded filters with Clear all', async () => {
		const page = await open(opened(RECORDED, 'c1', null));
		const clear = [...page.view.container.querySelectorAll('button')].find((b) =>
			b.textContent?.includes('Clear all')
		);
		clear!.click();
		await settled();
		expect(navigation.goto).toHaveLength(1);
		expect(queryOf(navigation.goto[0]).toString()).toBe('');
		expect(field(page, 'executions-gpu-type').value).toBe('');
		expect(field(page, 'executions-environment-digest').value).toBe('');
		expect(page.text()).not.toContain('filtered by');
	});

	it('keeps a newer typed value when an older read lands, then follows the newer one', async () => {
		const page = await open(opened(NO_FILTERS, 'a1', null, Date.now()));
		const gpu = field(page, 'executions-gpu-type');
		type(gpu, 'h200');
		key(gpu, 'Enter');
		await settled();
		expect(queryOf(navigation.goto.at(-1)!).get('gpu_type')).toBe('h200');
		expect(page.text()).toContain('GPU type h200');

		// A read begun before the choice carries the filters and rows of the old question.
		await page.go(opened(FAILED, 'a9', null, Date.now() - 60_000));
		expect(gpu.value).toBe('h200');
		expect(page.text()).toContain('GPU type h200');
		expect(page.text()).not.toContain('filtered by failed');
		expect(page.view.container.querySelector('[aria-busy="true"]')).not.toBeNull();

		// The newer answer brings its rows and keeps the chosen fields.
		await page.go(opened(RECORDED, 'c1', null, Date.now() + 60_000));
		expect(page.runs()).toEqual(['c1']);
		expect(gpu.value).toBe('h200');
		expect(field(page, 'executions-environment-digest').value).toBe(DIGEST);
		expect(page.text()).toContain(`environment digest ${DIGEST}`);
		expect(page.view.container.querySelector('[aria-busy="true"]')).toBeNull();
	});

	it('shows a failed read with recorded filters as a failure, not an empty list', async () => {
		const data = {
			...opened(RECORDED, 'c1', null),
			first: null,
			failure: { code: 'listing_timeout', text: 'The listing took too long.' }
		} as Data;
		const page = await open(data);
		expect(page.text()).toContain('took too long');
		expect(page.text()).not.toContain('No Executions match these filters');
		expect(page.runs()).toEqual([]);
	});
});
