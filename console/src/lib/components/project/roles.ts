import { title } from '#lib/messages.ts';

/** Roles a manager can give; the Owner role moves only by a transfer. */
export const ASSIGNABLE = ['admin', 'member', 'viewer'] as const;

export const ROLE_OPTIONS = ASSIGNABLE.map((r) => ({ value: r, label: title(r) }));

/** What each role allows, one line each, for the role pickers. */
export const ROLE_HINT =
	'Admins manage members and invitations; Members can run work; Viewers can only look. No role grants HPC access by itself.';
