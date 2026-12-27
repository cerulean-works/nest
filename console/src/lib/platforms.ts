import type { StateTone } from '@cerulean-works/ui';
import { formatLocale } from './i18n.ts';
import { title } from './messages.ts';
import { m } from './paraglide/messages.js';
import type { InterconnectResult, Platform } from './types.ts';

/** A whole number in the page's language. */
export function countText(value: number): string {
	return new Intl.NumberFormat(formatLocale()).format(value);
}

/** A disk percentage in the page's language: `84` reads as "84%". */
export function percentText(value: number): string {
	return new Intl.NumberFormat(formatLocale(), {
		style: 'percent',
		maximumFractionDigits: 1
	}).format(value / 100);
}

/** A Platform's status as its state mark reads. */
export function platformStatus(status: string): { tone: StateTone; label: string } {
	if (status === 'active') return { tone: 'finished', label: m.platforms_status_active() };
	if (status === 'disabled') return { tone: 'idle', label: m.platforms_status_disabled() };
	return { tone: 'idle', label: title(status) };
}

/** Where the Platform's record comes from: the operator's store, or the environment. */
export function platformSource(source: string): string {
	if (source === 'operator') return m.platforms_source_operator();
	if (source === 'env') return m.platforms_source_env();
	return title(source);
}

/** A Platform's GPU capability in words; an older server that doesn't report it gets none. */
export function gpuLabel(gpu: Platform['gpu']): string {
	if (gpu === 'none') return m.platform_cpu_only();
	if (gpu === 'available') return m.platforms_gpu_available();
	return '';
}

/** A disk check level's state mark colour. */
export function diskTone(level: string): StateTone {
	if (level === 'ok') return 'finished';
	if (level === 'high') return 'preempting';
	if (level === 'critical') return 'failed';
	return 'idle';
}

/** A disk check level in words; a level this Console doesn't know shows as the server sent it. */
export function diskLabel(level: string): string {
	if (level === 'ok') return m.platforms_disk_ok();
	if (level === 'high') return m.platforms_disk_high();
	if (level === 'critical') return m.platforms_disk_critical();
	if (level === 'unknown') return m.state_unknown();
	return title(level);
}

/** What a disk check level means, for its hint; none for a level this Console doesn't know. */
export function diskHint(level: string): string | null {
	if (level === 'ok') return m.platforms_disk_ok_hint();
	if (level === 'high') return m.platforms_disk_high_hint();
	if (level === 'critical') return m.platforms_disk_critical_hint();
	if (level === 'unknown') return m.platforms_disk_unknown_hint();
	return null;
}

/** The interconnect preflight statuses, in the order their counts are listed. */
export const INTERCONNECT_STATUSES = [
	'PASS',
	'WARN',
	'UNSUPPORTED',
	'INCONCLUSIVE',
	'SKIPPED'
] as const;

const INTERCONNECT_TONES: Record<string, StateTone> = {
	PASS: 'finished',
	WARN: 'preempting',
	UNSUPPORTED: 'failed',
	INCONCLUSIVE: 'preempting',
	SKIPPED: 'idle'
};

const INTERCONNECT_HINTS: Record<string, () => string> = {
	PASS: m.platforms_status_pass_hint,
	WARN: m.platforms_status_warn_hint,
	UNSUPPORTED: m.platforms_status_unsupported_hint,
	INCONCLUSIVE: m.platforms_status_inconclusive_hint,
	SKIPPED: m.platforms_status_skipped_hint
};

/** An interconnect preflight status's state mark colour; an unknown status is never alarming. */
export function interconnectTone(status: string): StateTone {
	return Object.hasOwn(INTERCONNECT_TONES, status) ? INTERCONNECT_TONES[status] : 'idle';
}

/** A protocol status as the server names it (`PASS`, `WARN`, …); an unknown one is titled. */
export function interconnectLabel(status: string): string {
	if (Object.hasOwn(INTERCONNECT_TONES, status)) return status;
	return status ? title(status) : m.state_unknown();
}

/** What an interconnect preflight status means, for its hint; none when unknown. */
export function interconnectHint(status: string): string | null {
	return Object.hasOwn(INTERCONNECT_HINTS, status) ? INTERCONNECT_HINTS[status]() : null;
}

export interface StatusCount {
	/** The status as the server sent it. */
	status: string;
	count: number;
	tone: StateTone;
}

/** Counts by status over the returned results, known statuses first in protocol order. */
export function summarizeInterconnect(results: readonly InterconnectResult[]): StatusCount[] {
	const counts = new Map<string, number>();
	for (const result of results) counts.set(result.status, (counts.get(result.status) ?? 0) + 1);
	const known = INTERCONNECT_STATUSES.filter((status) => counts.has(status));
	const others = [...counts.keys()].filter(
		(status) => !(INTERCONNECT_STATUSES as readonly string[]).includes(status)
	);
	return [...known, ...others].map((status) => ({
		status,
		count: counts.get(status) ?? 0,
		tone: interconnectTone(status)
	}));
}

/** The most recently recorded result, or null when there are none. */
export function latestInterconnect(
	results: readonly InterconnectResult[]
): InterconnectResult | null {
	let latest: InterconnectResult | null = null;
	let latestAt = Number.NEGATIVE_INFINITY;
	for (const result of results) {
		const at = Date.parse(result.recorded_at);
		if (latest === null || (Number.isFinite(at) && at > latestAt)) {
			latest = result;
			if (Number.isFinite(at)) latestAt = at;
		}
	}
	return latest;
}

/** Results oldest first, for reading a timeline left to right whatever order they came in. */
export function chronologicalInterconnect(
	results: readonly InterconnectResult[]
): InterconnectResult[] {
	const entries = results.map((result, index) => ({
		result,
		index,
		at: Date.parse(result.recorded_at)
	}));
	const known = entries
		.filter((entry) => Number.isFinite(entry.at))
		.sort((a, b) => a.at - b.at || a.index - b.index);
	const unknown = entries.filter((entry) => !Number.isFinite(entry.at));
	return [...known, ...unknown].map((entry) => entry.result);
}
