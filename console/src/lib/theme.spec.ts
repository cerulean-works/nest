import { afterEach, describe, expect, it, vi } from 'vitest';
import { parseTheme } from './theme.svelte.ts';

describe('parseTheme', () => {
	it('keeps light and dark and reads anything else as system', () => {
		expect(parseTheme('light')).toBe('light');
		expect(parseTheme('dark')).toBe('dark');
		expect(parseTheme('system')).toBe('system');
		expect(parseTheme('sepia')).toBe('system');
		expect(parseTheme(undefined)).toBe('system');
		expect(parseTheme(null)).toBe('system');
	});
});

describe('currentTheme', () => {
	afterEach(() => {
		vi.unstubAllGlobals();
		vi.resetModules();
	});

	it.each([
		['dark', 'dark'],
		['light', 'light'],
		['system', 'system'],
		[undefined, 'system']
	])('starts as the page has it before the menus are drawn: %s', async (theme, current) => {
		vi.stubGlobal('document', { documentElement: { dataset: { theme } } });
		vi.resetModules();
		const { currentTheme } = await import('./theme.svelte.ts');
		expect(currentTheme()).toBe(current);
	});
});
