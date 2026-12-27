import { describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import type { Platform, PlatformStorage } from '#lib/types.ts';
import PlatformDetail from './PlatformDetail.svelte';
import { readPlatformStorage, type PlatformStorageRead } from './status.ts';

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

describe('PlatformDetail', () => {
	it('shows the summary at once while storage is still loading, then shows its counts', async () => {
		let settle!: (value: PlatformStorageRead) => void;
		const loadStorage = vi.fn(
			() =>
				new Promise<PlatformStorageRead>((resolve) => {
					settle = resolve;
				})
		);
		const view = render(PlatformDetail, { platform: nano, loadStorage });
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
		expect(view.container.textContent).toContain('Nano');
		await expect.poll(() => loadStorage.mock.calls.length).toBe(1);
		expect(loadStorage).toHaveBeenCalledWith('nano');
		await expect.element(view.getByTestId('storage-loading')).toBeVisible();

		settle({ storage: POPULATED, error: null });
		await expect.element(view.getByTestId('storage-health')).toBeVisible();
		await expect.element(view.getByTestId('disk-used')).toHaveTextContent('87% used');
		expect(view.container.textContent).toContain('Nano');
	});

	it('keeps the summary when storage fails', async () => {
		const loadStorage = vi.fn(async () => ({ storage: null, error: 'HTTP 503' }));
		const view = render(PlatformDetail, { platform: nano, loadStorage });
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
		const view = render(PlatformDetail, { platform: nano, loadStorage });
		await expect.element(view.getByTestId('storage-error')).toBeVisible();
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
	});

	it('times out a storage read that never answers, keeping the summary', async () => {
		const json = () =>
			new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
		const hang: typeof globalThis.fetch = (input) =>
			String(input) === '/auth/session' ? Promise.resolve(json()) : new Promise<Response>(() => {});
		const view = render(PlatformDetail, {
			platform: nano,
			loadStorage: (slug) => readPlatformStorage(slug, hang, 25)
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
			loadStorage: (slug) => readPlatformStorage(slug, malformed, 1000)
		});
		await expect
			.element(view.getByTestId('storage-error'))
			.toHaveTextContent('Nest sent a storage answer this Console can’t read.');
		expect(view.container.textContent).toContain('Nano');
		expect(view.container.textContent).not.toContain('Pending');
		expect(view.container.textContent).not.toContain('NaN');
	});

	it('re-reads storage on Refresh', async () => {
		const replies: PlatformStorageRead[] = [
			{ storage: ZERO, error: null },
			{ storage: POPULATED, error: null }
		];
		const loadStorage = vi.fn(async () => replies.shift()!);
		const view = render(PlatformDetail, { platform: nano, loadStorage });
		await expect
			.element(view.getByTestId('disk-none'))
			.toHaveTextContent('No disk check recorded yet.');
		await view.getByRole('button', { name: 'Refresh' }).click();
		await expect.element(view.getByTestId('disk-used')).toHaveTextContent('87% used');
		expect(loadStorage).toHaveBeenCalledTimes(2);
	});
});
