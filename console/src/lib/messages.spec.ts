import { describe, expect, it } from 'vitest';
import { calendarDay, clock, day } from './messages.ts';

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

describe('calendarDay', () => {
	it('shows the date the server sent, whatever the local time zone', () => {
		expect(calendarDay('2026-12-14')).toBe(
			new Date(Date.UTC(2026, 11, 14)).toLocaleDateString(undefined, {
				day: 'numeric',
				month: 'short',
				year: 'numeric',
				timeZone: 'UTC'
			})
		);
	});

	it('is a dash for a missing or unreadable date, or a full timestamp', () => {
		expect(calendarDay(null)).toBe('—');
		expect(calendarDay(undefined)).toBe('—');
		expect(calendarDay('not a date')).toBe('—');
		expect(calendarDay('2026-12-14T10:00:00Z')).toBe('—');
	});
});
