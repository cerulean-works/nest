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

	it('shares one read between navigations made while it runs', async () => {
		let answer!: (shell: Shell) => void;
		loadShell.mockReturnValue(new Promise<Shell>((resolve) => (answer = resolve)));
		const invalidate = vi.fn(async () => {
			takeShell();
		});
		const first = refreshShell(fetch, false, invalidate);
		const second = refreshShell(fetch, false, invalidate);
		expect(second).toBe(first);
		answer(SOMEONE);
		await first;
		expect(loadShell).toHaveBeenCalledOnce();
		expect(invalidate).toHaveBeenCalledOnce();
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
	it('discards an answer not yet taken', async () => {
		loadShell.mockResolvedValue(SOMEONE);
		await refreshShell(fetch, false, async () => dropShell());
		expect(takeShell()).toBeNull();
	});
});
