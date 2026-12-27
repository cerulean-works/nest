import { describe, expect, it, vi } from 'vitest';
import { ApiError, call, MalformedResponseError, read, RequestTimeoutError } from './api.ts';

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

describe('call', () => {
	it('rejects a successful answer that is not a JSON object', async () => {
		for (const body of ['not json', 'null', '[]', '"text"']) {
			const network = vi.fn(async () => new Response(body, { status: 200 }));
			await expect(call('GET', '/api/x', {}, network)).rejects.toBeInstanceOf(
				MalformedResponseError
			);
		}
	});

	it('keeps a non-JSON refusal as an ApiError', async () => {
		const network = vi.fn(async () => new Response('proxy error', { status: 502 }));
		await expect(call('GET', '/api/x', {}, network)).rejects.toMatchObject({
			status: 502
		});
		await expect(call('GET', '/api/x', {}, network)).rejects.toBeInstanceOf(ApiError);
	});

	it('times out a request that never answers, even if fetch ignores the signal', async () => {
		let signal: AbortSignal | undefined;
		const hang: typeof globalThis.fetch = (_input, init) => {
			signal = init?.signal as AbortSignal | undefined;
			return new Promise<Response>(() => {});
		};
		await expect(call('GET', '/api/x', {}, hang, 20)).rejects.toBeInstanceOf(RequestTimeoutError);
		expect(signal).toBeInstanceOf(AbortSignal);
		expect(signal?.aborted).toBe(true);
	});
});
