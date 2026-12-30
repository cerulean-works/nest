/**
 * GPU-hour showback (#456), with CPU-hours beside it (#460): the answers of `/api/usage`, `/api/projects/<id>/usage` and
 * `/api/admin/usage`, the range the pages ask for, and how figures read.
 */

import { get, MalformedResponseError, RequestTimeoutError } from './api.ts';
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

/** How long one usage read may take before the page gives up on it. */
export const USAGE_TIMEOUT_MS = 30_000;

/** A usage answer the page could not trust: it timed out or had the wrong shape. */
export class UsageAnswerError extends Error {
	constructor(
		readonly kind: 'timeout' | 'malformed',
		message: string
	) {
		super(message);
		this.name = 'UsageAnswerError';
	}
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

/**
 * The default: the last 30 days, to the second, as the server counts them. Custom dates are whole
 * UTC days, so they are prefilled to 30 of them, today included: about the same span, not the same.
 */
export function initialRange(now = new Date()): Range {
	return { kind: '30d', from: iso(now.getTime() - 29 * DAY), to: iso(now.getTime()) };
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

/** What the CPU-hours leave out, or null when what the GPU-hours beside them leave out says it. */
export function cpuUncountedText(cpu: Uncounted, gpu: Uncounted): string | null {
	return leftOutDifferently(cpu, gpu) ? uncountedText(cpu) : null;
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
	const { uncounted, cpu_uncounted } = elsewhere;
	const left = uncountedText(uncounted);
	const cpuLeft = cpuUncountedText(cpu_uncounted, uncounted);
	if (!elsewhere.gpu_seconds && !elsewhere.cpu_seconds && !left && !cpuLeft) return null;
	const used = m.usage_elsewhere({
		gpu: hours(elsewhere.gpu_hours),
		cpu: hours(elsewhere.cpu_hours)
	});
	// One sentence for both figures only where they leave out the same attempts.
	if (left && !leftOutDifferently(cpu_uncounted, uncounted))
		return m.usage_elsewhere_there({ used, left });
	const said = left ? m.usage_elsewhere_gpu({ said: used, left }) : used;
	return cpuLeft ? m.usage_elsewhere_cpu({ said, left: cpuLeft }) : said;
}

/** Who a member row is. */
export function memberName(member: MemberUsage): string {
	if (member.kind === 'former') return m.usage_former_members();
	if (member.kind === 'service') return m.usage_service_identities();
	return member.display_name ?? member.email ?? m.usage_unnamed_member();
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const isString = (value: unknown): value is string => typeof value === 'string';

const isCount = (value: unknown): value is number =>
	typeof value === 'number' && Number.isInteger(value) && value >= 0;

const isHours = (value: unknown): value is number =>
	typeof value === 'number' && Number.isFinite(value) && value >= 0;

function parseArray<T>(value: unknown, parse: (item: unknown) => T | null): T[] | null {
	if (!Array.isArray(value)) return null;
	const out: T[] = [];
	for (const item of value) {
		const parsed = parse(item);
		if (parsed === null) return null;
		out.push(parsed);
	}
	return out;
}

function parseUncounted(value: unknown): Uncounted | null {
	if (!isRecord(value)) return null;
	const { running, pending, unavailable, incomplete, total } = value;
	if (
		!isCount(running) ||
		!isCount(pending) ||
		!isCount(unavailable) ||
		!isCount(incomplete) ||
		!isCount(total)
	)
		return null;
	return { running, pending, unavailable, incomplete, total };
}

/** A breakdown row's Platform: null when the run had none, undefined when the answer is not one. */
function parsePlatform(
	value: unknown
): { id: string; slug: string; name: string } | null | undefined {
	if (value === null) return null;
	if (!isRecord(value)) return undefined;
	const { id, slug, name } = value;
	if (!isString(id) || !isString(slug) || !isString(name)) return undefined;
	return { id, slug, name };
}

function parseFigures(value: unknown): Figures | null {
	if (!isRecord(value)) return null;
	const {
		gpu_hours,
		gpu_seconds,
		attempts,
		uncounted,
		breakdown,
		cpu_hours,
		cpu_seconds,
		cpu_attempts,
		cpu_uncounted,
		cpu_breakdown
	} = value;
	if (!isHours(gpu_hours) || !isCount(gpu_seconds) || !isCount(attempts)) return null;
	if (!isHours(cpu_hours) || !isCount(cpu_seconds) || !isCount(cpu_attempts)) return null;
	const left = parseUncounted(uncounted);
	const cpuLeft = parseUncounted(cpu_uncounted);
	const rows = parseArray(breakdown, (row) => {
		if (!isRecord(row)) return null;
		const { platform, gpu_type, gpu_hours: hours, gpu_seconds: seconds, attempts: runs } = row;
		const owner = parsePlatform(platform);
		if (owner === undefined || (gpu_type !== null && !isString(gpu_type))) return null;
		if (!isHours(hours) || !isCount(seconds) || !isCount(runs)) return null;
		return { platform: owner, gpu_type, gpu_hours: hours, gpu_seconds: seconds, attempts: runs };
	});
	const cpuRows = parseArray(cpu_breakdown, (row) => {
		if (!isRecord(row)) return null;
		const { platform, cpu_hours: hours, cpu_seconds: seconds, attempts: runs } = row;
		const owner = parsePlatform(platform);
		if (owner === undefined || !isHours(hours) || !isCount(seconds) || !isCount(runs)) return null;
		return { platform: owner, cpu_hours: hours, cpu_seconds: seconds, attempts: runs };
	});
	if (!left || !cpuLeft || !rows || !cpuRows) return null;
	return {
		gpu_hours,
		gpu_seconds,
		attempts,
		uncounted: left,
		breakdown: rows,
		cpu_hours,
		cpu_seconds,
		cpu_attempts,
		cpu_uncounted: cpuLeft,
		cpu_breakdown: cpuRows
	};
}

function parseProject(value: unknown): OwnUsage['projects'][number] | null {
	if (!isRecord(value)) return null;
	const { id, name, role, own, total } = value;
	if (!isString(id) || !isString(name) || !isString(role)) return null;
	const ownFigures = parseFigures(own);
	const totalFigures = parseFigures(total);
	if (!ownFigures || !totalFigures) return null;
	return { id, name, role, own: ownFigures, total: totalFigures };
}

/**
 * Reads every field the Usage page uses and returns a fresh object, or null when one is missing
 * or has the wrong type. Extra fields are left out so the API can grow without breaking this
 * Console.
 */
export function parseOwnUsage(value: unknown): OwnUsage | null {
	if (!isRecord(value)) return null;
	const { from, to, own: ownAnswer, elsewhere: elsewhereAnswer, projects } = value;
	if (!isString(from) || !isString(to)) return null;
	const own = parseFigures(ownAnswer);
	const elsewhere = parseFigures(elsewhereAnswer);
	const rows = parseArray(projects, parseProject);
	if (!own || !elsewhere || !rows) return null;
	return { from, to, own, elsewhere, projects: rows };
}

/**
 * Reads `GET /api/usage` for a range, with a time limit, and rejects an answer missing a field
 * the page uses. Non-answer failures (signed out, forbidden, 5xx) keep their own errors.
 */
export async function readOwnUsage(
	fetch: typeof globalThis.fetch = globalThis.fetch,
	timeoutMs: number = USAGE_TIMEOUT_MS,
	query = ''
): Promise<OwnUsage> {
	let value: unknown;
	try {
		value = await get<unknown>(`/api/usage${query}`, fetch, timeoutMs);
	} catch (failure) {
		if (failure instanceof RequestTimeoutError) {
			throw new UsageAnswerError('timeout', m.usage_load_timeout());
		}
		if (failure instanceof MalformedResponseError) {
			throw new UsageAnswerError('malformed', m.usage_load_malformed());
		}
		throw failure;
	}
	const usage = parseOwnUsage(value);
	if (!usage) throw new UsageAnswerError('malformed', m.usage_load_malformed());
	return usage;
}
