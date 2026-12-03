import { loadShell, SHELL, type Shell } from '#lib/api.ts';
import type { LayoutLoad } from './$types';

export const load: LayoutLoad = async ({ fetch, depends }) => {
	depends(SHELL);
	// The listener writes whether it serves the privileged management API into the page.
	const privileged = document.documentElement.dataset.privilegedApi === 'available';
	try {
		return { shell: (await loadShell(fetch, privileged)) as Shell | null, failed: false };
	} catch {
		return { shell: null, failed: true };
	}
};
