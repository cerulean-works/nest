import type { AdminApiToken } from '#lib/api-tokens.ts';
import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { PageLoad } from './$types';

/** Everyone's API tokens, never a value: platform administrators only, as the server decides. */
export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { tokens: null };
	const { tokens } = await adminGet<{ tokens: AdminApiToken[] }>('/api/admin/api-tokens', fetch);
	return { tokens };
};
