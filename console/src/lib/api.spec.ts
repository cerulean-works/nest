import { describe, expect, it, vi } from 'vitest';
import { read } from './api.ts';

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
