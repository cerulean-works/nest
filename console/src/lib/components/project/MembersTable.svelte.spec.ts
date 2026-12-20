import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import MembersTable from './MembersTable.svelte';
import type { Member } from '#lib/types.ts';

const base = { created_at: '2026-01-01T00:00:00Z' };
const ada: Member = { ...base, user_id: 'u1', role: 'owner', display_name: 'Ada Lovelace' };
const bob: Member = { ...base, user_id: 'u2', role: 'member', display_name: 'Bob Stone' };

const headers = (root: HTMLElement) =>
	[...root.querySelectorAll('[role="columnheader"]')].map((h) => h.textContent?.trim());

describe('MembersTable', () => {
	it('shows no email column, search or address when the server sent none', async () => {
		const view = render(MembersTable, { members: [ada, bob], me: 'u2' });
		await expect.poll(() => headers(view.container).length).toBeGreaterThan(0);
		expect(headers(view.container)).not.toContain('Email');
		expect(view.container.querySelector('#member-search')).toBeNull();
		expect(view.container.textContent).toContain('Bob Stone');
		expect(view.container.textContent).not.toContain('@');
	});

	it('shows the column and finds members by name or email when the server sent addresses', async () => {
		const members = [
			{ ...ada, email: 'ada@example.org' },
			{ ...bob, email: 'robert@lab.example' }
		];
		const view = render(MembersTable, { members, me: 'u1' });
		await expect.poll(() => headers(view.container)).toContain('Email');
		const search = view.container.querySelector<HTMLInputElement>('#member-search')!;

		search.value = 'LAB.example';
		search.dispatchEvent(new Event('input', { bubbles: true }));
		await expect.poll(() => view.container.textContent).toContain('Bob Stone');
		expect(view.container.textContent).not.toContain('Ada Lovelace');

		search.value = 'lovelace';
		search.dispatchEvent(new Event('input', { bubbles: true }));
		await expect.poll(() => view.container.textContent).toContain('Ada Lovelace');
		expect(view.container.textContent).not.toContain('Bob Stone');
	});
});
