/**
 * The appearance chosen in the account menu, kept in a cookie so app.html's inline script applies
 * it before the body paints. `system` follows the operating system.
 */
export type Theme = 'light' | 'dark' | 'system';

export const THEMES: readonly Theme[] = ['light', 'dark', 'system'];

export const THEME_COOKIE = 'nest-theme';

/** A year; the choice is renewed each time it's made. */
export const THEME_MAX_AGE = 60 * 60 * 24 * 365;

export const parseTheme = (value: string | null | undefined): Theme =>
	value === 'light' || value === 'dark' ? value : 'system';

/** Applies an appearance at once and remembers it for the next visit. */
export function setTheme(theme: Theme) {
	const root = document.documentElement;
	root.dataset.theme = theme;
	root.classList.toggle(
		'dark',
		theme === 'dark' || (theme === 'system' && matchMedia('(prefers-color-scheme: dark)').matches)
	);
	const cookie = `${THEME_COOKIE}=${theme}; path=/console; max-age=${THEME_MAX_AGE}`;
	document.cookie = `${cookie}; samesite=strict`;
}
