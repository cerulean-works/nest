import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { short, when } from '#lib/messages.ts';
import type { PlatformStorage } from '#lib/types.ts';
import StorageHealth from './StorageHealth.svelte';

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

const group = (root: HTMLElement, label: string) =>
	Object.fromEntries(
		[
			...root.querySelectorAll<HTMLElement>(
				`[data-slot="properties"][aria-label="${label}"] [data-slot="property"]`
			)
		].map((row) => [
			row.querySelector('dt')?.textContent?.trim() ?? '',
			row.querySelector('dd')?.textContent?.trim() ?? ''
		])
	);

describe('StorageHealth', () => {
	it('shows an honest all-zero state with no disk check recorded and explains why', async () => {
		const view = render(StorageHealth, { storage: ZERO });
		await expect.element(view.getByTestId('storage-health')).toBeVisible();
		await expect
			.element(view.getByTestId('disk-none'))
			.toHaveTextContent('No disk check recorded yet.');
		expect(view.container.querySelector('[data-testid="disk-level"]')).toBeNull();
		expect(view.container.querySelector('[data-testid="disk-used"]')).toBeNull();

		expect(group(view.container, 'Run archive')).toMatchObject({
			Pending: '0',
			Archived: '0',
			Failed: '0'
		});
		expect(group(view.container, 'Run archive').Refused).toContain('0');
		expect(view.getByTestId('archive-refused-note').element().textContent).toBe(
			'(included in Failed)'
		);
		expect(group(view.container, 'Verified sweep')).toEqual({ Swept: '0', Refused: '0' });
		expect(group(view.container, 'Input deletion')).toEqual({
			Deleted: '0',
			Missing: '0',
			Refused: '0'
		});
		const note = view.getByTestId('storage-off-note').element().textContent ?? '';
		expect(note).toContain('off by default');
		expect(note).toContain('zero can mean nothing has been recorded yet');
	});

	it('shows disk level, usage and time, and counts with their refusal hints', async () => {
		const view = render(StorageHealth, { storage: POPULATED });
		await expect.element(view.getByTestId('storage-health')).toBeVisible();
		const level = view.getByTestId('disk-level').element();
		expect(level.textContent).toContain('High');
		expect(level.querySelector('[data-slot="state-mark"]')?.getAttribute('data-tone')).toBe(
			'preempting'
		);
		expect(level.getAttribute('aria-description')).toBe(
			'Disk use is at or above the high threshold.'
		);
		await expect.element(view.getByTestId('disk-used')).toHaveTextContent('87% used');
		await expect
			.element(view.getByTestId('disk-checked'))
			.toHaveTextContent(`Checked ${short(POPULATED.disk!.checked_at)}`);
		expect(view.getByTestId('disk-checked').element().getAttribute('aria-description')).toBe(
			when(POPULATED.disk!.checked_at)
		);

		expect(group(view.container, 'Run archive')).toMatchObject({
			Pending: '3',
			Archived: '1,240',
			Failed: '2'
		});
		expect(group(view.container, 'Run archive').Refused).toContain('1');
		expect(view.getByTestId('archive-refused-note').element().textContent).toBe(
			'(included in Failed)'
		);
		expect(group(view.container, 'Verified sweep')).toEqual({ Swept: '1,240', Refused: '1' });
		expect(group(view.container, 'Input deletion')).toEqual({
			Deleted: '1,239',
			Missing: '1',
			Refused: '0'
		});
		expect(
			view.getByTestId('archive-refused').element().getAttribute('aria-description')
		).toContain('provenance didn’t match');
		expect(view.getByTestId('sweep-refused').element().getAttribute('aria-description')).toContain(
			'didn’t match the archive'
		);
		expect(view.getByTestId('input-missing').element().getAttribute('aria-description')).toContain(
			'input.pkl was already absent'
		);
		expect(view.getByTestId('input-refused').element().getAttribute('aria-description')).toContain(
			'wasn’t a regular file'
		);
		expect(view.getByTestId('storage-off-note').element().textContent).toContain('off by default');
	});

	it('shows an ok and a critical disk level, and an unknown level without a percentage', async () => {
		const base: PlatformStorage = {
			...ZERO,
			disk: { level: 'ok', used_percent: 41, checked_at: '2026-12-10T14:05:00Z' }
		};
		const ok = render(StorageHealth, { storage: base });
		await expect.element(ok.getByTestId('disk-level')).toHaveTextContent('OK');
		expect(ok.container.querySelector('[data-tone="finished"]')?.textContent).toContain('OK');
		await expect.element(ok.getByTestId('disk-used')).toHaveTextContent('41% used');
		ok.unmount();

		const critical = render(StorageHealth, {
			storage: {
				...ZERO,
				disk: { level: 'critical', used_percent: 97, checked_at: '2026-12-10T14:05:00Z' }
			}
		});
		await expect.element(critical.getByTestId('disk-level')).toHaveTextContent('Critical');
		expect(
			critical.container.querySelector('[data-testid="disk-level"] [data-tone="failed"]')
		).not.toBeNull();
		await expect.element(critical.getByTestId('disk-used')).toHaveTextContent('97% used');
		critical.unmount();

		const unknown = render(StorageHealth, {
			storage: {
				...ZERO,
				disk: { level: 'unknown', used_percent: null, checked_at: '2026-12-10T14:05:00Z' }
			}
		});
		await expect.element(unknown.getByTestId('disk-level')).toHaveTextContent('Unknown');
		expect(unknown.getByTestId('disk-level').element().getAttribute('aria-description')).toBe(
			'The login node didn’t answer the latest disk check.'
		);
		expect(
			unknown.container.querySelector('[data-testid="disk-level"] [data-tone="idle"]')
		).not.toBeNull();
		expect(unknown.container.querySelector('[data-testid="disk-used"]')).toBeNull();
		expect(unknown.container.querySelector('[data-testid="disk-checked"]')).not.toBeNull();
	});

	it('shows its own error when storage health cannot be read', async () => {
		const view = render(StorageHealth, { storage: null, error: 'HTTP 503' });
		await expect.element(view.getByTestId('storage-error')).toBeVisible();
		await expect
			.element(view.getByTestId('storage-error'))
			.toHaveTextContent('Run storage health couldn’t be read');
		await expect.element(view.getByTestId('storage-error')).toHaveTextContent('HTTP 503');
		expect(view.container.querySelector('[data-testid="storage-health"]')).toBeNull();
	});

	it('shows a loading line while storage is not yet available', async () => {
		const view = render(StorageHealth, { storage: null });
		await expect.element(view.getByTestId('storage-loading')).toHaveTextContent('Loading…');
	});
});
