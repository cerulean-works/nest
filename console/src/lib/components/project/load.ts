import { ApiError, get, SignedOut } from '#lib/api.ts';
import type { Connect } from '#lib/types.ts';

/**
 * What a page's read came to: the answer, or why there is none. Pages show `missing` as "not
 * available", `refused` as "only the Owner and Admins", and `signedOut` by reading the shell
 * again (see `SignedOutGate`), which shows the sign-in page.
 */
export type Outcome<T> =
	{ ok: true; value: T } | { ok: false; why: 'missing' | 'refused' | 'signedOut' };

export async function attempt<T>(read: Promise<T>): Promise<Outcome<T>> {
	try {
		return { ok: true, value: await read };
	} catch (error) {
		if (error instanceof SignedOut) return { ok: false, why: 'signedOut' };
		if (error instanceof ApiError && (error.status === 404 || error.status === 410))
			return { ok: false, why: 'missing' };
		if (error instanceof ApiError && error.status === 403) return { ok: false, why: 'refused' };
		throw error;
	}
}

/** The connection settings and eligibility, or null when the server couldn't give them. */
export async function readConnect(fetch: typeof globalThis.fetch): Promise<Connect | null> {
	try {
		return await get<Connect>('/api/connect', fetch);
	} catch (error) {
		if (error instanceof SignedOut) throw error;
		return null;
	}
}

/** The browser remembers only the last Project opened here (its ID), per user, for Connect. */
const STORE_PREFIX = 'nest.console.project.';

export function rememberProject(userId: string, projectId: string) {
	try {
		localStorage.setItem(STORE_PREFIX + userId, projectId);
	} catch {
		// Storage refused: Connect falls back to the first Project that can run.
	}
}

export function lastProject(userId: string): string | null {
	try {
		return localStorage.getItem(STORE_PREFIX + userId);
	} catch {
		return null;
	}
}
