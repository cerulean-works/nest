import { afterEach, describe, expect, it } from 'vitest';
import { ApiError } from '#lib/api.ts';
import { formatLocale, gap, getLocale, languageName, offered } from '#lib/i18n.ts';
import { describe as explain, day, when } from '#lib/messages.ts';

// In the browser: the listener's choice is the page's `<html lang>` and `data-locales`.
function page(lang: string, locales: string) {
	document.documentElement.lang = lang;
	document.documentElement.dataset.locales = locales;
}

afterEach(() => page('en', 'en'));

describe('the page language', () => {
	it('is English when this Nest offers English alone, whatever the page says', () => {
		page('zh-TW', 'en');
		expect(offered()).toEqual(['en']);
		expect(getLocale()).toBe('en');
	});

	it("is the listener's choice among the offered languages", () => {
		page('zh-TW', 'en zh-TW');
		expect(offered()).toEqual(['en', 'zh-TW']);
		expect(getLocale()).toBe('zh-TW');
		expect(formatLocale()).toBe('zh-TW');
	});

	it('ignores a language this Console has no messages for', () => {
		page('fr', 'en fr zh-TW');
		expect(offered()).toEqual(['en', 'zh-TW']);
		expect(getLocale()).toBe('en');
	});

	it('names each language in its own language', () => {
		expect(languageName('en')).toBe('English');
		expect(languageName('zh-TW')).toBe('繁體中文');
	});
});

describe('refusals in the page language', () => {
	it('shows a known code in the page language', () => {
		const refused = new ApiError(404, 'not_found');
		const english = explain(refused);
		page('zh-TW', 'en zh-TW');
		const chinese = explain(refused);
		expect(english).toBe('This doesn’t exist, or you no longer have access to it.');
		expect(chinese).not.toBe(english);
		expect(chinese).toMatch(/[\u4e00-\u9fff]/);
	});

	it("translates the run archive being unreadable, not the server's English", () => {
		page('zh-TW', 'en zh-TW');
		const refused = new ApiError(503, 'archive_unavailable', null, {
			message: 'The run archive could not be read now.'
		});
		expect(explain(refused)).toBe('目前無法讀取執行封存，請稍後再試。');
	});

	it("prefers the server's message to a known code when the reason is unknown", () => {
		page('zh-TW', 'en zh-TW');
		const refused = new ApiError(503, 'archive_unavailable', 'future_reason', {
			message: 'Server explanation'
		});
		expect(explain(refused)).toBe('Server explanation');
	});

	it('uses the known code when the reason is unknown and the server says nothing', () => {
		page('zh-TW', 'en zh-TW');
		const refused = new ApiError(503, 'archive_unavailable', 'future_reason');
		expect(explain(refused)).toBe('目前無法讀取執行封存，請稍後再試。');
		expect(
			explain(new ApiError(503, 'archive_unavailable', 'future_reason', { message: ' ' }))
		).toBe('目前無法讀取執行封存，請稍後再試。');
	});

	it('keeps a known reason first, whatever the server says', () => {
		const refused = new ApiError(403, 'forbidden', 'role', { message: 'Server explanation' });
		expect(explain(refused)).not.toBe('Server explanation');
		expect(explain(refused)).toBe(explain(new ApiError(403, 'forbidden', 'role')));
	});

	it("falls back to the server's own message for a code it doesn't know", () => {
		page('zh-TW', 'en zh-TW');
		const refused = new ApiError(409, 'brand_new_code', null, {
			message: 'The server says why.'
		});
		expect(explain(refused)).toBe('The server says why.');
	});

	it('names an unknown code without a message, so it can be looked up', () => {
		page('zh-TW', 'en zh-TW');
		expect(explain(new ApiError(409, 'brand_new_code'))).toContain('brand_new_code');
	});
});

describe('dates', () => {
	it('are written in the page language', () => {
		const at = '2026-12-10T04:05:00Z';
		page('zh-TW', 'en zh-TW');
		expect(day(at)).toBe(
			new Date(at).toLocaleDateString('zh-TW', { day: 'numeric', month: 'short', year: 'numeric' })
		);
	});
});

describe('sentences side by side', () => {
	it('get a space after English and none after a full-width stop', () => {
		expect(gap('Nobody has signed in yet.')).toBe(' ');
		expect(gap('還沒有人登入過 Nest。')).toBe('');
		expect(gap('要取消這次執行嗎？')).toBe('');
	});
});

describe('times in Chinese', () => {
	it('use a 24-hour clock, so a timestamp stays as short as in English', () => {
		page('zh-TW', 'en zh-TW');
		const text = when('2026-12-02T14:05:00Z');
		expect(text).not.toMatch(/[上下]午/);
		expect(text).toMatch(/\d{2}:\d{2}$/);
	});
});
