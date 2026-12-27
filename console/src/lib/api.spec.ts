import { describe, expect, it, vi } from 'vitest';
import {
	ApiError,
	call,
	get,
	MalformedResponseError,
	post,
	read,
	RequestTimeoutError
} from './api.ts';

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

describe('call auth preflight', () => {
	it('gives the session check 5 seconds for its answer and body, then lets the request proceed', async () => {
		vi.useFakeTimers();
		try {
			for (const mode of ['answer', 'body'] as const) {
				vi.resetModules();
				vi.stubGlobal('document', { cookie: '' });
				const { call } = await import('./api.ts');
				let probes = 0;
				let probeSignal: AbortSignal | undefined;
				const network: typeof globalThis.fetch = async (path, init) => {
					if (String(path) === '/auth/session') {
						probes += 1;
						probeSignal = init?.signal as AbortSignal | undefined;
						if (mode === 'answer') return new Promise<Response>(() => {});
						return {
							ok: true,
							json: () => new Promise<never>(() => {})
						} as unknown as Response;
					}
					return json(200, { ok: true });
				};
				const pending = call<unknown>('GET', '/api/admin/settings', {}, network, 10_000);
				await vi.advanceTimersByTimeAsync(4_999);
				expect(probes).toBe(1);
				await vi.advanceTimersByTimeAsync(1);
				await expect(pending).resolves.toEqual({ ok: true });
				expect(probeSignal?.aborted).toBe(true);
				// It counts as done: a later request does not ask again.
				await expect(
					call<unknown>('GET', '/api/admin/settings', {}, network, 10_000)
				).resolves.toEqual({ ok: true });
				expect(probes).toBe(1);
				vi.unstubAllGlobals();
			}
		} finally {
			vi.useRealTimers();
			vi.unstubAllGlobals();
		}
	});

	it('keeps a refresh running after a caller times out, shares it, then retries after 30 seconds', async () => {
		vi.useFakeTimers();
		vi.resetModules();
		vi.stubGlobal('document', { cookie: 'nest_access_exp=1' });
		try {
			const { call, RequestTimeoutError } = await import('./api.ts');
			let refreshes = 0;
			let refreshSignal: AbortSignal | undefined;
			let settingsCalls = 0;
			const network: typeof globalThis.fetch = async (path, init) => {
				if (String(path) === '/auth/session/refresh') {
					refreshes += 1;
					if (refreshes === 1) {
						refreshSignal = init?.signal as AbortSignal | undefined;
						return new Promise<Response>(() => {});
					}
					return json(200, {});
				}
				settingsCalls += 1;
				return json(200, { ok: true });
			};
			const first = call<unknown>('GET', '/api/admin/settings', {}, network, 10_000).then(
				() => null,
				(failure) => failure
			);
			expect(refreshes).toBe(1);
			await vi.advanceTimersByTimeAsync(10_000);
			expect(await first).toBeInstanceOf(RequestTimeoutError);
			expect(refreshSignal?.aborted).toBe(false);
			expect(refreshes).toBe(1);
			expect(settingsCalls).toBe(0);

			// A second caller joins the same refresh instead of sending another.
			const second = call<unknown>('GET', '/api/admin/settings', {}, network, 10_000).then(
				() => null,
				(failure) => failure
			);
			expect(refreshes).toBe(1);
			await vi.advanceTimersByTimeAsync(10_000);
			expect(await second).toBeInstanceOf(RequestTimeoutError);
			expect(refreshSignal?.aborted).toBe(false);
			expect(refreshes).toBe(1);
			expect(settingsCalls).toBe(0);

			// The refresh's own 30-second limit settles it; a new try sends a fresh refresh.
			await vi.advanceTimersByTimeAsync(10_000);
			expect(refreshSignal?.aborted).toBe(true);
			await expect(
				call<unknown>('GET', '/api/admin/settings', {}, network, 10_000)
			).resolves.toEqual({ ok: true });
			expect(refreshes).toBe(2);
			expect(settingsCalls).toBe(1);
		} finally {
			vi.useRealTimers();
			vi.unstubAllGlobals();
		}
	});

	it('settles a hung refresh at 30 seconds and releases the Web Lock as a failure', async () => {
		vi.useFakeTimers();
		vi.resetModules();
		const expiry = Math.floor(Date.now() / 1000) + 3600;
		vi.stubGlobal('document', { cookie: `nest_access_exp=${expiry}` });
		let lockName = '';
		let lockReleased = false;
		vi.stubGlobal('navigator', {
			locks: {
				request: async (name: string, callback: () => Promise<boolean>) => {
					lockName = name;
					try {
						return await callback();
					} finally {
						lockReleased = true;
					}
				}
			}
		});
		try {
			const { call, RequestTimeoutError, SignedOut } = await import('./api.ts');
			let refreshes = 0;
			const network: typeof globalThis.fetch = async (path) => {
				if (String(path) === '/auth/session/refresh') {
					refreshes += 1;
					// Ignores the abort signal on purpose.
					return new Promise<Response>(() => {});
				}
				return json(401, { error: 'unauthenticated' });
			};
			const outcome = call<unknown>('GET', '/api/admin/settings', {}, network).then(
				() => null,
				(failure) => failure
			);
			await vi.advanceTimersByTimeAsync(0);
			expect(refreshes).toBe(1);
			expect(lockReleased).toBe(false);
			await vi.advanceTimersByTimeAsync(29_999);
			expect(lockReleased).toBe(false);
			await vi.advanceTimersByTimeAsync(1);
			const failure = await outcome;
			expect(failure).toBeInstanceOf(RequestTimeoutError);
			expect(failure).not.toBeInstanceOf(SignedOut);
			expect(lockName).toBe('nest-session-refresh');
			expect(lockReleased).toBe(true);
		} finally {
			vi.useRealTimers();
			vi.unstubAllGlobals();
		}
	});

	it('keeps sharing one refresh between concurrent callers', async () => {
		vi.resetModules();
		vi.stubGlobal('document', { cookie: 'nest_access_exp=1' });
		try {
			const { call } = await import('./api.ts');
			let refreshes = 0;
			let release!: (response: Response) => void;
			const network: typeof globalThis.fetch = async (path) => {
				if (String(path) === '/auth/session/refresh') {
					refreshes += 1;
					return new Promise<Response>((resolve) => (release = resolve));
				}
				return json(200, { ok: true });
			};
			const first = call<unknown>('GET', '/api/admin/settings', {}, network, 1000);
			const second = call<unknown>('GET', '/api/admin/settings', {}, network, 1000);
			expect(refreshes).toBe(1);
			release(json(200, {}));
			await expect(Promise.all([first, second])).resolves.toEqual([{ ok: true }, { ok: true }]);
			expect(refreshes).toBe(1);
		} finally {
			vi.unstubAllGlobals();
		}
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

	it('has no time limit unless the caller passes one', async () => {
		vi.useFakeTimers();
		try {
			const answer = async (
				run: (network: typeof globalThis.fetch) => Promise<unknown>
			): Promise<void> => {
				let release!: (response: Response) => void;
				const network: typeof globalThis.fetch = () =>
					new Promise<Response>((resolve) => {
						release = resolve;
					});
				const outcome = run(network).then(
					(value) => ({ value }),
					(failure) => ({ failure })
				);
				await vi.advanceTimersByTimeAsync(60_000);
				release(json(200, { ok: true }));
				await expect(outcome).resolves.toEqual({ value: { ok: true } });
			};
			await answer((network) => call<unknown>('GET', '/api/x', {}, network));
			await answer((network) => get<unknown>('/api/x', network));
			await answer((network) => post<unknown>('/api/x', {}, network));
		} finally {
			vi.useRealTimers();
		}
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
