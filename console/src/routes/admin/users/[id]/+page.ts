import { get } from '#lib/api.ts';
import type { AdminApiToken } from '#lib/api-tokens.ts';
import { adminGet, isAdmin, isChange, nameOf } from '#lib/components/admin/admin.ts';
import { namesFor } from '#lib/components/admin/names.ts';
import type { AuditEvent, DirectoryUserDetail, Membership, RoleEvent } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent, params }) => {
	if (!(await isAdmin(parent))) return { user: null };
	const id = params.id;
	const read = (by: string) =>
		get<{ events: AuditEvent[] }>(`/api/admin/audit?${by}=${id}&changes=true&limit=50`, fetch).then(
			(r) => r.events,
			() => null
		);
	const [user, memberships, acted, targeted, roleEvents, tokens] = await Promise.all([
		adminGet<DirectoryUserDetail>(`/api/admin/users/${id}`, fetch),
		get<{ memberships: Membership[] }>(`/api/admin/users/${id}/projects`, fetch).then(
			(r) => r.memberships,
			() => null
		),
		read('actor_user_id'),
		read('target_user_id'),
		// Who granted or removed their service role, from the platform audit log.
		get<{ events: RoleEvent[] }>(`/api/admin/users/${id}/role-events?limit=20`, fetch).then(
			(r) => r.events,
			() => null
		),
		get<{ tokens: AdminApiToken[] }>(`/api/admin/api-tokens?user_id=${id}`, fetch).then(
			(r) => r.tokens,
			() => null
		)
	]);
	// What they did and what was done to them, newest first, each once.
	let events: AuditEvent[] | null = null;
	if (acted || targeted) {
		const byId = new Map<number, AuditEvent>();
		for (const e of [...(acted ?? []), ...(targeted ?? [])]) if (isChange(e)) byId.set(e.id, e);
		events = [...byId.values()].sort((a, b) => b.id - a.id).slice(0, 20);
	}
	const names = await namesFor(
		[...(events ?? []), ...(roleEvents ?? [])],
		{ [user.id]: nameOf(user) },
		fetch
	);
	return { user, memberships, events, roleEvents, names, tokens };
};
