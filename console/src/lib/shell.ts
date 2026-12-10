import { loadShell, SHELL, type Shell } from './api.ts';

/**
 * The sidebar's data is read again after every navigation, so it never shows access the server
 * has since taken away. That read happens here, outside SvelteKit's loads, and only its answer is
 * handed to the layout's load: an `invalidate(SHELL)` that waits on the network would hold up any
 * navigation made meanwhile (SvelteKit runs the invalidated load first), and every page that reads
 * `parent()` would load again behind it.
 */

/** A shell already read, for the next load of the layout to take instead of reading it again. */
let ahead: Promise<Shell | null> | null = null;
/** The read in flight: a navigation while it runs shares it. */
let reading: Promise<void> | null = null;

/** The answer `refresh` read, once; null when there is none and the load reads the shell itself. */
export function takeShell(): Promise<Shell | null> | null {
	const taken = ahead;
	ahead = null;
	return taken;
}

/** Drops an answer read before a sign-out, so it is never shown after one. */
export function dropShell() {
	ahead = null;
}

/**
 * Reads the shell in the background, then reloads the layout with that answer, failed or not:
 * the layout shows a failed read as it shows one of its own.
 */
export function refreshShell(
	fetch: typeof globalThis.fetch,
	privileged: boolean,
	invalidate: (dependency: string) => Promise<void>
): Promise<void> {
	reading ??= (async () => {
		const read = loadShell(fetch, privileged);
		await read.catch(() => undefined);
		ahead = read;
		await invalidate(SHELL);
	})().finally(() => (reading = null));
	return reading;
}

/** Whether the listener serves the privileged management API: it writes so into the page. */
export const privilegedApi = () => document.documentElement.dataset.privilegedApi === 'available';
