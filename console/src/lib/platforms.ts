import type { StateTone } from '@cerulean-works/ui';
import { formatLocale } from './i18n.ts';
import { title } from './messages.ts';
import { m } from './paraglide/messages.js';
import type { Platform } from './types.ts';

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
