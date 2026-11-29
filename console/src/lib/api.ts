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

/** What the shell's data is loaded under (`depends`), to read it again with `invalidate`. */
export const SHELL = 'nest:shell';

/** A refused request, with the server's error code. */
export class ApiError extends Error {
	constructor(
		readonly status: number,
		readonly code: string | null
	) {
		super(code ?? `HTTP ${status}`);
	}
}

const send = (fetch: typeof globalThis.fetch, method: 'GET' | 'POST', path: string) =>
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
		body: method === 'POST' ? '{}' : undefined
	});

let refreshing: Promise<boolean> | null = null;

/**
 * Renews the access token from the refresh cookie. One at a time: the refresh secret rotates, so
 * a second concurrent use of the old one would be treated as a replay and end the session.
 */
function refresh(fetch: typeof globalThis.fetch): Promise<boolean> {
	refreshing ??= send(fetch, 'POST', '/auth/session/refresh')
		.then((r) => r.ok)
		.catch(() => false)
		.finally(() => (refreshing = null));
	return refreshing;
}

/** A GET of `path`, refreshing the session once on a 401. Null when signed out. */
export async function read<T>(fetch: typeof globalThis.fetch, path: string): Promise<T | null> {
	let response = await send(fetch, 'GET', path);
	if (response.status === 401 && (await refresh(fetch))) response = await send(fetch, 'GET', path);
	if (response.status === 401) return null;
	const body = await response.json().catch(() => ({}));
	if (!response.ok) throw new ApiError(response.status, body?.error ?? null);
	return body as T;
}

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
	const [projects, invitations, admin] = await Promise.all([
		read<{ projects: Project[] }>(fetch, '/api/projects'),
		read<{ invitations: unknown[] }>(fetch, '/api/invitations').catch(() => null),
		// The server's answer, not a guess: 200 for an active platform admin, 403 otherwise.
		privileged
			? read(fetch, '/api/admin/users?limit=1').then(
					(r) => r !== null,
					() => false
				)
			: false
	]);
	if (!projects) return null;
	return {
		session,
		projects: projects.projects,
		invitations: invitations ? invitations.invitations.length : null,
		admin
	};
}

/** Ends the session. The server clears the cookies; a failure leaves nothing to undo. */
export async function signOut(fetch: typeof globalThis.fetch) {
	await send(fetch, 'POST', '/auth/session/logout').catch(() => undefined);
}
