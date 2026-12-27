import { describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import type { InterconnectResult, Platform, PlatformStorage } from '#lib/types.ts';
import PlatformDetail from './PlatformDetail.svelte';
import {
	readPlatformInterconnect,
	readPlatformStorage,
	type PlatformInterconnectRead,
	type PlatformStorageRead
} from './status.ts';

const nano: Platform = {
	id: 'p1',
	slug: 'nano',
	display_name: 'Nano',
	operator_name: 'NCPC',
	scheduler: 'slurm',
	source: 'operator',
	status: 'active',
	is_default: true,
	gpu: 'available'
};

const ZERO: PlatformStorage = {
	archive: { pending: 0, archived: 0, failed: 0, refused: 0 },
	sweep: { swept: 0, refused: 0 },
	input_deletion: { deleted: 0, missing: 0, refused: 0 },
	disk: null
};

const POPULATED: PlatformStorage = {
	archive: { pending: 3, archived: 1240, failed: 2, refused: 1 },
	sweep: { swept: 1240, refused: 1 },
	input_deletion: { deleted: 1239, missing: 1, refused: 0 },
	disk: { level: 'high', used_percent: 87, checked_at: '2026-12-10T14:05:00Z' }
};

const RESULT: InterconnectResult = {
	attempt_id: '42',
	execution_id: 'exec-1001',
	project_id: 'proj-1',
	project_name: 'Lab Alpha',
	attempt: 1,
	status: 'PASS',
	reason_code: null,
	node_count: 2,
	recorded_at: '2026-12-10T14:05:00Z'
};

const EMPTY: PlatformInterconnectRead = { results: [], error: null };

const json = () =>
	new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });

const hangAfterSession: typeof globalThis.fetch = (input) =>
	String(input) === '/auth/session' ? Promise.resolve(json()) : new Promise<Response>(() => {});

describe('PlatformDetail', () => {
	it('shows the summary at once while both reads load, then fills each section independently', async () => {
		let settleStorage!: (value: PlatformStorageRead) => void;
		let settleInterconnect!: (value: PlatformInterconnectRead) => void;
		const loadStorage = vi.fn(
			() =>
				new Promise<PlatformStorageRead>((resolve) => {
					settleStorage = resolve;
				})
		);
		const loadInterconnect = vi.fn(
			() =>
				new Promise<PlatformInterconnectRead>((resolve) => {
					settleInterconnect = resolve;
				})
		);
		const view = render(PlatformDetail, { platform: nano, loadStorage, loadInterconnect });
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
		expect(view.container.textContent).toContain('Nano');
		await expect.poll(() => loadStorage.mock.calls.length).toBe(1);
		await expect.poll(() => loadInterconnect.mock.calls.length).toBe(1);
		expect(loadStorage).toHaveBeenCalledWith('nano');
		expect(loadInterconnect).toHaveBeenCalledWith('nano');
		await expect.element(view.getByTestId('storage-loading')).toBeVisible();
		await expect.element(view.getByTestId('trend-loading')).toBeVisible();

		settleStorage({ storage: POPULATED, error: null });
		await expect.element(view.getByTestId('storage-health')).toBeVisible();
		await expect.element(view.getByTestId('disk-used')).toHaveTextContent('87% used');
		await expect.element(view.getByTestId('trend-loading')).toBeVisible();
		expect(view.container.textContent).toContain('Nano');

		settleInterconnect({ results: [RESULT], error: null });
		await expect.element(view.getByTestId('trend-results')).toBeVisible();
		await expect.element(view.getByTestId('trend-count-PASS')).toHaveTextContent('PASS 1');
	});

	it('keeps the summary and storage visible while the interconnect read hangs or times out', async () => {
		let settleNever!: () => void;
		const pending = new Promise<PlatformInterconnectRead>((resolve) => {
			settleNever = () => resolve({ results: null, error: 'still pending' });
		});
		const loadStorage = vi.fn(async () => ({ storage: POPULATED, error: null }));
		const view = render(PlatformDetail, {
			platform: nano,
			loadStorage,
			loadInterconnect: () => pending
		});
		await expect.element(view.getByTestId('storage-health')).toBeVisible();
		expect(view.container.textContent).toContain('Nano');
		await expect.element(view.getByTestId('trend-loading')).toBeVisible();
		settleNever();
		await expect.element(view.getByTestId('trend-error')).toHaveTextContent('still pending');
		view.unmount();

		const timed = render(PlatformDetail, {
			platform: nano,
			loadStorage,
			loadInterconnect: (slug) => readPlatformInterconnect(slug, hangAfterSession, 25)
		});
		await expect.element(timed.getByTestId('storage-health')).toBeVisible();
		await expect
			.element(timed.getByTestId('trend-error'))
			.toHaveTextContent('Nest didn’t answer the interconnect preflight read in time. Try again.');
		expect(timed.container.textContent).toContain('Nano');
	});

	it('keeps the summary when storage fails', async () => {
		const loadStorage = vi.fn(async () => ({ storage: null, error: 'HTTP 503' }));
		const loadInterconnect = vi.fn(async () => EMPTY);
		const view = render(PlatformDetail, { platform: nano, loadStorage, loadInterconnect });
		await expect.element(view.getByTestId('storage-error')).toHaveTextContent('HTTP 503');
		await expect
			.element(view.getByTestId('storage-error'))
			.toHaveTextContent('Run storage health couldn’t be read');
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
		expect(view.container.textContent).toContain('Nano');
	});

	it('keeps the summary when the storage read throws', async () => {
		const loadStorage = vi.fn(async () => {
			throw new Error('boom');
		});
		const view = render(PlatformDetail, {
			platform: nano,
			loadStorage,
			loadInterconnect: async () => EMPTY
		});
		await expect.element(view.getByTestId('storage-error')).toBeVisible();
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
	});

	it('times out a storage read that never answers, keeping the summary', async () => {
		const view = render(PlatformDetail, {
			platform: nano,
			loadStorage: (slug) => readPlatformStorage(slug, hangAfterSession, 25),
			loadInterconnect: async () => EMPTY
		});
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
		await expect
			.element(view.getByTestId('storage-error'))
			.toHaveTextContent('Nest didn’t answer the storage read in time. Try again.');
		expect(view.container.textContent).toContain('Nano');
	});

	it('shows the section error for a malformed storage answer instead of zeros or NaN', async () => {
		const malformed: typeof globalThis.fetch = async () =>
			new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
		const view = render(PlatformDetail, {
			platform: nano,
			loadStorage: (slug) => readPlatformStorage(slug, malformed, 1000),
			loadInterconnect: async () => EMPTY
		});
		await expect
			.element(view.getByTestId('storage-error'))
			.toHaveTextContent('Nest sent a storage answer this Console can’t read.');
		expect(view.container.textContent).toContain('Nano');
		expect(view.container.textContent).not.toContain('Pending');
		expect(view.container.textContent).not.toContain('NaN');
	});

	it('shows the interconnect section error for a malformed answer instead of an empty history', async () => {
		const malformed: typeof globalThis.fetch = async () =>
			new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
		const view = render(PlatformDetail, {
			platform: nano,
			loadStorage: async () => ({ storage: POPULATED, error: null }),
			loadInterconnect: (slug) => readPlatformInterconnect(slug, malformed, 1000)
		});
		await expect.element(view.getByTestId('storage-health')).toBeVisible();
		await expect
			.element(view.getByTestId('trend-error'))
			.toHaveTextContent('Nest sent an interconnect preflight answer this Console can’t read.');
		expect(view.container.querySelector('[data-testid="trend-empty"]')).toBeNull();
		expect(view.container.textContent).toContain('Nano');
	});

	it('shows the interconnect section error when its read fails or throws, keeping storage', async () => {
		const loadStorage = vi.fn(async () => ({ storage: POPULATED, error: null }));
		const failed = render(PlatformDetail, {
			platform: nano,
			loadStorage,
			loadInterconnect: async () => ({ results: null, error: 'HTTP 503' })
		});
		await expect.element(failed.getByTestId('trend-error')).toHaveTextContent('HTTP 503');
		await expect.element(failed.getByTestId('storage-health')).toBeVisible();
		await expect.element(failed.getByTestId('platform-slug')).toHaveTextContent('nano');
		failed.unmount();

		const thrown = render(PlatformDetail, {
			platform: nano,
			loadStorage,
			loadInterconnect: async () => {
				throw new Error('boom');
			}
		});
		await expect.element(thrown.getByTestId('trend-error')).toBeVisible();
		await expect
			.element(thrown.getByTestId('trend-error'))
			.toHaveTextContent('Interconnect preflight results couldn’t be read');
		await expect.element(thrown.getByTestId('storage-health')).toBeVisible();
	});

	it('re-reads both sections on Refresh', async () => {
		const storageReplies: PlatformStorageRead[] = [
			{ storage: ZERO, error: null },
			{ storage: POPULATED, error: null }
		];
		const interconnectReplies: PlatformInterconnectRead[] = [
			EMPTY,
			{ results: [RESULT], error: null }
		];
		const loadStorage = vi.fn(async () => storageReplies.shift()!);
		const loadInterconnect = vi.fn(async () => interconnectReplies.shift()!);
		const view = render(PlatformDetail, { platform: nano, loadStorage, loadInterconnect });
		await expect
			.element(view.getByTestId('disk-none'))
			.toHaveTextContent('No disk check recorded yet.');
		await expect.element(view.getByTestId('trend-empty')).toBeVisible();
		await view.getByRole('button', { name: 'Refresh' }).click();
		await expect.element(view.getByTestId('disk-used')).toHaveTextContent('87% used');
		await expect.element(view.getByTestId('trend-results')).toBeVisible();
		expect(loadStorage).toHaveBeenCalledTimes(2);
		expect(loadInterconnect).toHaveBeenCalledTimes(2);
	});
});
