import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import Unavailable from './Unavailable.svelte';

const headings = (root: HTMLElement) =>
	[...root.querySelectorAll('h1, h2, h3')].map((h) => h.textContent?.trim());

describe('Unavailable', () => {
	it('names a missing Project once, in the header', async () => {
		const view = render(Unavailable, { why: 'missing' });
		await expect.poll(() => headings(view.container).length).toBeGreaterThan(0);
		const all = headings(view.container);
		expect(all.filter((h) => h === 'Project not available')).toHaveLength(1);
		expect(new Set(all).size).toBe(all.length);
	});

	it('keeps the page title once when the caller may not see it', async () => {
		for (const title of [undefined, 'CI access']) {
			const view = render(Unavailable, { why: 'refused', title });
			await expect.poll(() => headings(view.container).length).toBeGreaterThan(0);
			const all = headings(view.container);
			expect(all.filter((h) => h === (title ?? 'Project not available'))).toHaveLength(1);
			expect(new Set(all).size).toBe(all.length);
			view.unmount();
		}
	});
});
