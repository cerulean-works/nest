/**
 * The personal usage page's *Export CSV*: the successful `/api/usage` answer already on screen,
 * written in the browser. It makes no request and holds only the caller's own figures; a
 * Project's total in that answer is never read here.
 */

import type { Figures, OwnUsage, Uncounted } from '#lib/usage.ts';

/** The columns of the personal export, in order. */
export const OWN_USAGE_CSV_COLUMNS = [
	'from',
	'to',
	'row_kind',
	'breakdown_by',
	'project_id',
	'project',
	'platform',
	'gpu_type',
	'gpu_hours',
	'gpu_seconds',
	'attempts',
	'uncounted_running',
	'uncounted_pending',
	'uncounted_unavailable',
	'uncounted_incomplete',
	'cpu_hours',
	'cpu_seconds',
	'cpu_attempts',
	'cpu_uncounted_running',
	'cpu_uncounted_pending',
	'cpu_uncounted_unavailable',
	'cpu_uncounted_incomplete'
] as const;

/**
 * How a row relates to the others. The one `total` row holds the caller's whole own usage for
 * the interval; `breakdown` rows split it and never add to the `total` row itself.
 */
export type OwnUsageCsvRowKind = 'total' | 'breakdown';

/** What a `breakdown` row splits: one of the answer's own-figure breakdowns. */
export type OwnUsageCsvBreakdownBy = 'platform_gpu_type' | 'platform' | 'project' | 'left_projects';

type Cell = string | number | null | undefined;

interface Row {
	kind: OwnUsageCsvRowKind;
	by: OwnUsageCsvBreakdownBy | null;
	projectId?: string;
	project?: string;
	platform?: string | null;
	gpuType?: string | null;
	figures?: Figures;
	gpuHours?: number;
	gpuSeconds?: number;
	attempts?: number;
	cpuHours?: number;
	cpuSeconds?: number;
	cpuAttempts?: number;
}

// Characters a spreadsheet may read as the start of a formula, ASCII and full-width or small
// forms, after any leading whitespace or invisible formatting: the same set as the server's CSV
// exports.
const FORMULA = new Set([
	'=',
	'+',
	'-',
	'@',
	'\uff1d',
	'\uff0b',
	'\uff0d',
	'\uff20',
	'\ufe66',
	'\ufe62',
	'\ufe63',
	'\ufe6b',
	'\u2212'
]);

/** A text cell: control characters removed, and a cell a spreadsheet could read as a formula quoted with `'`. */
function textCell(value: string): string {
	const chars = Array.from(value);
	const text = chars.filter((ch) => !/\p{Cc}/u.test(ch)).join('');
	const lead = Array.from(text).find((ch) => !/\s/u.test(ch) && !/\p{Cf}/u.test(ch));
	const first = chars[0];
	if (
		(lead !== undefined && FORMULA.has(lead)) ||
		first === '\t' ||
		first === '\r' ||
		first === '\n'
	) {
		return "'" + text;
	}
	return text;
}

/** One cell: numbers as numbers (a measured zero is `0`), and absent values as an empty cell. */
function cell(value: Cell): string {
	if (value === null || value === undefined) return '';
	if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '';
	return textCell(value);
}

/** RFC 4180 quoting: only cells with a comma, a quote or a line break are quoted. */
function quoted(value: string): string {
	return /[",\r\n]/.test(value) ? `"${value.replaceAll('"', '""')}"` : value;
}

function uncountedCells(uncounted: Uncounted | undefined): Cell[] {
	if (!uncounted) return ['', '', '', ''];
	return [uncounted.running, uncounted.pending, uncounted.unavailable, uncounted.incomplete];
}

function rowCells(usage: OwnUsage, row: Row): Cell[] {
	const figures = row.figures;
	return [
		usage.from,
		usage.to,
		row.kind,
		row.by,
		row.projectId,
		row.project,
		row.platform,
		row.gpuType,
		figures ? figures.gpu_hours : row.gpuHours,
		figures ? figures.gpu_seconds : row.gpuSeconds,
		figures ? figures.attempts : row.attempts,
		...uncountedCells(figures?.uncounted),
		figures ? figures.cpu_hours : row.cpuHours,
		figures ? figures.cpu_seconds : row.cpuSeconds,
		figures ? figures.cpu_attempts : row.cpuAttempts,
		...uncountedCells(figures?.cpu_uncounted)
	];
}

/** Whether the caller's usage in Projects they have left has anything to report. */
function hasFigures(figures: Figures): boolean {
	const { uncounted, cpu_uncounted } = figures;
	const left = uncounted.running + uncounted.pending + uncounted.unavailable + uncounted.incomplete;
	const cpuLeft =
		cpu_uncounted.running +
		cpu_uncounted.pending +
		cpu_uncounted.unavailable +
		cpu_uncounted.incomplete;
	return (
		figures.gpu_hours > 0 ||
		figures.gpu_seconds > 0 ||
		figures.attempts > 0 ||
		figures.cpu_hours > 0 ||
		figures.cpu_seconds > 0 ||
		figures.cpu_attempts > 0 ||
		uncounted.total > 0 ||
		left > 0 ||
		cpu_uncounted.total > 0 ||
		cpuLeft > 0
	);
}

/**
 * The CSV of a successful own-usage answer: one `total` row, then the GPU breakdown by Platform
 * and GPU type, the CPU breakdown by Platform, each current Project's own figures, and the
 * caller's own figures in Projects they no longer belong to when there are any. Every row
 * carries the answer's UTC `from` and `to`. Columns that do not apply to a row are empty, not 0.
 */
export function ownUsageCsv(usage: OwnUsage): string {
	const rows: Row[] = [
		{ kind: 'total', by: null, figures: usage.own },
		...usage.own.breakdown.map((row): Row => ({
			kind: 'breakdown',
			by: 'platform_gpu_type',
			platform: row.platform?.slug ?? null,
			gpuType: row.gpu_type,
			gpuHours: row.gpu_hours,
			gpuSeconds: row.gpu_seconds,
			attempts: row.attempts
		})),
		...usage.own.cpu_breakdown.map((row): Row => ({
			kind: 'breakdown',
			by: 'platform',
			platform: row.platform?.slug ?? null,
			cpuHours: row.cpu_hours,
			cpuSeconds: row.cpu_seconds,
			cpuAttempts: row.attempts
		})),
		...usage.projects.map((project): Row => ({
			kind: 'breakdown',
			by: 'project',
			projectId: project.id,
			project: project.name,
			figures: project.own
		})),
		...(hasFigures(usage.elsewhere)
			? [{ kind: 'breakdown', by: 'left_projects', figures: usage.elsewhere } satisfies Row]
			: [])
	];
	const lines = [Array.from(OWN_USAGE_CSV_COLUMNS), ...rows.map((row) => rowCells(usage, row))];
	return (
		lines.map((cells) => cells.map((value) => quoted(cell(value))).join(',')).join('\r\n') + '\r\n'
	);
}

/** The UTC day (`YYYY-MM-DD`) of an instant, for the filename. */
function utcDay(value: string): string {
	const parsed = Date.parse(value);
	if (!Number.isNaN(parsed)) return new Date(parsed).toISOString().slice(0, 10);
	return /^\d{4}-\d{2}-\d{2}/.test(value) ? value.slice(0, 10) : 'unknown';
}

/** `nest-usage-own-<first UTC day>-<last UTC day>.csv`, as the server names its CSV exports. */
export function ownUsageCsvFilename(usage: Pick<OwnUsage, 'from' | 'to'>): string {
	return `nest-usage-own-${utcDay(usage.from)}-${utcDay(usage.to)}.csv`;
}

/** Hands the CSV to the browser as a download, without asking Nest for anything. */
export function downloadCsv(filename: string, text: string): void {
	const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }));
	const link = document.createElement('a');
	link.href = url;
	link.download = filename;
	link.rel = 'noopener';
	link.style.display = 'none';
	document.body.append(link);
	try {
		link.click();
	} finally {
		link.remove();
		// Revoked after the browser has had its turn with the link, so it starts the download.
		setTimeout(() => URL.revokeObjectURL(url), 0);
	}
}
