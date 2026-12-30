import { flushSync } from 'svelte';
import { vi } from 'vitest';

/** A request the page made, waiting until the test answers it. */
export interface Asked {
	method: string;
	path: string;
	/** Answers with `body`; the page has handled it on return. */
	answer: (body: Record<string, unknown>, status?: number) => Promise<void>;
	/** Ends it with no answer, as a lost connection does; the page has handled it on return. */
	lose: () => Promise<void>;
}

/**
 * Everything the page does without waiting for a further answer has been done on return. An
 * answer is made of promises only, so all it leads to runs before the next message event: this
 * waits for no time to pass.
 */
export async function settled() {
	for (let i = 0; i < 2; i++) {
		await new Promise<void>((resolve) => {
			const { port1, port2 } = new MessageChannel();
			port1.onmessage = () => resolve();
			port2.postMessage(null);
		});
		flushSync();
	}
}

/**
 * Takes the place of `fetch`: each request waits in the list returned, in the order made, so a
 * test answers them in any order. Only the session check is answered at once. Undone by
 * `vi.unstubAllGlobals()`.
 */
export function holdRequests(): Asked[] {
	const asked: Asked[] = [];
	vi.stubGlobal('fetch', (input: RequestInfo | URL, init?: RequestInit) => {
		const path = String(input);
		const reply = (body: Record<string, unknown>, status: number) =>
			({
				ok: status < 400,
				status,
				headers: new Headers(),
				text: async () => JSON.stringify(body),
				json: async () => body
			}) as Response;
		if (path === '/auth/session') return Promise.resolve(reply({}, 200));
		return new Promise<Response>((resolve, reject) => {
			asked.push({
				method: init?.method ?? 'GET',
				path,
				answer: (body, status = 200) => {
					resolve(reply(body, status));
					return settled();
				},
				lose: () => {
					reject(new TypeError('Failed to fetch'));
					return settled();
				}
			});
		});
	});
	return asked;
}
