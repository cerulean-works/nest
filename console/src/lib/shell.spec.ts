import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SHELL, type Shell } from './api.ts';

const loadShell = vi.fn();
vi.mock('./api.ts', async (actual) => ({
	...(await actual<typeof import('./api.ts')>()),
	loadShell: (...args: unknown[]) => loadShell(...args)
}));

const { dropShell, refreshShell, supersedeShell, takeShell } = await import('./shell.ts');

const SOMEONE: Shell = {
	session: { user_id: 'u-1', display_name: 'Ada', email: null },
	projects: [],
	invitations: 0,
	admin: false
};
const OTHER: Shell = { ...SOMEONE, session: { user_id: 'u-2', display_name: 'Bo', email: null } };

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

describe('supersedeShell', () => {
	beforeEach(() => {
		loadShell.mockReset();
		dropShell();
	});

	it('never hands on a background read older than a read the layout made itself', async () => {
		// A change took Platform away; the layout read the shell itself and shows that answer.
		const admin: Shell = { ...SOMEONE, admin: true };
		const answers: ((shell: Shell) => void)[] = [];
		loadShell.mockImplementation(() => new Promise<Shell>((resolve) => answers.push(resolve)));
		const invalidate = vi.fn(async () => void takeShell());
		const refreshing = refreshShell(fetch, false, invalidate);
		expect(takeShell()).toBeNull(); // The layout's own load finds nothing ahead...
		supersedeShell(); // ...and reads for itself, newer than the background read.
		answers[0](admin); // The background read, started before the change, answers last.
		await refreshing;
		expect(invalidate).not.toHaveBeenCalled();
		expect(takeShell()).toBeNull();
		// The next navigation reads afresh.
		const next = refreshShell(fetch, false, invalidate);
		answers[1](SOMEONE);
		await next;
		expect(invalidate).toHaveBeenCalledOnce();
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

	it('cancels the dropped read and starts a fresh one for the next navigation', async () => {
		const reads: { fetch: typeof globalThis.fetch; answer: (shell: Shell) => void }[] = [];
		loadShell.mockImplementation(
			(f: typeof globalThis.fetch) =>
				new Promise<Shell>((resolve) => reads.push({ fetch: f, answer: resolve }))
		);
		const seen: AbortSignal[] = [];
		const network = vi.fn(async (_: RequestInfo | URL, init?: RequestInit) => {
			if (init?.signal) seen.push(init.signal);
			return new Response('{}');
		});
		const invalidate = vi.fn(async () => {
			expect(await takeShell()).toBe(OTHER);
		});
		const stale = refreshShell(network, false, invalidate);
		await reads[0].fetch('/auth/session', { method: 'GET' });
		await reads[0].fetch('/auth/session/refresh', { method: 'POST' });
		dropShell(); // Signed out while the read waits; then signed in as someone else.
		expect(seen).toHaveLength(1); // Only the GET was cancellable, never the refresh POST.
		expect(seen[0].aborted).toBe(true);
		// The next navigation reads afresh instead of joining the dropped read.
		const fresh = refreshShell(network, false, invalidate);
		expect(fresh).not.toBe(stale);
		expect(reads).toHaveLength(2);
		reads[0].answer(SOMEONE); // The old session's answer, late.
		await stale;
		expect(invalidate).not.toHaveBeenCalled();
		expect(takeShell()).toBeNull();
		reads[1].answer(OTHER);
		await fresh;
		expect(invalidate).toHaveBeenCalledOnce();
	});

	it('ends a dropped read even when a navigation asked for another during it', async () => {
		const answers: ((shell: Shell) => void)[] = [];
		loadShell.mockImplementation(() => new Promise<Shell>((resolve) => answers.push(resolve)));
		const invalidate = vi.fn(async () => void takeShell());
		const stale = refreshShell(fetch, false, invalidate);
		dropShell();
		const fresh = refreshShell(fetch, false, invalidate);
		void refreshShell(fetch, false, invalidate); // joins the fresh read, not the stale one
		answers[0](SOMEONE);
		await stale;
		answers[1](OTHER);
		await vi.waitFor(() => expect(answers).toHaveLength(3));
		answers[2](OTHER);
		await fresh;
		expect(invalidate).toHaveBeenCalledTimes(2);
	});

	it('discards an answer not yet taken', async () => {
		loadShell.mockResolvedValue(SOMEONE);
		await refreshShell(fetch, false, async () => dropShell());
		expect(takeShell()).toBeNull();
	});
});
