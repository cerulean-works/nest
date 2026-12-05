import type { ProviderApproval, ProviderPolicy } from '#lib/types.ts';

/**
 * Why an approval recorded for `provider` doesn't decide admission on this Controller, in plain
 * words, or null when it does. The old Console's rules: only with `database` as the source, and
 * only for the Provider this Controller checks.
 */
export function policyWhy(policy: ProviderPolicy, provider: string): string | null {
	if (policy.source === 'unknown')
		return 'This Controller didn’t say how it decides approvals, so treat a recorded approval as not in effect.';
	if (!policy.provider || provider !== policy.provider)
		return `This Controller checks ${policy.provider ? `“${policy.provider}”` : 'no Provider'}, not “${provider || '…'}”.`;
	if (policy.source === 'environment' || !policy.approvals_effective)
		return 'This Controller takes its approved Projects from its own configuration (an allow-list the operator sets), not from approvals recorded here. Ask the operator to add the Project there.';
	return null;
}

/** What this Controller makes of each source, for the policy line. */
export function policyLine(policy: ProviderPolicy): string {
	if (policy.source === 'database')
		return `Approvals recorded here decide which Projects may run on ${policy.provider ? `“${policy.provider}”` : 'this Controller'}.`;
	if (policy.source === 'environment')
		return 'This Controller’s own configuration decides which Projects are approved. Approvals recorded here do nothing until the operator switches to database mode; revocations recorded here still stop new work.';
	return 'This Controller didn’t report how it decides approvals.';
}

/** An approval's effect here, in words. */
export function effectOf(a: ProviderApproval, policy: ProviderPolicy): string {
	const checked = !!policy.provider && a.provider === policy.provider;
	if (a.status === 'approved')
		return checked && policy.source === 'database' && policy.approvals_effective
			? 'In effect'
			: 'Recorded only, not in effect here';
	if (a.status === 'revoked')
		return checked && policy.source !== 'unknown'
			? 'In effect: new work is refused'
			: 'Recorded only';
	return 'Recorded';
}
