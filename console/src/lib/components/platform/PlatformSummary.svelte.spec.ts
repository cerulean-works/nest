import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import PlatformSummary from './PlatformSummary.svelte';

const properties = (root: HTMLElement) =>
	Object.fromEntries(
		[...root.querySelectorAll<HTMLElement>('[data-slot="property"]')].map((row) => [
			row.querySelector('dt')?.textContent?.trim() ?? '',
			row.querySelector('dd')?.textContent?.trim() ?? ''
		])
	);

describe('PlatformSummary', () => {
	it('shows the Platform’s fields, GPU capability and default marker', async () => {
		const view = render(PlatformSummary, {
			platform: {
				id: 'p1',
				slug: 'nano',
				display_name: 'Nano',
				operator_name: 'Ada Lovelace',
				scheduler: 'slurm',
				source: 'operator',
				status: 'active',
				is_default: true,
				gpu: 'available'
			}
		});
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('nano');
		expect(properties(view.container)).toMatchObject({
			Status: 'Active',
			Slug: 'nano',
			Operator: 'Ada Lovelace',
			Scheduler: 'Slurm',
			Source: 'Operator',
			GPU: 'Available',
			Default: 'Default'
		});
		expect(view.getByTestId('platform-gpu').element().textContent).toBe('Available');
		expect(view.container.querySelector('[data-tone="finished"]')?.textContent).toContain('Active');
		expect(view.container.querySelector('[data-tone="running"]')?.textContent).toContain('Default');
	});

	it('marks a disabled CPU-only Platform with missing fields shown as dashes', async () => {
		const view = render(PlatformSummary, {
			platform: {
				id: 'p2',
				slug: 'cpu-lab',
				display_name: 'CPU Lab',
				operator_name: null,
				scheduler: '',
				source: 'env',
				status: 'disabled',
				is_default: false,
				gpu: 'none'
			}
		});
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('cpu-lab');
		const fields = properties(view.container);
		expect(fields).toMatchObject({
			Status: 'Disabled',
			Slug: 'cpu-lab',
			Operator: '–',
			Scheduler: '–',
			Source: 'Environment',
			GPU: 'CPU only',
			Default: '–'
		});
		expect(view.getByTestId('platform-gpu').element().textContent).toBe('CPU only');
		expect(view.container.querySelector('[data-tone="idle"]')?.textContent).toContain('Disabled');
		expect(view.container.querySelector('[data-tone="running"]')).toBeNull();
	});

	it('leaves out the GPU row for a server that does not report it', async () => {
		const view = render(PlatformSummary, {
			platform: {
				id: 'p3',
				slug: 'older',
				display_name: 'Older',
				operator_name: 'Ops',
				scheduler: 'slurm',
				source: 'operator',
				status: 'active',
				is_default: false
			}
		});
		await expect.element(view.getByTestId('platform-slug')).toHaveTextContent('older');
		expect(properties(view.container)).not.toHaveProperty('GPU');
		expect(view.container.querySelector('[data-testid="platform-gpu"]')).toBeNull();
	});
});
