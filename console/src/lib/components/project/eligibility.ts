import { list } from '#lib/components/admin/admin.ts';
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

/** What a missing requirement is called, in a short "Needs ..." status. */
export const NEED: Record<string, string> = {
	controller: 'a Platform on this Controller',
	role: 'the Member role',
	provider: 'Provider approval',
	platform: 'a Platform grant',
	account: 'a Slurm account'
};

/** The status line of a Project: its state (a StateMark's) and words. */
export function status(e: Eligibility): {
	state: 'finished' | 'preempting' | 'idle';
	text: string;
} {
	if (!e.known) return { state: 'idle', text: 'Not reported' };
	if (e.eligible) return { state: 'finished', text: 'Can run here' };
	const needs = e.reasons.map((r) => NEED[r] ?? 'a requirement');
	return { state: 'preempting', text: needs.length ? `Needs ${list(needs)}` : 'Can’t run yet' };
}
