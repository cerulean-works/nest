import { ApiError, SignedOut } from './api.ts';

/** The server's error codes, said plainly. The old Console's words, kept where they were clear. */
export const ERRORS: Record<string, string> = {
	not_found: 'This doesn’t exist, or you no longer have access to it.',
	member_not_found: 'That person isn’t a member of this Project.',
	user_not_found: 'No active Nest user matches.',
	no_account_for_email:
		'Nobody with that email has signed in to Nest yet. Send them an invitation instead.',
	already_member: 'That person is already a member of this Project.',
	already_invited: 'There is already a pending invitation for that email address.',
	invitation_not_found: 'That invitation doesn’t exist or isn’t addressed to you.',
	email_mismatch: 'This invitation was sent to a different email address.',
	invitation_unavailable: 'This invitation is no longer available.',
	owner_rule: 'The Owner’s membership can’t be changed this way.',
	last_platform_admin:
		'Nest needs at least one active platform administrator, so this one can’t be removed.',
	user_not_active:
		'This person is disabled or deleted. Only active users can become platform administrators.',
	deletion_blocked: 'This person can’t be deleted yet.',
	invalid_request: 'A value is missing or not valid. Check the form and try again.',
	cross_origin: 'The request was refused because it didn’t come from this Console.',
	unavailable: 'Nest is unavailable. Try again later.',
	unauthenticated: 'Your session has ended. Sign in again.',
	platform_not_granted: 'Grant the Platform to this Project before linking an account on it.',
	account_not_found: 'That Slurm account isn’t registered on this Platform.',
	account_rule: 'That account link isn’t allowed.',
	email_disabled: 'Email delivery is off on this Nest, so nothing was sent.',
	request_id_reused:
		'That send was already used, so nothing was sent. Send again for a new message.',
	rate_limited: 'Too many requests for now. Try again later.',
	batch_too_large: 'Invite at most 50 addresses at a time.',
	version_conflict:
		'Someone changed this limit after you opened the page. The page now shows the current value: check it, then try again.',
	above_platform_ceiling:
		'That is above this Platform’s ceiling, which a platform administrator sets. Choose a lower value.',
	invalid_limit: 'Enter a whole number, 1 or more, within the limit’s maximum.',
	locked_by_platform_override:
		'A platform administrator set this limit. Only a platform administrator can change or clear it.',
	executions_unavailable: 'This Nest doesn’t keep an Execution Registry, so it has no executions.',
	hpc_unreachable:
		'The HPC login node couldn’t be reached just now, so nothing was read. Try again shortly.',
	execution_no_log:
		'A batch job writes its output wherever its own script says; Nest doesn’t keep it.',
	other_platform: 'This run is on another HPC Platform, so this Nest can’t read it.',
	user_session_required:
		'Reading this run needs the submitter’s own HPC session, which this Nest doesn’t have.',
	listing_timeout: 'That listing reads too much history. Choose a shorter time range.',
	log_unavailable: 'There is no log to download.'
};

/** Why a 403 refused. */
export const REASONS: Record<string, string> = {
	role: 'Your role doesn’t allow this.',
	not_own_run: 'Only the member who submitted a run can cancel it.',
	owner_only: 'Only the Project Owner can do this.',
	owner_protected: 'The Owner’s membership can’t be changed or removed.',
	owner_by_transfer_only: 'The Owner role can be given only by an ownership transfer.',
	invalid_role: 'Choose Admin, Member or Viewer.',
	browser_only: 'This needs a browser session.',
	not_a_member: 'You aren’t a member.',
	not_project_admin: 'Only the Project’s Owner and Admins can change its limits.',
	platform_admin_required: 'Only platform administrators can do this.',
	self_role_change:
		'You can’t change your own platform role here. Another administrator, or the operator, can.',
	self_deletion: 'You can’t delete yourself. Another platform administrator can.',
	project_owner:
		'They still own a Project. Only its current Owner can transfer it to another member, so a disabled Owner has to be re-enabled to do that first.',
	last_project_admin:
		'They are the only active Owner or Admin of a Project. Make another member an Admin there, or re-enable its Owner, first.',
	last_org_admin:
		'They are the only active admin of an Organization. Add another org admin there first.'
};

/** What a Project still needs to run work on this Controller, for its members. */
export const INELIGIBLE: Record<string, string> = {
	controller:
		'This Controller serves no HPC Platform yet, so no Project can run here. Contact the operator.',
	role: 'Your role can’t run work. Ask the Project’s Owner or an Admin for the Member role.',
	provider:
		'The Project isn’t approved for this Controller’s Provider yet. A platform administrator approves it.',
	platform:
		'This Controller’s HPC Platform isn’t granted to the Project. A platform administrator grants it.',
	account:
		'The Project has no default Slurm account on this Platform. A platform administrator links one.'
};

/** A failure, as one sentence. */
export function describe(error: unknown): string {
	if (error instanceof SignedOut) return ERRORS.unauthenticated;
	if (error instanceof ApiError) {
		if (error.reason && REASONS[error.reason]) return REASONS[error.reason];
		if (error.code && ERRORS[error.code]) return ERRORS[error.code];
		if (error.status >= 500) return 'Nest couldn’t finish this. Try again.';
		return `Nest refused this (${error.code ?? error.status}).`;
	}
	return 'Nest couldn’t be reached. Check your connection and try again.';
}

export const title = (s: string) =>
	s ? s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, ' ') : s;

/** A day, as "2 Dec 2026". */
export function day(iso: string | null | undefined): string {
	if (!iso) return '—';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

/** A calendar date the server sends as `YYYY-MM-DD` (UTC), as `day` shows dates. */
export function calendarDay(date: string | null | undefined): string {
	if (!date || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return '—';
	const d = new Date(`${date}T00:00:00Z`);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleDateString(undefined, {
				day: 'numeric',
				month: 'short',
				year: 'numeric',
				timeZone: 'UTC'
			});
}

/** A moment's time of day, as "14:05": shown under its `day` where a column is narrow. */
export function clock(iso: string | null | undefined): string {
	if (!iso) return '';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? ''
		: d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

/** A moment in one short line, as "11 Dec, 06:04": the full `when` goes in a tooltip. */
export function short(iso: string | null | undefined): string {
	if (!iso) return '—';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleString(undefined, {
				day: 'numeric',
				month: 'short',
				hour: '2-digit',
				minute: '2-digit'
			});
}

/** A moment, as "2 Dec 2026, 14:05". */
export function when(iso: string | null | undefined): string {
	if (!iso) return '—';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleString(undefined, {
				day: 'numeric',
				month: 'short',
				year: 'numeric',
				hour: '2-digit',
				minute: '2-digit'
			});
}

/** What the Console says about a Platform whose compute nodes have no network (#435). */
export const COMPUTE_NETWORK_NOTICE = 'Compute nodes on this Platform have no internet access.';

/** How the Console marks a Platform without GPUs (#460). */
export const CPU_ONLY_LABEL = 'CPU only';

/**
 * A Platform's name with `CPU only` after it when the server reports it has no GPUs (`gpu`
 * `none`); a Platform with GPUs, or a server that says nothing, keeps its plain name.
 */
export function platformName(platform: { display_name: string; gpu?: string | null }): string {
	return platform.gpu === 'none'
		? `${platform.display_name} · ${CPU_ONLY_LABEL}`
		: platform.display_name;
}
