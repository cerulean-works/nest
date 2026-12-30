import type { Component } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { holdRequests, settled, type Asked } from '../../test-stubs/requests.ts';
import ProjectsPage from './+page.svelte';
import UsersPage from './users/+page.svelte';

type Answer = Record<string, unknown>;
const project = (name: string) => ({
	id: `id-${name}`,
	name,
	owner: null,
	member_count: 1,
	created_at: '2026-12-01T00:00:00Z',
	status: 'active'
});
const user = (name: string) => ({
	id: `id-${name}`,
	display_name: name,
	email: null,
	status: 'active',
	platform_roles: [],
	last_sign_in_at: null,
	created_at: '2026-12-01T00:00:00Z'
});

/** Each page: its address and its answer with the rows named, which `next` continues. */
const PAGES = {
	Projects: {
		page: ProjectsPage,
		path: '/api/admin/projects?limit=50',
		answer: (names: string[], next: string | null = null): Answer => ({
			projects: names.map(project),
			next_after: next
		})
	},
	Users: {
		page: UsersPage,
		path: '/api/admin/users?limit=50',
		answer: (names: string[], next: string | null = null): Answer => ({
			users: names.map(user),
			next_after: next
		})
	}
};
const FAILURE = { error: 'x', reason: 'x', message: 'The read failed' };

let asked: Asked[];
beforeEach(() => {
	asked = holdRequests();
});
afterEach(() => void vi.unstubAllGlobals());

/** The page with the rows `one` and `two`, and more after them. */
async function open(name: keyof typeof PAGES) {
	const { page, path, answer } = PAGES[name];
	const { container, rerender } = await render(page as unknown as Component<{ data: object }>, {
		data: { first: answer(['one', 'two'], 'token-1') }
	});
	await settled();
	const button = (label: string) =>
		[...container.querySelectorAll('button')].find((b) => b.textContent!.trim() === label);
	return {
		answer,
		/** The page's load brings a new first page. */
		async reload(names: string[], next: string) {
			await rerender({ data: { first: answer(names, next) } });
			await settled();
		},
		/** The addresses asked, without the part every one begins with. */
		asked: () =>
			asked.map((a) => {
				expect(a.path.startsWith(path)).toBe(true);
				return a.path.slice(path.length);
			}),
		names: () =>
			[...container.querySelectorAll('a[href*="id-"]')].map(
				(a) => a.getAttribute('href')!.split('id-')[1]
			),
		text: () => container.textContent!,
		alert: () => container.querySelector('[role=alert]'),
		table: () => container.querySelector('table, [role=table]')!.getAttribute('aria-label'),
		pressed: (label: string) => button(label)!.getAttribute('aria-pressed') === 'true',
		/** Whether "Load more" is offered, and whether it can be pressed. */
		more: () => (button('Load more') ? (button('Load more')!.disabled ? 'busy' : 'ready') : 'none'),
		async press(label: string, times = 1) {
			for (let i = 0; i < times; i++) button(label)!.click();
			await settled();
		},
		async search(text: string) {
			const field = container.querySelector<HTMLInputElement>('input[type=search]')!;
			field.value = text;
			field.dispatchEvent(new Event('input', { bubbles: true }));
			field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
			await settled();
		}
	};
}

describe.each(['Projects', 'Users'] as const)('the admin list of %s', (name) => {
	it('adds the next rows below, none of them twice', async () => {
		const page = await open(name);
		expect(page.names()).toEqual(['one', 'two']);
		// Pressed twice at once: one read.
		await page.press('Load more', 2);
		expect(page.asked()).toEqual(['&after=token-1']);
		expect(page.more()).toBe('busy');
		// `two` moved to the next page while the reader looked.
		await asked[0].answer(page.answer(['two', 'three'], 'token-2'));
		expect(page.names()).toEqual(['one', 'two', 'three']);
		expect(page.more()).toBe('ready');
		await page.press('Load more');
		expect(page.asked()[1]).toBe('&after=token-2');
		await asked[1].answer(page.answer(['four']));
		expect(page.names()).toEqual(['one', 'two', 'three', 'four']);
		expect(page.more()).toBe('none');
	});

	it.each(['answers', 'fails'])(
		'shows the newest search when an older one %s last',
		async (how) => {
			const page = await open(name);
			await page.search('old');
			await page.search('new');
			expect(page.asked()).toEqual(['&q=old', '&q=new']);
			await asked[1].answer(page.answer(['newest'], 'token-new'));
			if (how === 'answers') await asked[0].answer(page.answer(['older'], 'token-old'));
			else await asked[0].answer(FAILURE, 503);
			expect(page.names()).toEqual(['newest']);
			expect(page.table()).toContain('matching new');
			expect(page.text()).not.toContain('The read failed');
			await page.press('Load more');
			expect(page.asked()[2]).toBe('&q=new&after=token-new');
		}
	);

	it.each(['answers', 'fails'])(
		'stays busy with the newest search when an older one %s',
		async (how) => {
			const page = await open(name);
			await page.search('old');
			await page.search('new');
			if (how === 'answers') await asked[0].answer(page.answer(['older']));
			else await asked[0].answer(FAILURE, 503);
			expect(page.names()).toEqual(['one', 'two']);
			expect(page.more()).toBe('busy');
			expect(page.text()).not.toContain('The read failed');
			await asked[1].answer(FAILURE, 503);
			expect(page.more()).toBe('ready');
			expect(page.text()).toContain('The read failed');
		}
	);

	it.each(['answers', 'fails'])(
		'adds nothing to a new search when an earlier "Load more" %s late',
		async (how) => {
			const page = await open(name);
			await page.press('Load more');
			await page.search('new');
			await asked[1].answer(page.answer(['newest'], 'token-new'));
			if (how === 'answers') await asked[0].answer(page.answer(['three'], 'token-2'));
			else await asked[0].answer(FAILURE, 503);
			expect(page.names()).toEqual(['newest']);
			expect(page.text()).not.toContain('The read failed');
			expect(page.more()).toBe('ready');
			await page.press('Load more');
			expect(page.asked()[2]).toBe('&q=new&after=token-new');
		}
	);

	it('goes on with the list on show after a search that failed', async () => {
		const page = await open(name);
		await page.search('good');
		await asked[0].answer(page.answer(['found'], 'token-good'));
		await page.search('bad');
		await asked[1].answer(FAILURE, 503);
		expect(page.names()).toEqual(['found']);
		expect(page.table()).toContain('matching good');
		expect(page.text()).toContain('The read failed');
		await page.press('Load more');
		expect(page.asked()[2]).toBe('&q=good&after=token-good');
		expect(page.text()).not.toContain('The read failed');
		await asked[2].answer(page.answer(['more']));
		expect(page.names()).toEqual(['found', 'more']);
	});

	it('adds nothing to a first page that the load brought meanwhile', async () => {
		const page = await open(name);
		await page.press('Load more');
		await page.reload(['new one'], 'token-new');
		await asked[0].answer(page.answer(['three'], 'token-2'));
		expect(page.names()).toEqual(['new one']);
		expect(page.more()).toBe('ready');
		await page.press('Load more');
		expect(page.asked()[1]).toBe('&after=token-new');
	});

	it('shows no failure of an earlier "Load more" on a first page that the load brought', async () => {
		const page = await open(name);
		await page.press('Load more');
		await page.reload(['new one'], 'token-new');
		// The new list waits for nothing.
		expect(page.more()).toBe('ready');
		await asked[0].answer(FAILURE, 503);
		expect(page.text()).not.toContain('The read failed');
		await page.press('Load more');
		await asked[1].answer(FAILURE, 503);
		expect(page.text()).toContain('The read failed');
		await page.reload(['newer one'], 'token-newer');
		expect(page.text()).not.toContain('The read failed');
		await page.press('Load more');
		expect(page.asked()).toEqual(['&after=token-1', '&after=token-new', '&after=token-newer']);
	});

	it('still waits for a search when the load brings a new first page', async () => {
		const page = await open(name);
		await page.search('new');
		await page.reload(['new one'], 'token-new');
		expect(page.more()).toBe('busy');
		await asked[0].answer(FAILURE, 503);
		expect(page.names()).toEqual(['new one']);
		expect(page.more()).toBe('ready');
		expect(page.text()).toContain('The read failed');
	});

	it('shows no failure to a reader who is no longer a platform admin', async () => {
		const page = await open(name);
		await page.press('Load more');
		// The shell is read again and drops the page.
		await asked[0].answer({ ...FAILURE, reason: 'platform_admin_required' }, 403);
		expect(page.alert()).toBeNull();
		expect(page.more()).toBe('ready');
	});

	it('can load more again after that failed', async () => {
		const page = await open(name);
		await page.press('Load more');
		await asked[0].lose();
		expect(page.names()).toEqual(['one', 'two']);
		expect(page.alert()).not.toBeNull();
		expect(page.more()).toBe('ready');
		await page.press('Load more');
		expect(page.asked()).toEqual(['&after=token-1', '&after=token-1']);
		await asked[1].answer(page.answer(['three']));
		expect(page.names()).toEqual(['one', 'two', 'three']);
	});
});

describe('the admin list of Users', () => {
	it('asks for a search of one letter as for none', async () => {
		const page = await open('Users');
		await page.search('a');
		expect(page.asked()).toEqual(['']);
		await asked[0].answer(page.answer(['one']));
		expect(page.table()).toBe('Users');
	});

	it('asks for the view, the order and the search together', async () => {
		const page = await open('Users');
		await page.search('ada');
		await page.press('Deleted');
		await page.press('Last sign-in');
		expect(page.asked()).toEqual([
			'&q=ada',
			'&deleted=true&q=ada',
			'&deleted=true&sort=last_sign_in&q=ada'
		]);
		await asked[2].answer(page.answer(['gone'], 'token-gone'));
		expect(page.table()).toBe('Deleted users matching ada');
		await page.press('Load more');
		expect(page.asked()[3]).toBe('&deleted=true&sort=last_sign_in&q=ada&after=token-gone');
	});

	const CHANGES = [
		['Deleted', 'Current', '&deleted=true'],
		['Last sign-in', 'Joined', '&sort=last_sign_in']
	] as const;

	it.each(CHANGES)(
		'goes back to the list on show after a change to %s that failed',
		async (label, before, query) => {
			const page = await open('Users');
			const pressed = () => [page.pressed(before), page.pressed(label)];
			expect(pressed()).toEqual([true, false]);
			await page.press(label);
			expect(pressed()).toEqual([false, true]);
			await asked[0].answer(FAILURE, 503);
			expect(page.names()).toEqual(['one', 'two']);
			expect(page.text()).toContain('The read failed');
			expect(pressed()).toEqual([true, false]);
			// The choice on show reads nothing; the one that failed is read again.
			await page.press(before);
			expect(page.asked()).toEqual([query]);
			await page.press(label);
			expect(page.asked()).toEqual([query, query]);
			await asked[1].answer(page.answer(['three']));
			expect(page.names()).toEqual(['three']);
			expect(pressed()).toEqual([false, true]);
		}
	);

	it.each(CHANGES)(
		'loads more of the list on show after a change to %s that failed',
		async (label, before) => {
			const page = await open('Users');
			await page.press(label);
			await asked[0].answer(FAILURE, 503);
			await page.press('Load more');
			expect(page.asked()[1]).toBe('&after=token-1');
			await asked[1].answer(page.answer(['three']));
			expect(page.names()).toEqual(['one', 'two', 'three']);
			expect(page.pressed(before)).toBe(true);
			expect(page.pressed(label)).toBe(false);
		}
	);

	it.each(CHANGES)(
		'can go back while a change to %s is on its way',
		async (label, before, query) => {
			const page = await open('Users');
			await page.press(label);
			await page.press(before);
			expect(page.asked()).toEqual([query, '']);
			await asked[1].answer(page.answer(['now']));
			await asked[0].answer(page.answer(['late']));
			expect(page.names()).toEqual(['now']);
			expect(page.pressed(before)).toBe(true);
		}
	);

	it('keeps the newest choice when an older one fails', async () => {
		const page = await open('Users');
		await page.press('Deleted');
		await page.press('Last sign-in');
		await asked[0].answer(FAILURE, 503);
		expect(page.pressed('Deleted')).toBe(true);
		expect(page.pressed('Last sign-in')).toBe(true);
		expect(page.text()).not.toContain('The read failed');
		await asked[1].answer(page.answer(['gone'], 'token-gone'));
		expect(page.table()).toBe('Deleted users');
		// A further change that fails goes back to this list, not to the first one.
		await page.press('Current');
		await asked[2].answer(FAILURE, 503);
		expect(page.pressed('Deleted')).toBe(true);
		expect(page.pressed('Last sign-in')).toBe(true);
	});

	it('keeps the search as typed after a change that failed', async () => {
		const page = await open('Users');
		await page.search('ada');
		await asked[0].answer(FAILURE, 503);
		await page.press('Deleted');
		await asked[1].answer(FAILURE, 503);
		await page.press('Deleted');
		expect(page.asked()).toEqual(['&q=ada', '&deleted=true&q=ada', '&deleted=true&q=ada']);
	});

	it('names the list on show, not the view that is still being read or failed', async () => {
		const page = await open('Users');
		const NOTE = 'Deleted users, kept as records.';
		await page.press('Deleted');
		expect(page.pressed('Deleted')).toBe(true);
		expect(page.table()).toBe('Users');
		expect(page.text()).not.toContain(NOTE);
		await asked[0].answer(FAILURE, 503);
		expect(page.table()).toBe('Users');
		expect(page.text()).not.toContain(NOTE);
		await page.search('');
		await asked[1].answer(page.answer([]));
		expect(page.text()).toContain('Nobody has signed in yet');
		await page.press('Deleted');
		expect(page.text()).toContain('Nobody has signed in yet');
		await asked[2].answer(page.answer([]));
		expect(page.table()).toBe('Deleted users');
		expect(page.text()).toContain('No user has been deleted');
		expect(page.text()).toContain(NOTE);
	});
});
