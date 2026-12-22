import { describe, expect, it, vi } from 'vitest';
import { get, read } from './api.ts';

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });

describe('read', () => {
	it('treats a 200 refresh_needed answer like a 401: refreshes once and reads again', async () => {
		const calls: string[] = [];
		const answers = [
			json(200, { refresh_needed: true }),
			json(200, {}),
			json(200, { user_id: 'u' })
		];
		const network = vi.fn(async (path: RequestInfo | URL) => {
			calls.push(String(path));
			return answers.shift()!;
		});
		expect(await read(network, '/auth/session')).toEqual({ user_id: 'u' });
		expect(calls).toEqual(['/auth/session', '/auth/session/refresh', '/auth/session']);
	});

	it('is signed out, never a session, when the refresh ends the session', async () => {
		const answers = [json(200, { refresh_needed: true }), json(401, { error: 'unauthenticated' })];
		const network = vi.fn(async () => answers.shift()!);
		expect(await read(network, '/auth/session')).toBeNull();
	});
});

describe('get', () => {
	it('cancels the request by its signal, never the session refresh it waits on', async () => {
		const signals: (AbortSignal | null | undefined)[] = [];
		const answers = [json(401, {}), json(200, {}), json(200, { users: [] })];
		const network = vi.fn(async (_path: RequestInfo | URL, init?: RequestInit) => {
			signals.push(init?.signal);
			return answers.shift()!;
		});
		const typed = new AbortController().signal;
		expect(await get('/api/admin/users?q=ad', network, typed)).toEqual({ users: [] });
		expect(signals).toEqual([typed, undefined, typed]);
	});
});
