/**
 * GPU-hour showback (#456), with CPU-hours beside it (#460): the answers of `/api/usage`, `/api/projects/<id>/usage` and
 * `/api/admin/usage`, the range the pages ask for, and how figures read.
 */

import { formatLocale } from './i18n.ts';
import { m } from './paraglide/messages.js';

export interface Uncounted {
	running: number;
	pending: number;
	unavailable: number;
	incomplete: number;
	total: number;
}

export interface BreakdownRow {
	platform: { id: string; slug: string; name: string } | null;
	gpu_type: string | null;
	gpu_hours: number;
	gpu_seconds: number;
	attempts: number;
}

export interface CpuBreakdownRow {
	platform: { id: string; slug: string; name: string } | null;
	cpu_hours: number;
	cpu_seconds: number;
	attempts: number;
}

export interface Figures {
	gpu_hours: number;
	gpu_seconds: number;
	attempts: number;
	uncounted: Uncounted;
	breakdown: BreakdownRow[];
	/** CPUs allocated × the time the allocation ran, for attempts with or without GPUs. */
	cpu_hours: number;
	cpu_seconds: number;
	cpu_attempts: number;
	cpu_uncounted: Uncounted;
	cpu_breakdown: CpuBreakdownRow[];
}

export interface OwnUsage {
	from: string;
	to: string;
	own: Figures;
	elsewhere: Figures;
	projects: { id: string; name: string; role: string; own: Figures; total: Figures }[];
}

export type MemberUsage = Figures & {
	kind: 'user' | 'former' | 'service';
	user_id: string | null;
	display_name: string | null;
	email: string | null;
	role: string | null;
};

export interface ProjectUsage {
	from: string;
	to: string;
	project: { id: string; name: string };
	role: string;
	support: boolean;
	total: Figures;
	own: Figures;
	/** Only for the Project's Owner and Admins and support access: absent for anyone else. */
	members?: MemberUsage[];
}

export interface AdminUsage {
	from: string;
	to: string;
	total: Figures;
	projects: (Figures & { id: string; name: string; deleted: boolean })[];
	users: (Figures & { id: string; display_name: string | null; email: string | null })[];
	pairs: {
		user_id: string | null;
		service_principal_id: string | null;
		project_id: string;
		gpu_hours: number;
		gpu_seconds: number;
		attempts: number;
		uncounted: Uncounted;
		cpu_hours: number;
		cpu_seconds: number;
		cpu_attempts: number;
	}[];
}

export type RangeKind = 'month' | '30d' | 'custom';

/** The range picked: a preset, or custom dates (`YYYY-MM-DD`, both days included). */
export interface Range {
	kind: RangeKind;
	from: string;
	to: string;
}

export const ranges = (): { value: RangeKind; label: string }[] => [
	{ value: 'month', label: m.usage_range_month() },
	{ value: '30d', label: m.usage_range_30d() },
	{ value: 'custom', label: m.usage_range_custom() }
];

const DAY = 86_400_000;

const iso = (time: number) => new Date(time).toISOString().slice(0, 10);

/** The default: the last 30 days, with custom dates prefilled to the same span. */
export function initialRange(now = new Date()): Range {
	return { kind: '30d', from: iso(now.getTime() - 30 * DAY), to: iso(now.getTime()) };
}

/**
 * The API query for a range (with its leading `?`), or null while custom dates are incomplete
 * or reversed. Days are UTC; a custom end date is included, so `to` is the day after it.
 */
export function rangeQuery(range: Range, now = new Date()): string | null {
	if (range.kind === '30d') return '';
	if (range.kind === 'month') {
		const first = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1);
		return `?from=${iso(first)}`;
	}
	const from = Date.parse(`${range.from}T00:00:00Z`);
	const to = Date.parse(`${range.to}T00:00:00Z`);
	if (Number.isNaN(from) || Number.isNaN(to) || to < from) return null;
	return `?from=${iso(from)}&to=${iso(to + DAY)}`;
}

/** `1,234.5` GPU- or CPU-hours: one decimal, none when whole. */
export function hours(value: number): string {
	return value.toLocaleString(formatLocale(), { maximumFractionDigits: 1 });
}

/** A breakdown row's name: `Platform · a100`. */
export function breakdownLabel(row: BreakdownRow): string {
	return `${row.platform?.name ?? m.usage_unknown_platform()} · ${row.gpu_type ?? m.usage_type_not_reported()}`;
}

/**
 * Whether two figures may leave out different attempts, so both notices are needed.
 * The page knows only the counts. The running, pending and unavailable attempts
 * are the same for both figures; the incomplete ones are judged by each figure's
 * own rule, and when either leaves any out the page cannot say which they are.
 */
export function leftOutDifferently(a: Uncounted, b: Uncounted): boolean {
	return (
		a.total !== b.total ||
		a.running !== b.running ||
		a.pending !== b.pending ||
		a.unavailable !== b.unavailable ||
		a.incomplete !== b.incomplete ||
		a.incomplete > 0 ||
		b.incomplete > 0
	);
}

/** What a figure leaves out, in one sentence, or null when nothing is. */
export function uncountedText(left: Uncounted): string | null {
	if (!left.total) return null;
	const incomplete = left.unavailable + left.incomplete;
	const parts = [
		left.running && m.usage_uncounted_running({ count: String(left.running) }),
		left.pending && m.usage_uncounted_pending({ count: String(left.pending) }),
		incomplete && m.usage_uncounted_incomplete({ count: String(incomplete) })
	].filter(Boolean);
	const inputs = { count: String(left.total), parts: parts.join(m.usage_uncounted_separator()) };
	return left.total === 1 ? m.usage_uncounted_one(inputs) : m.usage_uncounted_other(inputs);
}

/** Several figures' left-out attempts together. */
export function sumUncounted(parts: Uncounted[]): Uncounted {
	const sum = { running: 0, pending: 0, unavailable: 0, incomplete: 0, total: 0 };
	for (const part of parts) {
		sum.running += part.running;
		sum.pending += part.pending;
		sum.unavailable += part.unavailable;
		sum.incomplete += part.incomplete;
		sum.total += part.total;
	}
	return sum;
}

/** The caller's figures in Projects they no longer belong to, or null when there are none. */
export function elsewhereText(elsewhere: Figures): string | null {
	const left = uncountedText(elsewhere.uncounted);
	if (!elsewhere.gpu_seconds && !left) return null;
	const used = m.usage_elsewhere({ hours: hours(elsewhere.gpu_hours) });
	return left ? m.usage_elsewhere_there({ used, left }) : used;
}

/** Who a member row is. */
export function memberName(member: MemberUsage): string {
	if (member.kind === 'former') return m.usage_former_members();
	if (member.kind === 'service') return m.usage_service_identities();
	return member.display_name ?? member.email ?? m.usage_unnamed_member();
}
