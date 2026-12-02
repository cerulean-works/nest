import { invalidate, invalidateAll } from '$app/navigation';
import { SHELL, SignedOut } from './api.ts';
import { describe } from './messages.ts';
import { notify } from './notify.svelte.ts';

/**
 * Runs a change, then reads the page again (what the caller may do can have changed), and says
 * how it went. Resolves to the server's answer, or throws the failure's sentence for a dialog
 * to show next to its fields. An ended session reads the shell again, which shows sign-in.
 */
export async function change<T>(run: () => Promise<T>, done?: string | ((r: T) => string)) {
	try {
		const result = await run();
		await invalidateAll();
		if (done) notify(typeof done === 'function' ? done(result) : done);
		return result;
	} catch (error) {
		if (error instanceof SignedOut) {
			await invalidate(SHELL);
			throw new Error(describe(error), { cause: error });
		}
		throw new Error(describe(error), { cause: error });
	}
}
