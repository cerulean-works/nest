import { describe, expect, it } from 'vitest';
import { clampWidth, readCookie, readWidth, SIDEBAR_W } from './widths.ts';

describe('the sidebar width', () => {
	it("matches Flock's default and bounds", () => {
		expect(SIDEBAR_W).toMatchObject({ min: 200, max: 420, initial: 256 });
	});

	it('is clamped and rounded', () => {
		expect(clampWidth(SIDEBAR_W, 10)).toBe(200);
		expect(clampWidth(SIDEBAR_W, 1000)).toBe(420);
		expect(clampWidth(SIDEBAR_W, 300.6)).toBe(301);
	});

	it('falls back to the default without a usable cookie', () => {
		expect(readWidth(SIDEBAR_W, undefined)).toBe(256);
		expect(readWidth(SIDEBAR_W, '')).toBe(256);
		expect(readWidth(SIDEBAR_W, 'wide')).toBe(256);
		expect(readWidth(SIDEBAR_W, 'Infinity')).toBe(256);
		expect(readWidth(SIDEBAR_W, '320')).toBe(320);
		expect(readWidth(SIDEBAR_W, '9999')).toBe(420);
	});
});

describe('readCookie', () => {
	it('finds a cookie by its exact name', () => {
		const jar = 'nest-sidebar-w=300; nest-sidebar=collapsed; other=1';
		expect(readCookie(jar, 'nest-sidebar')).toBe('collapsed');
		expect(readCookie(jar, 'nest-sidebar-w')).toBe('300');
		expect(readCookie(jar, 'nest')).toBeUndefined();
		expect(readCookie('', 'nest-sidebar')).toBeUndefined();
	});
});
