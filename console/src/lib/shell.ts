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
/**
 * Moves on at every sign-out or change of user: a read started before one is never handed on,
 * so it can't show the old session's identity or Projects after it.
 */
let epoch = 0;
/** The read in flight, and whether a navigation came after it started and needs one of its own. */
let reading: Promise<void> | null = null;
let again = false;

/** The answer `refresh` read, once; null when there is none and the load reads the shell itself. */
export function takeShell(): Promise<Shell | null> | null {
	const taken = ahead;
	ahead = null;
	return taken;
}

/**
 * The session ended or changed (a sign-out here or in another tab, another user): drops an
 * answer not yet taken and any read still in flight, so neither is shown after it.
 */
export function dropShell() {
	epoch += 1;
	ahead = null;
	again = false;
}

/**
 * Reads the shell in the background, then reloads the layout with that answer, failed or not:
 * the layout shows a failed read as it shows one of its own. A navigation while a read is in
 * flight gets a read of its own once that one ends, never only an answer from before it.
 */
export function refreshShell(
	fetch: typeof globalThis.fetch,
	privileged: boolean,
	invalidate: (dependency: string) => Promise<void>
): Promise<void> {
	if (reading) {
		again = true;
		return reading;
	}
	reading = (async () => {
		do {
			again = false;
			const started = epoch;
			const read = loadShell(fetch, privileged);
			await read.catch(() => undefined);
			// A sign-out or another user meanwhile: this answer is the old session's. A navigation
			// since then still gets its own read, for the new session.
			if (started !== epoch) continue;
			ahead = read;
			await invalidate(SHELL);
		} while (again);
	})().finally(() => (reading = null));
	return reading;
}

/** Whether the listener serves the privileged management API: it writes so into the page. */
export const privilegedApi = () => document.documentElement.dataset.privilegedApi === 'available';
