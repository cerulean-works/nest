/**
 * The listener's JSON routes, as the old Console calls them: same-origin, the browser's
 * `HttpOnly` session cookies, nothing cached, and one session refresh at a time. Every
 * authorization decision stays on the server; the shell only reads.
 */

/** The signed-in User, from `GET /auth/session`. */
export interface Session {
	user_id: string;
	display_name: string | null;
	email: string | null;
	/** Whether the server counts the caller as an active platform administrator now. */
	platform_admin?: boolean;
	/** The Console language they chose (#466), applied when this Nest offers it. */
	locale?: string | null;
}

/** One of the caller's Projects, from `GET /api/projects`. */
export interface Project {
	id: string;
	name: string;
	role: string;
	created_at?: string | null;
}

/** What the shell shows: who is signed in, their Projects and pending invitations. */
export interface Shell {
	session: Session;
	projects: Project[];
	/** Pending invitations to the caller; null when the server didn't answer. */
	invitations: number | null;
	/** Whether the server counts the caller as a platform administrator. */
	admin: boolean;
}

export const LOGIN_URL = '/auth/google/login?next=console';

/**
 * Where sign-in was started, kept for the page it returns to: the listener's return is always
 * plain /console, and the page (the hash) never reaches the server.
 */
export const RETURN_KEY = 'nest-console-return';

/** What the shell's data is loaded under (`depends`), to read it again with `invalidate`. */
export const SHELL = 'nest:shell';

/** The `BroadcastChannel` a sign-out is announced on, to this browser's other Console tabs. */
export const SIGN_OUT = 'nest-console-sign-out';

/** A refused request, with the server's error code and, for a 403, its reason. */
export class ApiError extends Error {
	constructor(
		readonly status: number,
		readonly code: string | null,
		readonly reason: string | null = null,
		/** The whole answer, for refusals that say more, such as a limit's `retry_after`. */
		readonly body: Record<string, unknown> = {}
	) {
		super(code ?? `HTTP ${status}`);
	}
}

/** The session ended during a change: the shell is read again and shows the sign-in page. */
export class SignedOut extends Error {
	constructor() {
		super('unauthenticated');
	}
}

/** A request that did not finish within its time limit. */
export class RequestTimeoutError extends Error {
	constructor() {
		super('request_timeout');
		this.name = 'RequestTimeoutError';
	}
}

/** A successful answer whose body was not a JSON object. */
export class MalformedResponseError extends Error {
	constructor(readonly status: number) {
		super('malformed_response');
		this.name = 'MalformedResponseError';
	}
}

const send = (
	fetch: typeof globalThis.fetch,
	method: 'GET' | 'POST',
	path: string,
	body: Record<string, unknown> = {},
	signal?: AbortSignal
) =>
	fetch(path, {
		method,
		credentials: 'same-origin',
		cache: 'no-store',
		redirect: 'error',
		headers:
			method === 'POST'
				? { Accept: 'application/json', 'Content-Type': 'application/json' }
				: { Accept: 'application/json' },
		// Every change is a JSON POST: the server refuses any other content type.
		body: method === 'POST' ? JSON.stringify(body) : undefined,
		signal
	});

/** A JSON object, rather than a list, a scalar or null. */
export const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const isAbortFailure = (failure: unknown): boolean => {
	if (typeof failure !== 'object' || failure === null || !('name' in failure)) return false;
	const name = (failure as { name?: unknown }).name;
	return name === 'TimeoutError' || name === 'AbortError';
};

const textOrNull = (value: unknown): string | null => (typeof value === 'string' ? value : null);

/**
 * Runs one request with a time limit, including reading its body. An injected fetch that ignores
 * the abort signal still times out, because the deadline races it; the signal is only a courtesy
 * so a real browser cancels the request too.
 */
async function withTimeout<T>(
	timeoutMs: number | undefined,
	run: (signal?: AbortSignal) => Promise<T>
): Promise<T> {
	if (!(timeoutMs && timeoutMs > 0)) return run();
	const controller = new AbortController();
	let timer: ReturnType<typeof setTimeout> | undefined;
	const deadline = new Promise<never>((_, reject) => {
		timer = setTimeout(() => {
			const failure = new RequestTimeoutError();
			controller.abort(failure);
			reject(failure);
		}, timeoutMs);
	});
	try {
		return await Promise.race([run(controller.signal), deadline]);
	} catch (failure) {
		if (failure instanceof RequestTimeoutError) throw failure;
		if (controller.signal.aborted || isAbortFailure(failure)) throw new RequestTimeoutError();
		throw failure;
	} finally {
		if (timer !== undefined) clearTimeout(timer);
	}
}

/** Reads a JSON object answer; invalid JSON is kept as an empty object for error answers. */
async function answerOf(
	response: Response
): Promise<{ answer: Record<string, unknown>; valid: boolean }> {
	let parsed: unknown;
	try {
		const text = await response.text();
		parsed = text.trim() ? JSON.parse(text) : undefined;
	} catch (failure) {
		if (isAbortFailure(failure)) throw failure;
		return { answer: {}, valid: false };
	}
	return isRecord(parsed) ? { answer: parsed, valid: true } : { answer: {}, valid: false };
}

/** How long the session check may take, including reading its answer. */
const AUTH_CHECK_TIMEOUT_MS = 5_000;

/** How long one session refresh may take. */
const AUTH_REFRESH_TIMEOUT_MS = 30_000;

let refreshing: Promise<boolean> | null = null;

/**
 * How far this browser's clock runs ahead of the server's, in ms, from the last refresh answer's
 * `Date` header. The expiry hint is the server's time, so a fast clock would otherwise make every
 * request refresh first.
 */
let clockAhead = 0;

/**
 * Renews the access token from the refresh cookie: true when renewed, false when the session has
 * ended. Any other failure (Nest unreachable, a 5xx, its own 30-second limit) throws, so a valid
 * session is never taken for a signed-out one.
 *
 * One at a time: the refresh secret rotates, so a second concurrent use of the old one would be
 * treated as a replay and end the session. One per page, and across this browser's Console tabs
 * through a Web Lock where the browser has them (a secure context): a tab that waits sends the
 * cookie the first one rotated. Callers' deadlines are deliberately not passed in: a caller that
 * gives up earlier (the settings page at 10 seconds, say) leaves the refresh running and a new
 * caller joins it, never starting a second concurrent refresh. Aborting a refresh already sent
 * could end a session the server has processed. Its own 30-second limit settles the shared
 * promise even if fetch ignores the abort signal, clears `refreshing` and releases the Web Lock;
 * after that, a new try may find the refresh secret already used, ending in signing in again as a
 * page reload does today.
 */
function refresh(fetch: typeof globalThis.fetch): Promise<boolean> {
	const renew = async () => {
		const response = await withTimeout(AUTH_REFRESH_TIMEOUT_MS, (signal) =>
			send(fetch, 'POST', '/auth/session/refresh', {}, signal)
		);
		const served = Date.parse(response.headers.get('Date') ?? '');
		if (!Number.isNaN(served)) clockAhead = Date.now() - served;
		if (response.ok) return true;
		if (response.status === 401) return false;
		throw new ApiError(response.status, null);
	};
	refreshing ??= (
		navigator.locks ? navigator.locks.request('nest-session-refresh', renew) : renew()
	).finally(() => (refreshing = null));
	return refreshing;
}

/** Renew this long before the access token lapses (clock skew, a slow request). */
const EXPIRY_MARGIN_S = 30;

/**
 * Refreshes ahead of the access token's expiry, from the readable `nest_access_exp` hint the
 * server sets beside the (HttpOnly) cookie. An expired token's cookie is gone, so asking with it
 * is a 401 the browser logs as a console error before any refresh; refreshing first avoids that.
 * Best effort: with no hint, or a refresh that fails, the request goes ahead and the 401 path
 * below handles it, so a failed refresh still surfaces there.
 */
async function renewAhead(fetch: typeof globalThis.fetch): Promise<void> {
	if (typeof document === 'undefined') return;
	const hint = document.cookie.split('; ').find((c) => c.startsWith('nest_access_exp='));
	const expires = Number(hint?.slice('nest_access_exp='.length));
	if (!expires) return probe(fetch);
	if (expires - (Date.now() - clockAhead) / 1000 > EXPIRY_MARGIN_S) return;
	await refresh(fetch).catch(() => false);
}

let probed: Promise<void> | null = null;

/**
 * With no expiry hint (a session older than the hint), asks `/auth/session` once per page: with
 * a lapsed access token and a refresh cookie it answers 200 `refresh_needed` instead of a 401, so
 * the refresh runs before any request that would log one. Best effort, like `renewAhead`: the
 * check has its own 5-second limit for the answer and its body, with an abort; after that it
 * counts as done and the request proceeds (a 401 then leads to refresh as today). A refresh
 * that follows it has its own limit, not this one.
 */
function probe(fetch: typeof globalThis.fetch): Promise<void> {
	probed ??= (async () => {
		let refreshNeeded = false;
		try {
			await withTimeout(AUTH_CHECK_TIMEOUT_MS, async (signal) => {
				const response = await send(fetch, 'GET', '/auth/session', {}, signal);
				const body = response.ok ? await response.json().catch(() => null) : null;
				refreshNeeded = body?.refresh_needed === true;
			});
		} catch {
			return;
		}
		if (refreshNeeded) await refresh(fetch);
	})().catch(() => undefined);
	return probed;
}

/** A GET of `path`, refreshing the session once on a 401. Null when signed out; throws otherwise. */
export async function read<T>(fetch: typeof globalThis.fetch, path: string): Promise<T | null> {
	await renewAhead(fetch);
	let response = await send(fetch, 'GET', path);
	let body = response.ok ? await response.json().catch(() => ({})) : null;
	// `/auth/session` answers 200 `refresh_needed` for a lapsed access token: the same as a 401,
	// and never returned as the User's session.
	const lapsed = response.status === 401 || body?.refresh_needed === true;
	if (lapsed) {
		if (!(await refresh(fetch))) return null;
		response = await send(fetch, 'GET', path);
		body = response.ok ? await response.json().catch(() => ({})) : null;
		if (body?.refresh_needed === true) return null;
	}
	if (response.status === 401) return null;
	body ??= await response.json().catch(() => ({}));
	if (!response.ok)
		throw new ApiError(response.status, body?.error ?? null, body?.reason ?? null, body ?? {});
	return body as T;
}

/**
 * A page's read or a change: `read`, but a 401 that refreshing can't fix throws `SignedOut`, so
 * callers never mistake an ended session for an answer. Pages catch it in `change` or let their
 * load fail; the layout then reads the shell again and shows the sign-in page. Only a caller that
 * passes `timeoutMs` bounds its request (the settings page gives its requests 10 seconds); a
 * successful answer that is not a JSON object throws `MalformedResponseError` instead of becoming
 * an empty answer.
 */
export async function call<T>(
	method: 'GET' | 'POST',
	path: string,
	body: Record<string, unknown> = {},
	f: typeof globalThis.fetch = fetch,
	timeoutMs?: number
): Promise<T> {
	return withTimeout(timeoutMs, async (signal) => {
		await renewAhead(f);
		if (signal?.aborted) throw signal.reason ?? new RequestTimeoutError();
		let response = await send(f, method, path, body, signal);
		if (response.status === 401 && (await refresh(f))) {
			if (signal?.aborted) throw signal.reason ?? new RequestTimeoutError();
			response = await send(f, method, path, body, signal);
		}
		if (response.status === 401) throw new SignedOut();
		const { answer, valid } = await answerOf(response);
		if (!response.ok)
			throw new ApiError(
				response.status,
				textOrNull(answer.error),
				textOrNull(answer.reason),
				answer
			);
		if (!valid) throw new MalformedResponseError(response.status);
		return answer as T;
	});
}

export const get = <T>(path: string, f: typeof globalThis.fetch = fetch, timeoutMs?: number) =>
	call<T>('GET', path, {}, f, timeoutMs);
export const post = <T>(
	path: string,
	body: Record<string, unknown> = {},
	f: typeof globalThis.fetch = fetch,
	timeoutMs?: number
) => call<T>('POST', path, body, f, timeoutMs);

/** A path segment or query value, encoded. */
export const q = encodeURIComponent;

/**
 * The shell's data, or null when nobody is signed in. Read again on every navigation, so the
 * sidebar never shows access the server has since taken away.
 */
export async function loadShell(
	fetch: typeof globalThis.fetch,
	privileged: boolean
): Promise<Shell | null> {
	const session = await read<Session>(fetch, '/auth/session');
	if (!session) return null;
	// Null from either: the session ended meanwhile. The count may fail on its own (undefined)
	// without hiding the shell.
	const [projects, invitations] = await Promise.all([
		read<{ projects: Project[] }>(fetch, '/api/projects'),
		read<{ invitations: unknown[] }>(fetch, '/api/invitations').catch(() => undefined)
	]);
	if (projects === null || invitations === null) return null;
	return {
		session,
		projects: projects.projects,
		invitations: invitations ? invitations.invitations.length : null,
		// The server's answer in the session, not a probe of an admin-only route: a member's page
		// loads never request one. The admin API checks again on every call.
		admin: privileged && session.platform_admin === true
	};
}

/** Ends the session; the server clears the cookies. False when it could not. */
export async function signOut(fetch: typeof globalThis.fetch): Promise<boolean> {
	const response = await send(fetch, 'POST', '/auth/session/logout').catch(() => null);
	return !!response?.ok;
}
