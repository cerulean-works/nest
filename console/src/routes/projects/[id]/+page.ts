import { get, q, SignedOut, type Shell } from '#lib/api.ts';
import { attempt, readConnect, rememberProject } from '#lib/components/project/load.ts';
import type { Member, ProjectDetail } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, params, parent }) => {
	const { shell } = (await parent()) as { shell: Shell | null };
	const id = params.id.toLowerCase();
	const read = await attempt(
		Promise.all([
			get<ProjectDetail>(`/api/projects/${q(id)}`, fetch),
			get<{ members: Member[] }>(`/api/projects/${q(id)}/members`, fetch)
		])
	);
	let connect;
	try {
		connect = read.ok ? await readConnect(fetch) : null;
	} catch (error) {
		if (!(error instanceof SignedOut)) throw error;
		return { id, read: { ok: false as const, why: 'signedOut' as const }, connect: null };
	}
	// Connect offers the last Project opened here first.
	if (read.ok && shell) rememberProject(shell.session.user_id, id);
	return { id, read, connect };
};
