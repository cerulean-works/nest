import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import PlatformUnavailable from './PlatformUnavailable.svelte';

const headings = (root: HTMLElement) =>
	[...root.querySelectorAll('h1, h2, h3')].map((h) => h.textContent?.trim());

describe('PlatformUnavailable', () => {
	it('names the missing Platform once and links back to the list', async () => {
		const view = render(PlatformUnavailable);
		await expect.poll(() => headings(view.container).length).toBeGreaterThan(0);
		const all = headings(view.container);
		expect(all).toContain('Platform not available');
		expect(all.filter((h) => h === 'Platform not available')).toHaveLength(1);
		expect(new Set(all).size).toBe(all.length);
		expect(view.container.textContent).toContain('It doesn’t exist, or it may have been removed.');
		const back = view.getByRole('link', { name: 'Back to Platforms' });
		await expect.element(back).toHaveAttribute('href', '/console#/admin/platforms');
	});
});
