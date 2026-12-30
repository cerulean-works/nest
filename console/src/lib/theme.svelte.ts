/**
 * The appearance chosen in the account menu or the command palette, kept in a cookie so app.html's
 * inline script applies it before the body paints. `system` follows the operating system.
 */
import type { IconName } from '@cerulean-works/ui';
import { m } from '#lib/paraglide/messages.js';

export type Theme = 'light' | 'dark' | 'system';

/** The choices, as every menu lists them. */
export const themes = (): { value: Theme; label: string; icon: IconName }[] => [
	{ value: 'light', label: m.account_theme_light(), icon: 'sun' },
	{ value: 'dark', label: m.account_theme_dark(), icon: 'moon' },
	{ value: 'system', label: m.account_theme_system(), icon: 'monitor' }
];

export const THEME_COOKIE = 'nest-theme';

/** A year; the choice is renewed each time it's made. */
export const THEME_MAX_AGE = 60 * 60 * 24 * 365;

export const parseTheme = (value: string | null | undefined): Theme =>
	value === 'light' || value === 'dark' ? value : 'system';

// The one state every menu shows. app.html's script set it on the page before this ran.
let current = $state(
	parseTheme(typeof document === 'undefined' ? null : document.documentElement.dataset.theme)
);

/** The appearance chosen now. */
export const currentTheme = (): Theme => current;

/** Applies an appearance at once, in every menu that shows it, and remembers it for the next visit. */
export function setTheme(theme: Theme) {
	current = theme;
	const root = document.documentElement;
	root.dataset.theme = theme;
	root.classList.toggle(
		'dark',
		theme === 'dark' || (theme === 'system' && matchMedia('(prefers-color-scheme: dark)').matches)
	);
	const cookie = `${THEME_COOKIE}=${theme}; path=/console; max-age=${THEME_MAX_AGE}`;
	document.cookie = `${cookie}; samesite=strict`;
}
