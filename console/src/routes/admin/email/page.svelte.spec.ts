import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { page as current } from '$app/state';
import type { TestEmail } from '#lib/types.ts';
import { holdRequests, settled, type Asked } from '../../../test-stubs/requests.ts';
import Page from './+page.svelte';
import type { PageProps } from './$types';

/** The page's own pause between two reads of the history. */
const POLL_MS = 3000;

const mail = (id: number, status: TestEmail['status']): TestEmail => ({
	id,
	request_id: `r${id}`,
	requested_by: { id: 'u1', name: 'Ada' },
	recipient_hint: `mail-${id}@example.org`,
	status,
	attempts: status === 'pending' ? 0 : 1,
	max_attempts: 5,
	last_error: null,
	last_error_kind: null,
	created_at: '2026-12-01T00:00:00Z',
	updated_at: '2026-12-01T00:00:00Z',
	next_attempt_at: '2026-12-01T00:00:00Z',
	sent_at: status === 'sent' ? '2026-12-01T00:00:00Z' : null
});

const history = (...tests: TestEmail[]) => ({ tests }) as unknown as Record<string, unknown>;
const queued = (id: number) => mail(id, 'pending') as unknown as Record<string, unknown>;

let asked: Asked[];
const reads = () => asked.filter((a) => a.method === 'GET');
const sends = () => asked.filter((a) => a.method === 'POST');

async function open(...tests: TestEmail[]) {
	const session = { user_id: 'u1', display_name: 'Ada', email: 'ada@example.org' };
	current.data = { shell: { session, projects: [], invitations: 0, admin: true } };
	const data = {
		settings: {
			enabled: true,
			provider: 'smtp',
			sender: 'nest@example.org',
			tls_mode: 'starttls',
			authenticated: true,
			custom_ca: false,
			max_attempts: 5,
			public_url: 'https://nest.example.org',
			limits: {
				per_admin_per_hour: 10,
				per_deployment_per_hour: 20,
				unsent: 5,
				history_days: 7,
				history_size: 20
			}
		},
		tests
	};
	const view = render(Page, { data } as unknown as PageProps);
	await settled();
	const button = (name: string) =>
		[...view.container.querySelectorAll('button')].find((b) => b.textContent?.trim() === name)!;
	return {
		view,
		text: () => view.container.textContent ?? '',
		/** The IDs of the messages listed, newest first. */
		listed: () => [
			...new Set(
				[...(view.container.textContent ?? '').matchAll(/mail-(\d)@/g)].map((x) => Number(x[1]))
			)
		],
		refreshing: () => button('Refresh').disabled,
		async refresh() {
			button('Refresh').click();
			await settled();
		},
		async send() {
			view.container.querySelector('form')!.requestSubmit();
			await settled();
		}
	};
}

/** Lets the pause between two reads pass, on the test's own clock. */
async function pause() {
	vi.advanceTimersByTime(POLL_MS);
	await settled();
}

beforeEach(() => {
	vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
	asked = holdRequests();
});
afterEach(() => {
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

describe('test e-mails: a history read that began before a test was queued', () => {
	it.each(['answers', 'fails'])('keeps the test and goes on polling when it %s', async (how) => {
		const page = await open(mail(1, 'sent'));
		await page.refresh();
		await page.send();
		await sends()[0].answer(queued(2));
		expect(page.listed()).toEqual([2, 1]);
		if (how === 'answers') await reads()[0].answer(history(mail(1, 'sent')));
		else await reads()[0].answer({ error: 'x', reason: 'x', message: 'The older failure' }, 503);
		expect(page.listed()).toEqual([2, 1]);
		expect(page.text()).not.toContain('The older failure');
		// The read that took its place knows the test; it is still on its way.
		expect(reads()).toHaveLength(2);
		expect(page.refreshing()).toBe(true);
		await reads()[1].answer(history(mail(2, 'sending'), mail(1, 'sent')));
		expect(page.listed()).toEqual([2, 1]);
		expect(page.refreshing()).toBe(false);
		await pause();
		expect(reads()).toHaveLength(3);
		await reads()[2].answer(history(mail(2, 'sent'), mail(1, 'sent')));
		// Everything has been sent: nothing is left to watch.
		await pause();
		expect(reads()).toHaveLength(3);
	});

	it('changes nothing when it answers after the read that took its place', async () => {
		const page = await open(mail(1, 'sent'));
		await page.refresh();
		await page.send();
		await sends()[0].answer(queued(2));
		expect(reads()).toHaveLength(2);
		await reads()[1].answer(history(mail(2, 'sending'), mail(1, 'sent')));
		await reads()[0].answer(history(mail(1, 'sent')));
		expect(page.listed()).toEqual([2, 1]);
		await pause();
		expect(reads()).toHaveLength(3);
	});

	it('keeps both of two tests queued one after the other', async () => {
		const page = await open();
		await page.refresh();
		await page.send();
		await sends()[0].answer(queued(1));
		await page.send();
		await sends()[1].answer(queued(2));
		expect(page.listed()).toEqual([2, 1]);
		// Before the first test, and between the two.
		await reads()[0].answer(history());
		expect(page.listed()).toEqual([2, 1]);
		expect(reads()).toHaveLength(3);
		await reads()[1].answer(history(mail(1, 'sent')));
		expect(page.listed()).toEqual([2, 1]);
		await reads()[2].answer(history(mail(2, 'pending'), mail(1, 'sent')));
		expect(page.listed()).toEqual([2, 1]);
		await pause();
		expect(reads()).toHaveLength(4);
	});

	it('keeps the test and goes on polling when the read after it fails', async () => {
		const page = await open();
		await page.refresh();
		await page.send();
		await sends()[0].answer(queued(1));
		expect(reads()).toHaveLength(2);
		await reads()[1].answer({ error: 'x', reason: 'x', message: 'The newer failure' }, 503);
		expect(page.text()).toContain('The newer failure');
		expect(page.listed()).toEqual([1]);
		expect(page.refreshing()).toBe(false);
		await pause();
		expect(reads()).toHaveLength(3);
		await reads()[2].answer(history(mail(1, 'sent')));
		expect(page.text()).not.toContain('The newer failure');
	});
});

describe('test e-mails: watching', () => {
	it('reads nothing extra when a test is queued with no read on its way', async () => {
		const page = await open();
		await page.send();
		await sends()[0].answer(queued(1));
		expect(page.listed()).toEqual([1]);
		expect(reads()).toHaveLength(0);
		await pause();
		expect(reads()).toHaveLength(1);
	});

	it('goes on after a read that never ends, which changes nothing if it answers later', async () => {
		const page = await open();
		await page.refresh();
		await page.send();
		await sends()[0].answer(queued(1));
		// The read that took the first one's place gets no answer.
		vi.advanceTimersByTime(29_999);
		await settled();
		expect(page.refreshing()).toBe(true);
		vi.advanceTimersByTime(1);
		await settled();
		expect(page.refreshing()).toBe(false);
		expect(page.text()).toContain('Nest couldn’t be reached');
		expect(page.listed()).toEqual([1]);
		await pause();
		expect(reads()).toHaveLength(3);
		await reads()[1].answer(history());
		expect(page.listed()).toEqual([1]);
		await reads()[2].answer(history(mail(1, 'sent')));
		expect(page.text()).toContain('Accepted by SMTP');
		expect(page.text()).not.toContain('Nest couldn’t be reached');
	});

	it('stops when the page is left, also with a read on its way', async () => {
		const page = await open(mail(1, 'pending'));
		await pause();
		expect(reads()).toHaveLength(1);
		page.view.unmount();
		await reads()[0].answer(history(mail(1, 'pending')));
		await pause();
		expect(reads()).toHaveLength(1);
	});
});
