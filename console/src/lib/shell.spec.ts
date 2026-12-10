import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SHELL, type Shell } from './api.ts';

const loadShell = vi.fn();
vi.mock('./api.ts', async (actual) => ({
	...(await actual<typeof import('./api.ts')>()),
	loadShell: (...args: unknown[]) => loadShell(...args)
}));

const { dropShell, refreshShell, takeShell } = await import('./shell.ts');

const SOMEONE: Shell = {
	session: { user_id: 'u-1', display_name: 'Ada', email: null },
	projects: [],
	invitations: 0,
	admin: false
};

describe('refreshShell', () => {
	beforeEach(() => {
		loadShell.mockReset();
		dropShell();
	});

	it('reads the shell first, then reloads the layout with that answer once', async () => {
		loadShell.mockResolvedValue(SOMEONE);
		const order: string[] = [];
		const invalidate = vi.fn(async (dependency: string) => {
			order.push(`invalidate ${dependency}`);
			// The layout's load runs now and takes the answer instead of reading again.
			expect(await takeShell()).toBe(SOMEONE);
		});
		await refreshShell(fetch, false, invalidate);
		expect(loadShell).toHaveBeenCalledOnce();
		expect(order).toEqual([`invalidate ${SHELL}`]);
		// Taken once: a later load (a sign-out, Try again) reads the shell itself.
		expect(takeShell()).toBeNull();
	});

	it('reads once more for navigations made while a read runs, never more', async () => {
		const answers: ((shell: Shell) => void)[] = [];
		loadShell.mockImplementation(() => new Promise<Shell>((resolve) => answers.push(resolve)));
		const invalidate = vi.fn(async () => {
			takeShell();
		});
		const first = refreshShell(fetch, false, invalidate);
		// Two navigations during the first read share one read started after it.
		expect(refreshShell(fetch, false, invalidate)).toBe(first);
		expect(refreshShell(fetch, false, invalidate)).toBe(first);
		answers[0](SOMEONE);
		await vi.waitFor(() => expect(answers).toHaveLength(2));
		answers[1](SOMEONE);
		await first;
		expect(loadShell).toHaveBeenCalledTimes(2);
		expect(invalidate).toHaveBeenCalledTimes(2);
	});

	it('hands a failed read on, for the layout to show as unavailable', async () => {
		loadShell.mockRejectedValue(new Error('unreachable'));
		let taken: Promise<Shell | null> | null = null;
		await refreshShell(fetch, false, async () => {
			taken = takeShell();
		});
		await expect(taken).rejects.toThrow('unreachable');
	});

	it('hands on a signed-out answer as it is', async () => {
		loadShell.mockResolvedValue(null);
		let taken: Promise<Shell | null> | null = null;
		await refreshShell(fetch, false, async () => {
			taken = takeShell();
		});
		expect(await taken).toBeNull();
	});
});

describe('dropShell', () => {
	beforeEach(() => {
		loadShell.mockReset();
		dropShell();
	});

	it('never hands on a read still in flight at a sign-out', async () => {
		let answer!: (shell: Shell) => void;
		loadShell.mockReturnValue(new Promise<Shell>((resolve) => (answer = resolve)));
		const invalidate = vi.fn(async () => undefined);
		const refreshing = refreshShell(fetch, false, invalidate);
		dropShell(); // Signed out (here or in another tab) while the read waits.
		answer(SOMEONE); // The old session's answer arrives afterwards.
		await refreshing;
		expect(invalidate).not.toHaveBeenCalled();
		expect(takeShell()).toBeNull();
	});

	it('cancels the further read a navigation asked for before the sign-out', async () => {
		let answer!: (shell: Shell) => void;
		loadShell.mockReturnValue(new Promise<Shell>((resolve) => (answer = resolve)));
		const invalidate = vi.fn(async () => undefined);
		const refreshing = refreshShell(fetch, false, invalidate);
		void refreshShell(fetch, false, invalidate);
		dropShell();
		answer(SOMEONE);
		await refreshing;
		expect(loadShell).toHaveBeenCalledOnce();
		expect(invalidate).not.toHaveBeenCalled();
	});

	it('still reads for a navigation made after the sign-out, while the old read ran', async () => {
		const answers: ((shell: Shell | null) => void)[] = [];
		loadShell.mockImplementation(
			() => new Promise<Shell | null>((resolve) => answers.push(resolve))
		);
		const handed: (Shell | null)[] = [];
		const invalidate = vi.fn(async () => {
			handed.push(await takeShell());
		});
		const refreshing = refreshShell(fetch, false, invalidate);
		dropShell(); // Another user is noticed while the first read waits.
		void refreshShell(fetch, false, invalidate); // Then a navigation.
		answers[0](SOMEONE); // The old session's answer: dropped.
		await vi.waitFor(() => expect(answers).toHaveLength(2));
		const second: Shell = { ...SOMEONE, session: { ...SOMEONE.session, user_id: 'u-2' } };
		answers[1](second);
		await refreshing;
		expect(handed).toEqual([second]);
	});

	it('discards an answer not yet taken', async () => {
		loadShell.mockResolvedValue(SOMEONE);
		await refreshShell(fetch, false, async () => dropShell());
		expect(takeShell()).toBeNull();
	});
});
