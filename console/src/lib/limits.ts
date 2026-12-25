import { formatLocale } from './i18n.ts';
import { m } from './paraglide/messages.js';
import type { LimitCeiling, LimitName, LimitUsage, ProjectLimit, ProjectLimits } from './types.ts';

/**
 * Project usage limits (F02c), for the *Usage limits* page and the Platform ceilings page.
 * The server decides and enforces every limit at admission; this only shows what it answered.
 */

interface Limit {
	name: LimitName;
	label: string;
	gloss: string;
	perJob: boolean;
}

/** A limit whose label and gloss are read in the page's language each time they're shown. */
const limit = (
	name: LimitName,
	perJob: boolean,
	label: () => string,
	gloss: () => string
): Limit => ({
	name,
	perJob,
	get label() {
		return label();
	},
	get gloss() {
		return gloss();
	}
});

/** Each limit, said plainly, in the order the pages list them. */
export const LIMITS: Limit[] = [
	limit('gpu_per_request', true, m.limits_gpu_per_request, m.limits_gpu_per_request_gloss),
	limit('cpu_per_request', true, m.limits_cpu_per_request, m.limits_cpu_per_request_gloss),
	limit('nodes_per_request', true, m.limits_nodes_per_request, m.limits_nodes_per_request_gloss),
	limit('walltime_seconds', true, m.limits_walltime_seconds, m.limits_walltime_seconds_gloss),
	limit('gpu_per_project', false, m.limits_gpu_per_project, m.limits_gpu_per_project_gloss),
	limit('cpu_per_project', false, m.limits_cpu_per_project, m.limits_cpu_per_project_gloss),
	limit('active_per_project', false, m.limits_active_per_project, m.limits_active_per_project_gloss)
];

/** A count in the page's language's digits and separators. */
export const count = (value: number) => value.toLocaleString(formatLocale());

export const labelOfLimit = (name: string) => LIMITS.find((l) => l.name === name)?.label ?? name;

/** What a Project-wide limit counts in its current use, if it counts anything. */
const USAGE: Partial<Record<LimitName, keyof LimitUsage>> = {
	gpu_per_project: 'gpu',
	cpu_per_project: 'cpu',
	active_per_project: 'active'
};

export const usageOf = (name: LimitName, usage: LimitUsage | undefined): number | null =>
	USAGE[name] ? (usage?.[USAGE[name]] ?? 0) : null;

/** Wall time is set in minutes on the page and stored in seconds. */
export const isWalltime = (name: LimitName) => name === 'walltime_seconds';

/** A limit's value in words: wall time as hours and minutes, everything else as a count. */
export function formatLimit(name: LimitName, value: number | null | undefined): string {
	if (value === null || value === undefined) return '—';
	if (!isWalltime(name)) return count(value);
	const minutes = Math.ceil(value / 60);
	const h = Math.floor(minutes / 60);
	const min = minutes % 60;
	if (!h) return m.limits_minutes({ m: String(min) });
	return min
		? m.unit_hours_minutes({ h: String(h), m: String(min) })
		: m.limits_hours({ h: String(h) });
}

/** Where a value comes from, in words. */
export type Source = 'project' | 'platform_ceiling' | 'deployment';
export const SOURCES: Record<Source, () => string> = {
	project: m.limits_source_project,
	platform_ceiling: m.limits_source_ceiling,
	deployment: m.limits_source_deployment
};

export interface Effective {
	value: number;
	source: Source;
}

/** The Project's own value of `name` for one Platform (null: on every Platform). */
export const projectLimit = (view: ProjectLimits, platform: string | null, name: LimitName) =>
	view.limits.find((l) => l.platform_id === platform && l.limit === name) ?? null;

export const ceilingOf = (ceilings: LimitCeiling[], platform: string, name: LimitName) =>
	ceilings.find((c) => c.platform_id === platform && c.limit === name) ?? null;

/**
 * The limit admission applies, as the server computes it: the smallest of the values that bound
 * this scope, a tie naming the Project, then the ceiling, then the deployment.
 *
 * - With no Platform: the Project-wide value and the deployment's.
 * - On a Platform, a per-job limit: every value (Project-wide, this Platform's, its ceiling, the
 *   deployment's). A Project-wide count (GPUs in use, ...) on a Platform is that Platform's own
 *   value and its ceiling, counting only work on it; the Project-wide row bounds all of it.
 *
 * Null where nothing bounds it here: Slurm decides.
 */
export function effective(
	view: ProjectLimits,
	platform: string | null,
	name: LimitName
): Effective | null {
	const perJob = LIMITS.find((l) => l.name === name)?.perJob ?? false;
	const candidates: [number | null | undefined, Source][] = [];
	if (platform === null || perJob) {
		candidates.push([projectLimit(view, null, name)?.value, 'project']);
		candidates.push([view.deployment[name], 'deployment']);
	}
	if (platform !== null) {
		candidates.push([projectLimit(view, platform, name)?.value, 'project']);
		candidates.push([ceilingOf(view.ceilings, platform, name)?.value, 'platform_ceiling']);
	}
	const order: Source[] = ['project', 'platform_ceiling', 'deployment'];
	let best: Effective | null = null;
	for (const [value, source] of candidates) {
		if (value === null || value === undefined) continue;
		if (
			!best ||
			value < best.value ||
			(value === best.value && order.indexOf(source) < order.indexOf(best.source))
		)
			best = { value, source };
	}
	return best;
}

/**
 * The value typed in the edit dialog, as the server stores it, or the sentence saying why it
 * can't be: a whole number from 1 to the limit's maximum, and no more than the Platform's
 * ceiling (the server checks again and is the one that decides).
 */
export function parseLimit(
	name: LimitName,
	typed: string,
	max: number,
	ceiling: number | null
): { value: number } | { error: string } {
	const text = typed.trim();
	if (!/^\d+$/.test(text)) return { error: m.limits_error_whole() };
	const n = Number(text);
	const value = isWalltime(name) ? n * 60 : n;
	if (value < 1) return { error: m.limits_error_whole() };
	if (value > max)
		return {
			error: m.limits_error_max({ max: count(isWalltime(name) ? Math.floor(max / 60) : max) })
		};
	if (ceiling !== null && value > ceiling)
		return { error: m.limits_error_ceiling({ ceiling: formatLimit(name, ceiling) }) };
	return { value };
}

/** The value shown in the edit field for a stored value. */
export const typedOf = (name: LimitName, value: number | null | undefined) =>
	value === null || value === undefined
		? ''
		: String(isWalltime(name) ? Math.ceil(value / 60) : value);

export type { ProjectLimit };
