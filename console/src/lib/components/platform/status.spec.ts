import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '#lib/api.ts';
import { describe as describeFailure } from '#lib/messages.ts';
import { m } from '#lib/paraglide/messages.js';
import type { PlatformStorage } from '#lib/types.ts';
import { readPlatformStorage, STORAGE_TIMEOUT_MS } from './status.ts';

const storage: PlatformStorage = {
	archive: { pending: 0, archived: 2, failed: 1, refused: 1 },
	sweep: { swept: 2, refused: 0 },
	input_deletion: { deleted: 2, missing: 0, refused: 0 },
	disk: { level: 'ok', used_percent: 41, checked_at: '2026-12-10T10:00:00Z' }
};

const json = (status: number, body: unknown) =>
	new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

async function read(body: unknown, status = 200, slug = 'nano') {
	const calls: string[] = [];
	const fetch = vi.fn(async (input: RequestInfo | URL) => {
		calls.push(String(input));
		return json(status, body);
	});
	const result = await readPlatformStorage(slug, fetch);
	return { result, calls };
}

describe('readPlatformStorage', () => {
	it('reads only the storage route for the encoded slug and returns the answer', async () => {
		const slug = 'lab one/β';
		const { result, calls } = await read(storage, 200, slug);
		expect(calls).toEqual([`/api/admin/platforms/${encodeURIComponent(slug)}/storage`]);
		expect(result).toEqual({ storage, error: null });
	});

	it('accepts no disk check and an unknown disk level with no percentage', async () => {
		const none = await read({ ...storage, disk: null });
		expect(none.result).toEqual({ storage: { ...storage, disk: null }, error: null });
		const unknown = await read({
			...storage,
			disk: { level: 'unknown', used_percent: null, checked_at: '2026-12-10T10:00:00Z' }
		});
		expect(unknown.result).toEqual({
			storage: {
				...storage,
				disk: { level: 'unknown', used_percent: null, checked_at: '2026-12-10T10:00:00Z' }
			},
			error: null
		});
	});

	it('ignores extra fields so the storage API can grow', async () => {
		const withExtras = {
			...storage,
			future_top: true,
			archive: { ...storage.archive, extra: 1 },
			sweep: { ...storage.sweep, extra: 2 },
			input_deletion: { ...storage.input_deletion, extra: 3 },
			disk: { ...storage.disk!, extra: 4 }
		};
		const { result } = await read(withExtras);
		expect(result).toEqual({ storage, error: null });
		expect(result.storage).toEqual(storage);
		expect(result.storage).not.toHaveProperty('future_top');
		expect(result.storage?.archive).not.toHaveProperty('extra');
		expect(result.storage?.sweep).not.toHaveProperty('extra');
		expect(result.storage?.input_deletion).not.toHaveProperty('extra');
		expect(result.storage?.disk).not.toHaveProperty('extra');
	});

	it('keeps a refused read as its own error', async () => {
		const body = { error: 'storage_unavailable' };
		const { result } = await read(body, 503);
		expect(result.storage).toBeNull();
		expect(result.error).toBe(
			describeFailure(new ApiError(503, 'storage_unavailable', null, body))
		);
		expect(result.error).toBeTruthy();
	});

	it('reports a non-JSON 200 answer as malformed instead of an empty storage', async () => {
		const fetch = vi.fn(async () => new Response('not json', { status: 200 }));
		expect(await readPlatformStorage('nano', fetch)).toEqual({
			storage: null,
			error: m.platforms_storage_malformed()
		});
	});

	const malformed: [string, unknown][] = [
		['an empty object', {}],
		['a null answer', null],
		['an array answer', []],
		['a string answer', 'storage'],
		['a missing archive group', { ...storage, archive: null }],
		['an archive that is an array', { ...storage, archive: [] }],
		['a missing sweep group', { ...storage, sweep: null }],
		['a missing input deletion group', { ...storage, input_deletion: null }],
		['a missing count', { ...storage, archive: { pending: 0, archived: 2, failed: 1 } }],
		['a null count', { ...storage, archive: { ...storage.archive, pending: null } }],
		['a negative count', { ...storage, sweep: { ...storage.sweep, refused: -1 } }],
		[
			'a fractional count',
			{ ...storage, input_deletion: { ...storage.input_deletion, missing: 1.5 } }
		],
		['a string count', { ...storage, input_deletion: { ...storage.input_deletion, deleted: '2' } }],
		[
			'a missing disk key',
			{
				archive: storage.archive,
				sweep: storage.sweep,
				input_deletion: storage.input_deletion
			}
		],
		['a disk that is an array', { ...storage, disk: [] }],
		[
			'a disk missing used_percent',
			{ ...storage, disk: { level: 'ok', checked_at: '2026-12-10T10:00:00Z' } }
		],
		[
			'a disk with a negative used_percent',
			{ ...storage, disk: { ...storage.disk!, used_percent: -1 } }
		],
		[
			'a disk with used_percent above 100',
			{ ...storage, disk: { ...storage.disk!, used_percent: 101 } }
		],
		[
			'a disk with a fractional used_percent',
			{ ...storage, disk: { ...storage.disk!, used_percent: 41.5 } }
		],
		['a disk with a non-string level', { ...storage, disk: { ...storage.disk!, level: 1 } }],
		['a disk with an empty level', { ...storage, disk: { ...storage.disk!, level: '' } }],
		['a disk missing checked_at', { ...storage, disk: { level: 'ok', used_percent: 41 } }],
		[
			'a disk with an unparseable checked_at',
			{ ...storage, disk: { ...storage.disk!, checked_at: 'not a time' } }
		]
	];

	for (const [name, body] of malformed) {
		it(`reports malformed storage: ${name}`, async () => {
			const { result } = await read(body);
			expect(result).toEqual({ storage: null, error: m.platforms_storage_malformed() });
			expect(result.storage).toBeNull();
		});
	}

	it('times out a read that never answers and reports the section error', async () => {
		expect(STORAGE_TIMEOUT_MS).toBe(10_000);
		const calls: { init?: RequestInit }[] = [];
		const hang: typeof globalThis.fetch = (_input, init) => {
			calls.push({ init });
			return new Promise<Response>(() => {});
		};
		const started = Date.now();
		const result = await readPlatformStorage('nano', hang, 20);
		expect(result).toEqual({ storage: null, error: m.platforms_storage_timeout() });
		expect(calls).toHaveLength(1);
		expect(calls[0].init?.signal).toBeInstanceOf(AbortSignal);
		expect(Date.now() - started).toBeLessThan(2000);
	});

	it('maps a fetch aborted by its timeout to the same timeout error', async () => {
		const aborting: typeof globalThis.fetch = (_input, init) =>
			new Promise<Response>((_resolve, reject) => {
				init?.signal?.addEventListener(
					'abort',
					() => reject(init.signal?.reason ?? new DOMException('Aborted', 'AbortError')),
					{ once: true }
				);
			});
		expect(await readPlatformStorage('nano', aborting, 20)).toEqual({
			storage: null,
			error: m.platforms_storage_timeout()
		});
	});
});
