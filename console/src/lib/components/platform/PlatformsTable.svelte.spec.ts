import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import PlatformsHarness from './PlatformsHarness.svelte';
import type { Platform } from '#lib/types.ts';

const WIDE = 1000;

const nano: Platform = {
	id: 'p1',
	slug: 'nano',
	display_name: 'Nano',
	operator_name: 'Ada Lovelace',
	scheduler: 'slurm',
	source: 'operator',
	status: 'active',
	is_default: true,
	gpu: 'available'
};

const cpuLab: Platform = {
	id: 'p2',
	slug: 'cpu-lab',
	display_name: 'CPU Lab',
	operator_name: null,
	scheduler: 'slurm',
	source: 'env',
	status: 'disabled',
	is_default: false,
	gpu: 'none'
};

const headers = (root: HTMLElement) =>
	[...root.querySelectorAll('[role="columnheader"]')].map((h) => h.textContent?.trim());

const rows = (root: HTMLElement) => [
	...root.querySelectorAll<HTMLElement>('[role="rowgroup"] [role="row"]')
];

const rowText = (root: HTMLElement, href: string) => {
	const link = root.querySelector<HTMLAnchorElement>(`a[data-row-open][href="${href}"]`);
	expect(link).not.toBeNull();
	return link!.closest<HTMLElement>('[role="row"]')!;
};

describe('PlatformsTable', () => {
	it('lists every Platform with its labels, default marker and detail link', async () => {
		const view = render(PlatformsHarness, { width: WIDE, platforms: [nano, cpuLab] });
		await expect.poll(() => headers(view.container)).toHaveLength(6);
		expect(headers(view.container)).toEqual([
			'Name',
			'Slug',
			'Operator',
			'Scheduler',
			'Source',
			'Status'
		]);
		expect(rows(view.container)).toHaveLength(2);

		const first = rowText(view.container, '/console#/admin/platforms/nano');
		expect(first.textContent).toContain('Nano');
		expect(first.textContent).toContain('Default');
		expect(first.textContent).toContain('nano');
		expect(first.textContent).toContain('Ada Lovelace');
		expect(first.textContent).toContain('Slurm');
		expect(first.textContent).toContain('Operator');
		expect(first.textContent).toContain('Active');
		expect(
			first.querySelector('[data-slot="state-mark"][data-tone="finished"]')?.textContent
		).toContain('Active');
		expect(
			first.querySelector('[data-slot="state-mark"][data-tone="running"]')?.textContent
		).toContain('Default');

		const second = rowText(view.container, '/console#/admin/platforms/cpu-lab');
		expect(second.textContent).toContain('CPU Lab · CPU only');
		expect(second.textContent).toContain('cpu-lab');
		expect(second.textContent).toContain('—');
		expect(second.textContent).toContain('Slurm');
		expect(second.textContent).toContain('Environment');
		expect(second.textContent).toContain('Disabled');
		expect(
			second.querySelector('[data-slot="state-mark"][data-tone="idle"]')?.textContent
		).toContain('Disabled');
		expect(second.querySelector('[data-slot="state-mark"][data-tone="running"]')).toBeNull();
	});

	it('states that no Platforms are configured yet', async () => {
		const view = render(PlatformsHarness, { width: WIDE, platforms: [] });
		await expect
			.poll(() => view.container.textContent)
			.toContain('No Platforms are configured on this Nest yet.');
		expect(view.container.querySelectorAll('a[data-row-open]')).toHaveLength(0);
	});

	it('drops secondary columns as the page narrows and never overflows a phone', async () => {
		for (const [width, expected] of [
			[720, ['Name', 'Slug', 'Operator', 'Status']],
			[600, ['Name', 'Slug', 'Status']],
			[375, ['Name', 'Status']]
		] as const) {
			const view = render(PlatformsHarness, { width, platforms: [nano, cpuLab] });
			await expect.poll(() => headers(view.container)).toHaveLength(expected.length);
			expect(headers(view.container)).toEqual([...expected]);
			const frame = view.container.querySelector<HTMLElement>('[data-testid="frame"]')!;
			expect(frame.scrollWidth).toBeLessThanOrEqual(width);
			expect(rowText(view.container, '/console#/admin/platforms/nano').textContent).toContain(
				'Nano'
			);
			view.unmount();
		}
	});
});
