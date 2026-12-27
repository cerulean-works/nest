import { readOwnUsage, UsageAnswerError } from '#lib/usage.ts';
import type { PageLoad } from './$types';

/** The signed-in User's own GPU-hours, over the last 30 days to start. */
export const load: PageLoad = async ({ fetch }) => {
	try {
		return { usage: await readOwnUsage(fetch), loadError: null };
	} catch (failure) {
		if (failure instanceof UsageAnswerError) return { usage: null, loadError: failure.message };
		throw failure;
	}
};
