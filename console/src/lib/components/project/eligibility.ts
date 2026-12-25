import { list } from '#lib/components/admin/admin.ts';
import { m } from '#lib/paraglide/messages.js';
import type { Connect } from '#lib/types.ts';

export interface Eligibility {
	/** Whether this server reports where Projects may run. */
	known: boolean;
	eligible: boolean;
	reasons: string[];
}

/** A Project's eligibility to run on this Controller, from `GET /api/connect`. */
export function eligibility(connect: Connect | null, id: string): Eligibility {
	const report = connect?.eligibility;
	if (!report?.evaluated) return { known: false, eligible: false, reasons: [] };
	const found = report.projects.find((p) => p.id === id);
	if (!found) return { known: true, eligible: false, reasons: ['controller'] };
	return { known: true, eligible: !!found.eligible, reasons: found.reasons ?? [] };
}

/** What a missing requirement is called, in a short "Needs ..." status, in the page's language. */
export const NEED: Record<string, string> = {
	get controller() {
		return m.proj_need_controller();
	},
	get role() {
		return m.proj_need_role();
	},
	get provider() {
		return m.proj_need_provider();
	},
	get platform() {
		return m.proj_need_platform();
	},
	get account() {
		return m.proj_need_account();
	}
};

/** A missing requirement's short name; one this Console doesn't know is named generically. */
export const need = (reason: string): string =>
	Object.hasOwn(NEED, reason) ? NEED[reason] : m.proj_need_other();

/** The status line of a Project: its state (a StateMark's) and words. */
export function status(e: Eligibility): {
	state: 'finished' | 'preempting' | 'idle';
	text: string;
} {
	if (!e.known) return { state: 'idle', text: m.proj_status_not_reported() };
	if (e.eligible) return { state: 'finished', text: m.proj_status_can_run() };
	const needs = e.reasons.map(need);
	return {
		state: 'preempting',
		text: needs.length ? m.adminu_needs({ list: list(needs) }) : m.proj_status_cant_run()
	};
}
