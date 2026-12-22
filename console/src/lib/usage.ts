/**
 * GPU-hour showback (#456): the answers of `/api/usage`, `/api/projects/<id>/usage` and
 * `/api/admin/usage`, the range the pages ask for, and how figures read.
 */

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

export interface Figures {
	gpu_hours: number;
	gpu_seconds: number;
	attempts: number;
	uncounted: Uncounted;
	breakdown: BreakdownRow[];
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
	}[];
}

export type RangeKind = 'month' | '30d' | 'custom';

/** The range picked: a preset, or custom dates (`YYYY-MM-DD`, both days included). */
export interface Range {
	kind: RangeKind;
	from: string;
	to: string;
}

export const RANGES: { value: RangeKind; label: string }[] = [
	{ value: 'month', label: 'This month' },
	{ value: '30d', label: 'Last 30 days' },
	{ value: 'custom', label: 'Custom' }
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

/** `1,234.5` GPU-hours: one decimal, none when whole. */
export function hours(value: number): string {
	return value.toLocaleString('en-US', { maximumFractionDigits: 1 });
}

/** A breakdown row's name: `Platform · a100`. */
export function breakdownLabel(row: BreakdownRow): string {
	return `${row.platform?.name ?? 'Unknown platform'} · ${row.gpu_type ?? 'type not reported'}`;
}

/** What a figure leaves out, in one sentence, or null when nothing is. */
export function uncountedText(left: Uncounted): string | null {
	if (!left.total) return null;
	const parts = [
		left.running && `${left.running} still running`,
		left.pending && `${left.pending} waiting for Slurm accounting`,
		left.unavailable + left.incomplete &&
			`${left.unavailable + left.incomplete} without a complete Slurm record`
	].filter(Boolean);
	const noun = left.total === 1 ? 'attempt isn’t' : 'attempts aren’t';
	return `${left.total} ${noun} counted: ${parts.join(', ')}.`;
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
	const used = `And ${hours(elsewhere.gpu_hours)} GPU-hours in projects you no longer belong to.`;
	return left ? `${used} There: ${left}` : used;
}

/** Who a member row is. */
export function memberName(member: MemberUsage): string {
	if (member.kind === 'former') return 'Former members';
	if (member.kind === 'service') return 'CI service identities';
	return member.display_name ?? member.email ?? 'Unnamed member';
}
