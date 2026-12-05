import { SignedOut } from '#lib/api.ts';
import { readConnect } from '#lib/components/project/load.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch }) => {
	try {
		return { connect: await readConnect(fetch), signedOut: false };
	} catch (error) {
		if (error instanceof SignedOut) return { connect: null, signedOut: true };
		throw error;
	}
};
