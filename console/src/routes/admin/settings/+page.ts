import { error } from '@sveltejs/kit';
import { ApiError } from '#lib/api.ts';
import { isAdmin, revoked } from '#lib/components/admin/admin.ts';
import { describe } from '#lib/messages.ts';
import { readRuntimeSettings, SettingsAnswerError } from '#lib/runtime-settings.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { settings: null, loadError: null };
	try {
		return { settings: await readRuntimeSettings(fetch), loadError: null };
	} catch (failure) {
		if (failure instanceof SettingsAnswerError) {
			return { settings: null, loadError: failure.message };
		}
		revoked(failure);
		const status = failure instanceof ApiError ? failure.status : 503;
		error(status === 404 ? 404 : status, describe(failure));
	}
};
