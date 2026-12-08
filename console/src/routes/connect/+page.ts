import { ApiError, get, SignedOut } from '#lib/api.ts';
import type { Connect } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch }) => {
	try {
		return {
			connect: await get<Connect>('/api/connect', fetch),
			refused: false,
			signedOut: false
		};
	} catch (error) {
		if (error instanceof SignedOut) return { connect: null, refused: false, signedOut: true };
		// The server refused this session the connection settings (403): said so, not "reload".
		if (error instanceof ApiError && error.status === 403)
			return { connect: null, refused: true, signedOut: false };
		return { connect: null, refused: false, signedOut: false };
	}
};
