/** A width the viewer can drag, kept in a cookie (Flock's `#lib/widths.ts`). */
export interface Width {
	cookie: string;
	min: number;
	max: number;
	/** The width before any dragging, and after a double-click on the handle. */
	initial: number;
}

/** The sidebar: Flock's bounds and default, so both apps open at the same width. */
export const SIDEBAR_W: Width = { cookie: 'nest-sidebar-w', min: 200, max: 420, initial: 256 };

/** Whether the sidebar is hidden (`collapsed`) or shown. */
export const SIDEBAR_COOKIE = 'nest-sidebar';

export const clampWidth = (w: Width, px: number) =>
	Math.round(Math.min(w.max, Math.max(w.min, px)));

/** A cookie's width, or the initial one when it's missing or not a number. */
export function readWidth(w: Width, value: string | undefined): number {
	const px = Number(value);
	return value && Number.isFinite(px) ? clampWidth(w, px) : w.initial;
}

/** The value of `name` in a `document.cookie` string. */
export function readCookie(cookies: string, name: string): string | undefined {
	for (const part of cookies.split(';')) {
		const at = part.indexOf('=');
		if (at > 0 && part.slice(0, at).trim() === name) return part.slice(at + 1).trim();
	}
	return undefined;
}

export function saveCookie(name: string, value: string | number) {
	document.cookie = `${name}=${value}; path=/console; max-age=31536000; samesite=strict`;
}
