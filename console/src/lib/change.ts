import { toast } from '@cerulean-works/ui';
import { invalidate, invalidateAll } from '$app/navigation';
import { ApiError, SHELL, SignedOut } from './api.ts';
import { describe } from './messages.ts';

/**
 * Whether a refusal means the caller's access changed under the page: the Project is gone or
 * they lost it (`not_found`, 410), or their role no longer allows what the page offered (403).
 * Other 404s, such as `no_account_for_email`, are answers about the request itself.
 */
function accessChanged(error: unknown): boolean {
	if (!(error instanceof ApiError)) return false;
	return error.status === 403 || error.status === 410 || error.code === 'not_found';
}

/**
 * Runs a change, then reads the page again (what the caller may do can have changed), and says
 * how it went. Resolves to the server's answer, or throws the failure's sentence for a dialog
 * to show next to its fields. An ended session reads the shell again, which shows sign-in; a
 * refusal that means the caller's access changed reads the page again too, as the old Console
 * did, and says why at the foot of the window, since the form may be gone.
 */
export async function change<T>(run: () => Promise<T>, done?: string | ((r: T) => string)) {
	try {
		const result = await run();
		await invalidateAll();
		if (done) toast.success(typeof done === 'function' ? done(result) : done);
		return result;
	} catch (error) {
		const message = describe(error);
		if (error instanceof SignedOut) await invalidate(SHELL);
		else if (accessChanged(error)) {
			// Long enough to read: the form it was about may be gone.
			toast.error(message, { duration: 8000 });
			await invalidateAll();
		}
		throw new Error(message, { cause: error });
	}
}
