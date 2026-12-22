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
	controller: 'a platform on this controller',
	role: 'the member role',
	provider: 'provider approval',
	platform: 'a platform grant',
	account: 'a Slurm account'
};

/**
 * The status of a Project: its state (a StateMark's, marked only when it needs a look), a short
 * text that fits a cell, and what it needs in a sentence (a cell's hint).
 */
export function status(e: Eligibility): {
	state: 'preempting' | 'idle';
	text: string;
	needs?: string;
} {
	if (!e.known) return { state: 'idle', text: 'Not reported' };
	if (e.eligible) return { state: 'idle', text: 'Ready to run' };
	const needs = e.reasons.map((r) => NEED[r] ?? 'a requirement');
	return {
		state: 'preempting',
		text: 'Not ready to run',
		needs: needs.length ? `Needs ${list(needs)}` : undefined
	};
}
