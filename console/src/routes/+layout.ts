import { loadShell, SHELL, type Shell } from '#lib/api.ts';
import { privilegedApi, supersedeShell, takeShell } from '#lib/shell.ts';
import type { LayoutLoad } from './$types';

export const load: LayoutLoad = async ({ fetch, depends }) => {
	depends(SHELL);
	try {
		// After a navigation the shell was already read in the background (#lib/shell.ts).
		const taken = takeShell();
		// Read here instead: any background read still in flight is older and is dropped.
		if (!taken) supersedeShell();
		const shell = await (taken ?? loadShell(fetch, privilegedApi()));
		return { shell: shell as Shell | null, failed: false };
	} catch {
		return { shell: null, failed: true };
	}
};
