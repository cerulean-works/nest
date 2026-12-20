import { get, q, SignedOut } from '#lib/api.ts';
import { attempt, readConnect } from '#lib/components/project/load.ts';
import type { Member, ProjectDetail } from '#lib/types.ts';
import type { PageLoad } from './$types';

// No `parent()`: the shell is read again after each navigation, and this page would load again
// with it. All three reads go out at once.
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const connecting = readConnect(fetch).then(
		(connect) => ({ connect }),
		(error) => {
			if (error instanceof SignedOut) return { signedOut: true as const };
			throw error;
		}
	);
	const [read, settings] = await Promise.all([
		attempt(
			Promise.all([
				get<ProjectDetail>(`/api/projects/${q(id)}`, fetch),
				get<{ members: Member[] }>(`/api/projects/${q(id)}/members`, fetch)
			])
		),
		connecting
	]);
	if (read.ok && 'signedOut' in settings)
		return { id, read: { ok: false as const, why: 'signedOut' as const }, connect: null };
	return { id, read, connect: read.ok && 'connect' in settings ? settings.connect : null };
};
