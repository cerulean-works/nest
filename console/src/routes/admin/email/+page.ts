import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { EmailSettings, TestEmail } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { settings: null, tests: [] as TestEmail[] };
	const [settings, history] = await Promise.all([
		adminGet<EmailSettings>('/api/admin/email', fetch),
		adminGet<{ tests: TestEmail[] }>('/api/admin/email/tests', fetch)
	]);
	return { settings, tests: history.tests };
};
