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

/** A background read: the session it was started in, and whether a navigation came after it. */
type Run = { epoch: number; again: boolean; stop: AbortController; done: Promise<void> };
/** The read in flight for the current session; a dropped one is never joined again. */
let current: Run | null = null;

/** The answer `refresh` read, once; null when there is none and the load reads the shell itself. */
export function takeShell(): Promise<Shell | null> | null {
	const taken = ahead;
	ahead = null;
	return taken;
}

/**
 * The session ended or changed (a sign-out here or in another tab, another user): drops an
 * answer not yet taken and cancels any read still in flight, so neither is shown after it. The
 * next navigation starts a read of its own rather than waiting on the dropped one.
 */
export function dropShell() {
	epoch += 1;
	ahead = null;
	forget();
}

/**
 * The layout is reading the shell itself (a change, Try again, a page that found the session
 * ended): a background read started before it is older, so it is cancelled rather than handed
 * on after the newer answer. That read also covers any navigation the background read owed.
 */
export function supersedeShell() {
	forget();
}

function forget() {
	current?.stop.abort();
	current = null;
}

/**
 * `fetch`, with its GETs (which carry no signal of their own) cancelled when `signal` aborts.
 * Never a POST: the session refresh a read may send rotates a secret other reads share, and
 * cutting it short could lose the new one.
 */
const cancellable =
	(fetch: typeof globalThis.fetch, signal: AbortSignal): typeof globalThis.fetch =>
	(input, init) =>
		(init?.method ?? 'GET') === 'GET' ? fetch(input, { ...init, signal }) : fetch(input, init);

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
	if (current) {
		current.again = true;
		return current.done;
	}
	const run: Run = { epoch, again: false, stop: new AbortController(), done: Promise.resolve() };
	const signed = cancellable(fetch, run.stop.signal);
	current = run;
	run.done = (async () => {
		do {
			run.again = false;
			const read = loadShell(signed, privileged);
			await read.catch(() => undefined);
			// A sign-out, another user or a newer read by the layout meanwhile: this answer is old.
			if (run.epoch !== epoch || current !== run) return;
			ahead = read;
			await invalidate(SHELL);
		} while (run.again && run.epoch === epoch && current === run);
	})().finally(() => {
		if (current === run) current = null;
	});
	return run.done;
}

/** Whether the listener serves the privileged management API: it writes so into the page. */
export const privilegedApi = () => document.documentElement.dataset.privilegedApi === 'available';
