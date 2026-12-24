/**
 * Several email invitations at once: the addresses typed or pasted, and what the server did
 * with each. The server splits, checks and de-duplicates again; this only lets the page count
 * and show them first.
 */
import { m } from './paraglide/messages.js';
import type { InviteOutcome } from './types.ts';

/** Most addresses one batch takes (the server's `MAX_BATCH`). */
export const MAX_BATCH = 50;

const SEPARATORS = /[\s,;]+/;

/** The comparison form of an address: trimmed and lowercased, as the server compares them. */
export const normalize = (address: string) => address.trim().toLowerCase();

/** The addresses in `text`, separated by commas, semicolons, spaces or line breaks. */
export function splitAddresses(text: string): string[] {
	return text.split(SEPARATORS).filter((part) => part.length > 0);
}

/** `lists` joined in order, each address once (compared as `normalize` does). */
export function mergeAddresses(...lists: string[][]): string[] {
	const seen = new Set<string>();
	const merged: string[] = [];
	for (const address of lists.flat()) {
		const key = normalize(address);
		if (!key || seen.has(key)) continue;
		seen.add(key);
		merged.push(address.trim());
	}
	return merged;
}

/** The outcomes worth fixing and sending again: kept in the field for that. */
export const RETRY: ReadonlySet<InviteOutcome['status']> = new Set(['invalid', 'rate_limited']);

/** What each outcome means, said plainly, in the page's language. */
export const OUTCOME: Record<InviteOutcome['status'], string> = {
	get created() {
		return m.invite_outcome_created();
	},
	get already_invited() {
		return m.invite_outcome_already_invited();
	},
	get already_member() {
		return m.invite_outcome_already_member();
	},
	get invalid() {
		return m.invite_outcome_invalid();
	},
	get rate_limited() {
		return m.invite_outcome_rate_limited();
	}
};

/** One sentence for a batch's outcome, for the notice at the foot of the window. */
export function summarize(results: InviteOutcome[]): string {
	const created = results.filter((r) => r.status === 'created');
	const skipped = results.length - created.length;
	const emailed = created.filter((r) => r.emailed).length;
	const count = created.length;
	let lead: string;
	// One address, invited: said as the single invitation always was.
	if (results.length === 1 && count === 1) return emailed ? m.invite_sent() : m.invite_created();
	if (!count) lead = m.invite_batch_none();
	else if (emailed === count)
		lead = count === 1 ? m.invite_batch_sent_one() : m.invite_batch_sent_other({ count });
	else lead = count === 1 ? m.invite_batch_created_one() : m.invite_batch_created_other({ count });
	return skipped ? m.invite_batch_skipped({ lead, count: skipped }) : lead;
}

/** The addresses to keep in the field after a batch: the ones worth fixing or retrying. */
export const toRetry = (results: InviteOutcome[]) =>
	results.filter((r) => RETRY.has(r.status)).map((r) => r.email);
