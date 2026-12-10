import { describe, expect, it } from 'vitest';
import { clock, day } from './messages.ts';

describe('clock', () => {
	it('gives the time of day, without the date', () => {
		const at = '2026-12-10T04:05:00Z';
		const text = clock(at);
		expect(text).toBe(
			new Date(at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
		);
		expect(text).not.toContain(day(at));
	});

	it('is empty for a missing or unreadable time', () => {
		expect(clock(null)).toBe('');
		expect(clock(undefined)).toBe('');
		expect(clock('not a time')).toBe('');
	});
});
