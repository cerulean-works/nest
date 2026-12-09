/**
 * Several email invitations at once: the addresses typed or pasted, the people picked from the
 * suggestions, and what the server did with each. The server splits, checks and de-duplicates
 * again; this only lets the page count and show them first.
 */
import type { InviteOutcome } from './types.ts';

/** Most addresses one batch takes (the server's `MAX_BATCH`). */
export const MAX_BATCH = 50;

/** Fewest characters before the page asks for suggestions (the server's minimum). */
export const MIN_SUGGEST = 3;

/** How long typing must pause before suggestions are asked for. */
export const SUGGEST_DELAY_MS = 250;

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

/**
 * The part of `text` being typed now: what follows the last separator. Suggestions are for it,
 * and choosing one replaces it.
 */
export function currentTerm(text: string): { before: string; term: string } {
	const match = /[\s,;]+(?=[^\s,;]*$)/.exec(text);
	if (!match) return { before: '', term: text };
	const cut = match.index + match[0].length;
	return { before: text.slice(0, cut), term: text.slice(cut) };
}

/** The outcomes worth fixing and sending again: kept in the field for that. */
export const RETRY: ReadonlySet<InviteOutcome['status']> = new Set(['invalid', 'rate_limited']);

/** What each outcome means, said plainly. */
export const OUTCOME: Record<InviteOutcome['status'], string> = {
	created: 'Invited',
	already_invited: 'Already has a pending invitation',
	already_member: 'Already a member',
	invalid: 'Not a valid email address',
	rate_limited: 'Not sent: too many invitations this hour'
};

/** One sentence for a batch's outcome, for the notice at the foot of the window. */
export function summarize(results: InviteOutcome[]): string {
	const created = results.filter((r) => r.status === 'created');
	const skipped = results.length - created.length;
	const emailed = created.filter((r) => r.emailed).length;
	const made = created.length === 1 ? '1 invitation' : `${created.length} invitations`;
	let lead: string;
	// One address, invited: said as the single invitation always was.
	if (results.length === 1 && created.length === 1)
		return emailed ? 'Invitation sent.' : 'Invitation created.';
	if (!created.length) lead = 'No invitations created.';
	else if (emailed === created.length) lead = `${made} sent.`;
	else lead = `${made} created.`;
	return skipped ? `${lead} ${skipped} not invited: see below.` : lead;
}

/** The addresses to keep in the field after a batch: the ones worth fixing or retrying. */
export const toRetry = (results: InviteOutcome[]) =>
	results.filter((r) => RETRY.has(r.status)).map((r) => r.email);
