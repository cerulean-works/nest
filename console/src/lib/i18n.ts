/**
 * The Console's language (#466). The listener picks it for each page (`console_locale` in
 * console.py): the language chosen before (the `nest-locale` cookie), else the browser's
 * `Accept-Language`, else English, and only among those this Nest offers
 * (`NEST_CONSOLE_LANGUAGES`, every language by default). It writes the choice into `<html lang>`
 * and the offered ones into `data-locales`; the messages read it from there.
 *
 * Changing it reloads the page, so every message, date and number on it changes together.
 */
import { post } from '#lib/api.ts';
import { m } from '#lib/paraglide/messages.js';
import {
	baseLocale,
	defineCustomClientStrategy,
	getLocale,
	isLocale,
	type Locale
} from '#lib/paraglide/runtime.js';

export { getLocale, type Locale };

export const LOCALE_COOKIE = 'nest-locale';

/** A year; the choice is renewed each time it's made. */
const LOCALE_MAX_AGE = 60 * 60 * 24 * 365;

/** The profile's language this tab already switched to once (see `adopt`). */
const ADOPTED_KEY = 'nest-locale-adopted';

const root = () => (typeof document === 'undefined' ? null : document.documentElement);

/** The languages this Nest offers, English first; English alone means no choice is shown. */
export function offered(): Locale[] {
	const listed = (root()?.dataset.locales ?? '').split(' ').filter(isLocale);
	return [baseLocale, ...listed.filter((l) => l !== baseLocale)];
}

/** The page's language as the listener rendered it, when it is one offered. */
function pageLocale(): Locale | undefined {
	const lang = root()?.lang;
	return lang && isLocale(lang) && offered().includes(lang) ? lang : undefined;
}

// Paraglide's strategy `custom-nest`: the page's language, else English (`baseLocale`). Nothing
// is stored here: a choice is stored by `choose`, which then reloads.
defineCustomClientStrategy('custom-nest', { getLocale: pageLocale, setLocale: () => {} });

/** A language's own name, as its speakers write it ("English", "繁體中文"): never translated. */
export const languageName = (locale: Locale) => m.language_name({}, { locale });

/** Keeps `locale` for the listener's next render of the page. */
function remember(locale: Locale) {
	document.cookie = `${LOCALE_COOKIE}=${locale}; path=/console; max-age=${LOCALE_MAX_AGE}; samesite=strict`;
}

/**
 * Switches the Console to `locale`: `save` stores it in the signed-in User's profile first (it
 * throws when the server refuses, and nothing changes), then the page reloads in it.
 */
export async function choose(locale: Locale, save?: (locale: Locale) => Promise<unknown>) {
	if (!offered().includes(locale)) return;
	await save?.(locale);
	remember(locale);
	location.reload();
}

/**
 * After sign-in on another browser: the profile's language, when this Nest offers it and the
 * page isn't in it already. True when the page reloads in it. Once per tab and language, so a
 * browser that refuses the cookie never reloads over and over.
 */
export function adopt(locale: string | null | undefined): boolean {
	if (!locale || !isLocale(locale) || !offered().includes(locale) || locale === getLocale())
		return false;
	try {
		if (sessionStorage.getItem(ADOPTED_KEY) === locale) return false;
		sessionStorage.setItem(ADOPTED_KEY, locale);
	} catch {
		return false;
	}
	remember(locale);
	location.reload();
	return true;
}

/**
 * The locale dates and numbers are written in: the page's language, in the browser's own variant
 * of it when it has one (`en-GB` dates for a British English browser), never another language's
 * (no Chinese month names on an English page).
 */
export function formatLocale(): string {
	const locale = getLocale();
	// A language with its region already (zh-TW) is written that way.
	if (locale.includes('-')) return locale;
	const base = locale.split('-')[0].toLowerCase();
	const own =
		typeof navigator === 'undefined'
			? undefined
			: navigator.languages?.find((tag) => tag.split('-')[0].toLowerCase() === base);
	if (!own) return locale;
	try {
		return Intl.DateTimeFormat.supportedLocalesOf(own).length ? own : locale;
	} catch {
		return locale;
	}
}

/** Stores the signed-in User's language in their profile, so it follows them to other browsers. */
export const saveLocale = (locale: Locale) => post('/api/account/locale', { locale });

/**
 * What goes between a sentence and the next one written beside it: a space after English, none
 * after Chinese's full-width punctuation (「。」 already ends the sentence).
 */
export const gap = (before: string): string => (/[。！？；：）」]\s*$/.test(before) ? '' : ' ');
