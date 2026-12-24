import { m } from '#lib/paraglide/messages.js';
import type { ProviderApproval, ProviderPolicy } from '#lib/types.ts';

/**
 * Why an approval recorded for `provider` doesn't decide admission on this Controller, in plain
 * words, or null when it does. The old Console's rules: only with `database` as the source, and
 * only for the Provider this Controller checks.
 */
export function policyWhy(policy: ProviderPolicy, provider: string): string | null {
	if (policy.source === 'unknown') return m.admin_policy_unknown();
	if (!policy.provider || provider !== policy.provider)
		return policy.provider
			? m.admin_policy_checks_other({ checked: policy.provider, provider: provider || '…' })
			: m.admin_policy_checks_none({ provider: provider || '…' });
	if (policy.source === 'environment' || !policy.approvals_effective)
		return m.admin_policy_environment();
	return null;
}

/** What this Controller makes of each source, for the policy line. */
export function policyLine(policy: ProviderPolicy): string {
	if (policy.source === 'database')
		return policy.provider
			? m.admin_policy_line_database({ provider: policy.provider })
			: m.admin_policy_line_database_any();
	if (policy.source === 'environment') return m.admin_policy_line_environment();
	return m.admin_policy_line_unknown();
}

/** An approval's effect here, in words. */
export function effectOf(a: ProviderApproval, policy: ProviderPolicy): string {
	const checked = !!policy.provider && a.provider === policy.provider;
	if (a.status === 'approved')
		return checked && policy.source === 'database' && policy.approvals_effective
			? m.admin_effect_in_effect()
			: m.admin_effect_recorded_not_here();
	if (a.status === 'revoked')
		return checked && policy.source !== 'unknown'
			? m.admin_effect_refusing()
			: m.admin_effect_recorded_only();
	return m.admin_effect_recorded();
}
