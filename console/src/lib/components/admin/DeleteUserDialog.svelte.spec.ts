import { flushSync } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { holdRequests, settled, type Asked } from '../../../test-stubs/requests.ts';
import type { DirectoryUser } from '#lib/types.ts';
import DeleteUserDialog from './DeleteUserDialog.svelte';

const user = (id: string) =>
	({ id, display_name: `Name ${id}`, email: `${id}@example.org` }) as DirectoryUser;
/** An impact told apart by its count of sessions. */
const impact = (sessions: number) => ({
	owned_projects: [],
	sole_admin_projects: [],
	sole_org_admin: [],
	sole_org_admin_organizations: [],
	project_memberships: 0,
	organization_memberships: 0,
	active_executions: 0,
	active_sessions: sessions,
	pending_invitations: 0,
	hpc_bindings: 0,
	blockers: []
});
const FAILURE = { error: 'x', reason: 'x', message: 'The older failure' };

let asked: Asked[];
beforeEach(() => {
	asked = holdRequests();
});
afterEach(() => void vi.unstubAllGlobals());

/** The dialog open for the user `a`, its impact asked for. */
async function opened() {
	const { rerender } = await render(DeleteUserDialog, { open: true, user: user('a') });
	const set = async (props: { open?: boolean; user?: DirectoryUser }) => {
		await rerender(props);
		flushSync();
		await settled();
	};
	await settled();
	expect(asked.map((a) => a.path)).toEqual(['/api/admin/users/a/deletion-impact']);
	return { set, text: () => document.querySelector('[role=dialog]')?.textContent ?? '' };
}
const CHECKING = /Checking/;

describe('DeleteUserDialog: the impact of a deletion', () => {
	it.each(['answers', 'fails'])(
		'is that of the newest opening, also when the one before %s last',
		async (how) => {
			const { set, text } = await opened();
			await set({ open: false });
			await set({ open: true });
			expect(asked).toHaveLength(2);
			await asked[1].answer(impact(22));
			if (how === 'answers') await asked[0].answer(impact(11));
			else await asked[0].answer(FAILURE, 503);
			expect(text()).toContain('22 sessions');
			expect(text()).not.toContain('11 sessions');
			expect(text()).not.toContain('The older failure');
		}
	);

	it.each(['answers', 'fails'])(
		'is still being read when only the opening before %s',
		async (how) => {
			const { set, text } = await opened();
			await set({ open: false });
			await set({ open: true });
			if (how === 'answers') await asked[0].answer(impact(11));
			else await asked[0].answer(FAILURE, 503);
			expect(text()).toMatch(CHECKING);
			expect(text()).not.toContain('11 sessions');
			expect(text()).not.toContain('The older failure');
			await asked[1].answer(impact(22));
			expect(text()).toContain('22 sessions');
		}
	);

	it('is not shown from an earlier opening while it is read again', async () => {
		const { set, text } = await opened();
		await asked[0].answer(impact(11));
		expect(text()).toContain('11 sessions');
		await set({ open: false });
		await set({ open: true });
		expect(text()).toMatch(CHECKING);
		expect(text()).not.toContain('11 sessions');
	});

	it('is read again at the next opening after it could not be read', async () => {
		const { set, text } = await opened();
		await asked[0].answer(FAILURE, 503);
		expect(text()).toContain('The older failure');
		await set({ open: false });
		await set({ open: true });
		expect(text()).toMatch(CHECKING);
		expect(text()).not.toContain('The older failure');
		await asked[1].answer(impact(22));
		expect(text()).toContain('22 sessions');
	});

	it('is confirmed anew at each opening', async () => {
		const { set } = await opened();
		const field = () => document.querySelector<HTMLInputElement>('#delete-confirm')!;
		const submit = () =>
			[...document.querySelectorAll<HTMLButtonElement>('[role=dialog] button')].find(
				(b) => b.textContent!.trim() === 'Delete user'
			)!;
		await asked[0].answer(impact(11));
		expect(submit().disabled).toBe(true);
		field().value = 'a@example.org';
		field().dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		expect(submit().disabled).toBe(false);
		await set({ open: false });
		await set({ open: true });
		await asked[1].answer(impact(22));
		expect(field().value).toBe('');
		expect(submit().disabled).toBe(true);
	});

	it('is read again for another user shown while it is open', async () => {
		const { set, text } = await opened();
		await set({ user: user('b') });
		expect(asked.map((a) => a.path)).toEqual([
			'/api/admin/users/a/deletion-impact',
			'/api/admin/users/b/deletion-impact'
		]);
		await asked[0].answer(impact(11));
		expect(text()).toMatch(CHECKING);
		await asked[1].answer(impact(22));
		expect(text()).toContain('22 sessions');
	});

	it('is not read again when the same user is read again', async () => {
		const { set, text } = await opened();
		await asked[0].answer(impact(11));
		await set({ user: { ...user('a'), display_name: 'Renamed' } });
		expect(asked).toHaveLength(1);
		expect(text()).toContain('11 sessions');
	});
});
