import { get } from '#lib/api.ts';
import type { DirectoryUser } from '#lib/types.ts';
import { nameOf } from './admin.ts';

/**
 * Names for the people in some audit events, read one by one (there are few): those already
 * known are passed in. One that can't be read stays unnamed rather than failing the page.
 */
export async function namesFor(
	events: { actor_user_id: string | null; target_user_id: string | null }[],
	known: Record<string, string>,
	fetch: typeof globalThis.fetch
): Promise<Record<string, string>> {
	const ids = new Set<string>();
	for (const e of events)
		for (const id of [e.actor_user_id, e.target_user_id]) if (id && !known[id]) ids.add(id);
	const found = await Promise.all(
		[...ids].slice(0, 20).map((id) =>
			get<DirectoryUser>(`/api/admin/users/${id}`, fetch).then(
				(u) => [id, nameOf(u)] as const,
				() => null
			)
		)
	);
	return { ...known, ...Object.fromEntries(found.filter((f) => f !== null)) };
}
