import { loadShell, SHELL, type Shell } from '#lib/api.ts';
import { privilegedApi, takeShell } from '#lib/shell.ts';
import type { LayoutLoad } from './$types';

export const load: LayoutLoad = async ({ fetch, depends }) => {
	depends(SHELL);
	try {
		// After a navigation the shell was already read in the background (#lib/shell.ts).
		const shell = await (takeShell() ?? loadShell(fetch, privilegedApi()));
		return { shell: shell as Shell | null, failed: false };
	} catch {
		return { shell: null, failed: true };
	}
};
