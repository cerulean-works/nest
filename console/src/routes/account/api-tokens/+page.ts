import { get } from '#lib/api.ts';
import type { ApiToken } from '#lib/api-tokens.ts';
import type { PageLoad } from './$types';

/** The signed-in User's own API tokens, revoked and expired ones included. */
export const load: PageLoad = async ({ fetch }) => ({
	tokens: (await get<{ tokens: ApiToken[] }>('/api/account/api-tokens', fetch)).tokens
});
