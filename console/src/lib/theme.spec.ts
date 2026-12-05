import { describe, expect, it } from 'vitest';
import { parseTheme } from './theme.ts';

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
