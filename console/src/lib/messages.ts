import { ApiError, SignedOut } from './api.ts';
import { formatLocale } from './i18n.ts';
import { m } from './paraglide/messages.js';

/** A message with no inputs. */
type Text = () => string;

/**
 * The server's error codes, said plainly in the page's language (#466). The server's own words
 * stay English and are never translated: an unknown code falls back to its `message`.
 */
export const ERRORS: Record<string, Text> = {
	not_found: m.error_not_found,
	member_not_found: m.error_member_not_found,
	user_not_found: m.error_user_not_found,
	no_account_for_email: m.error_no_account_for_email,
	already_member: m.error_already_member,
	already_invited: m.error_already_invited,
	invitation_not_found: m.error_invitation_not_found,
	email_mismatch: m.error_email_mismatch,
	invitation_unavailable: m.error_invitation_unavailable,
	owner_rule: m.error_owner_rule,
	last_platform_admin: m.error_last_platform_admin,
	user_not_active: m.error_user_not_active,
	deletion_blocked: m.error_deletion_blocked,
	invalid_request: m.error_invalid_request,
	cross_origin: m.error_cross_origin,
	unavailable: m.error_unavailable,
	unauthenticated: m.error_unauthenticated,
	platform_not_granted: m.error_platform_not_granted,
	account_not_found: m.error_account_not_found,
	account_rule: m.error_account_rule,
	email_disabled: m.error_email_disabled,
	request_id_reused: m.error_request_id_reused,
	rate_limited: m.error_rate_limited,
	batch_too_large: m.error_batch_too_large,
	version_conflict: m.error_version_conflict,
	above_platform_ceiling: m.error_above_platform_ceiling,
	invalid_limit: m.error_invalid_limit,
	locked_by_platform_override: m.error_locked_by_platform_override,
	executions_unavailable: m.error_executions_unavailable,
	hpc_unreachable: m.error_hpc_unreachable,
	execution_no_log: m.error_execution_no_log,
	other_platform: m.error_other_platform,
	user_session_required: m.error_user_session_required,
	listing_timeout: m.error_listing_timeout,
	log_unavailable: m.error_log_unavailable,
	archive_unavailable: m.error_archive_unavailable
};

/** Why a 403 refused. */
export const REASONS: Record<string, Text> = {
	role: m.reason_role,
	not_own_run: m.reason_not_own_run,
	owner_only: m.reason_owner_only,
	owner_protected: m.reason_owner_protected,
	owner_by_transfer_only: m.reason_owner_by_transfer_only,
	invalid_role: m.reason_invalid_role,
	browser_only: m.reason_browser_only,
	not_a_member: m.reason_not_a_member,
	not_project_admin: m.reason_not_project_admin,
	platform_admin_required: m.reason_platform_admin_required,
	self_role_change: m.reason_self_role_change,
	self_deletion: m.reason_self_deletion,
	project_owner: m.reason_project_owner,
	last_project_admin: m.reason_last_project_admin,
	last_org_admin: m.reason_last_org_admin
};

/** What a Project still needs to run work on this Controller, for its members. */
export const INELIGIBLE: Record<string, Text> = {
	controller: m.ineligible_controller,
	role: m.ineligible_role,
	provider: m.ineligible_provider,
	platform: m.ineligible_platform,
	account: m.ineligible_account
};

/** A missing requirement, said plainly; one this Console doesn't know is named generically. */
export const ineligible = (reason: string): string =>
	(Object.hasOwn(INELIGIBLE, reason) ? INELIGIBLE[reason] : m.ineligible_other)();

const known = (table: Record<string, Text>, code: string | null): Text | null =>
	code && Object.hasOwn(table, code) ? table[code] : null;

/**
 * A failure, as one sentence, most specific first (#466):
 * 1. a `reason` this Console knows, in the page's language;
 * 2. a `reason` it doesn't know: the server's own (English) `message`, which says more than the
 *    code's generic sentence, else the known `code`'s translation;
 * 3. no `reason`: the known `code`'s translation;
 * 4. otherwise the server's `message`, else a sentence naming the code.
 */
export function describe(error: unknown): string {
	if (error instanceof SignedOut) return m.error_unauthenticated();
	if (error instanceof ApiError) {
		const reason = known(REASONS, error.reason);
		if (reason) return reason();
		const raw = error.body?.message;
		const message = typeof raw === 'string' && raw.trim() ? raw : null;
		if (error.reason && message) return message;
		const code = known(ERRORS, error.code);
		if (code) return code();
		if (message) return message;
		if (error.status >= 500) return m.error_server();
		return m.error_refused({ code: error.code ?? String(error.status) });
	}
	return m.error_unreachable();
}

export const title = (s: string) =>
	s ? s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, ' ') : s;

/** A day, as "2 Dec 2026". */
export function day(iso: string | null | undefined): string {
	if (!iso) return '—';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleDateString(formatLocale(), { day: 'numeric', month: 'short', year: 'numeric' });
}

/** A calendar date the server sends as `YYYY-MM-DD` (UTC), as `day` shows dates. */
export function calendarDay(date: string | null | undefined): string {
	if (!date || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return '—';
	const d = new Date(`${date}T00:00:00Z`);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleDateString(formatLocale(), {
				day: 'numeric',
				month: 'short',
				year: 'numeric',
				timeZone: 'UTC'
			});
}

/**
 * How a time of day is written: the locale's own clock, except Chinese, which reads a 24-hour
 * clock ("14:05") rather than 「下午02:05」, so a timestamp fits the columns English does.
 */
const clockOptions = (): Intl.DateTimeFormatOptions =>
	formatLocale().startsWith('zh')
		? { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }
		: { hour: '2-digit', minute: '2-digit' };

/** A moment's time of day, as "14:05": shown under its `day` where a column is narrow. */
export function clock(iso: string | null | undefined): string {
	if (!iso) return '';
	const d = new Date(iso);
	return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString(formatLocale(), clockOptions());
}

/** A moment in one short line, as "11 Dec, 06:04": the full `when` goes in a tooltip. */
export function short(iso: string | null | undefined): string {
	if (!iso) return '—';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleString(formatLocale(), {
				day: 'numeric',
				month: 'short',
				...clockOptions()
			});
}

/** A moment, as "2 Dec 2026, 14:05". */
export function when(iso: string | null | undefined): string {
	if (!iso) return '—';
	const d = new Date(iso);
	return Number.isNaN(d.getTime())
		? '—'
		: d.toLocaleString(formatLocale(), {
				day: 'numeric',
				month: 'short',
				year: 'numeric',
				...clockOptions()
			});
}

/** What the Console says about a Platform whose compute nodes have no network (#435). */
export const computeNetworkNotice = (): string => m.platform_no_network();

/** How the Console marks a Platform without GPUs (#460). */
export const cpuOnlyLabel = (): string => m.platform_cpu_only();

/**
 * A Platform's name with `CPU only` after it when the server reports it has no GPUs (`gpu`
 * `none`); a Platform with GPUs, or a server that says nothing, keeps its plain name.
 */
export function platformName(platform: { display_name: string; gpu?: string | null }): string {
	return platform.gpu === 'none'
		? `${platform.display_name} · ${cpuOnlyLabel()}`
		: platform.display_name;
}
