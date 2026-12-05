import { get } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { MyInvitation } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch }) => ({
	read: await attempt(get<{ invitations: MyInvitation[] }>('/api/invitations', fetch)).catch(
		() => ({ ok: false as const, why: 'missing' as const })
	)
});
