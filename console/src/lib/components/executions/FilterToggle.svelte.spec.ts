import { describe, expect, it } from 'vitest';
import { page, userEvent } from 'vitest/browser';
import { render } from 'vitest-browser-svelte';
import { createRawSnippet } from 'svelte';
import FilterToggle from './FilterToggle.svelte';

const label = createRawSnippet(() => ({ render: () => '<span>Only mine</span>' }));

describe('FilterToggle', () => {
	it('sets and clears the filter on click, and says which in aria-pressed', async () => {
		const seen: boolean[] = [];
		render(FilterToggle, { onchange: (on: boolean) => seen.push(on), children: label });
		const button = page.getByRole('button', { name: 'Only mine' });
		await expect.element(button).toHaveAttribute('aria-pressed', 'false');
		await button.click();
		await expect.element(button).toHaveAttribute('aria-pressed', 'true');
		await button.click();
		await expect.element(button).toHaveAttribute('aria-pressed', 'false');
		expect(seen).toEqual([true, false]);
	});

	it('works from the keyboard with Space and Enter, and shows a focus ring', async () => {
		const seen: boolean[] = [];
		render(FilterToggle, { onchange: (on: boolean) => seen.push(on), children: label });
		const button = page.getByRole('button', { name: 'Only mine' });
		// Without a click before it, the page does not have the focus and Tab goes elsewhere.
		window.focus();
		await userEvent.tab();
		await expect.element(button).toHaveFocus();
		await userEvent.keyboard(' ');
		await expect.element(button).toHaveAttribute('aria-pressed', 'true');
		await userEvent.keyboard('{Enter}');
		await expect.element(button).toHaveAttribute('aria-pressed', 'false');
		expect(seen).toEqual([true, false]);
		const outline = getComputedStyle(button.element() as HTMLElement).outlineStyle;
		expect(outline).not.toBe('none');
	});

	it('marks the on state with a check, not only a fill', async () => {
		render(FilterToggle, { pressed: true, children: label });
		const button = page.getByRole('button', { name: 'Only mine' });
		await expect.element(button).toHaveAttribute('aria-pressed', 'true');
		expect(button.element().querySelector('svg')).not.toBeNull();
	});
});
