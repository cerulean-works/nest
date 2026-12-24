<script lang="ts">
	import { Input, Label, StateMark } from '@cerulean-works/ui';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import type { ProviderPolicy } from '#lib/types.ts';
	import { adminChange } from './admin.ts';
	import { policyWhy } from './provider.ts';

	interface Props {
		open: boolean;
		projectId: string;
		projectName: string;
		policy: ProviderPolicy;
	}

	let { open = $bindable(), projectId, projectName, policy }: Props = $props();

	let provider = $state('');
	$effect(() => {
		if (open) provider = policy.provider ?? '';
	});
	/** Why recording it here won't let the Project run, or null when it will. */
	const why = $derived(policyWhy(policy, provider.trim()));
</script>

<ActionDialog
	bind:open
	title={m.admin_approve_title()}
	description={m.admin_approve_description({ project: projectName })}
	submit={why ? m.admin_approve_anyway() : m.common_approve()}
	ready={!!provider.trim()}
	reason={m.admin_approve_reason({
		project: projectName,
		provider: provider.trim() || m.admin_approve_the_provider()
	})}
	run={(reason) =>
		adminChange(
			'/api/admin/provider-approvals/approve',
			{ provider: provider.trim(), project_id: projectId, reason },
			why ? m.admin_approve_done_recorded() : m.admin_approve_done()
		)}
>
	<div class="grid gap-1.5">
		<Label for="approve-provider">{m.common_provider()}</Label>
		<Input
			id="approve-provider"
			bind:value={provider}
			class="font-mono"
			autocomplete="off"
			spellcheck="false"
			placeholder={m.admin_approve_placeholder()}
		/>
		<p class="text-small text-muted-foreground">
			{policy.provider
				? m.admin_approve_checks({ provider: policy.provider })
				: m.admin_approve_checks_unknown()}
		</p>
	</div>
	{#if why}
		<div class="grid gap-1 text-body" role="note">
			<!-- Wraps on a phone: a warning about compute is never cut short. -->
			<StateMark
				state="preempting"
				label={m.admin_approve_not_yet()}
				class="whitespace-normal [&>span:last-child]:whitespace-normal"
			/>
			<p class="text-muted-foreground">{why}</p>
		</div>
	{/if}
</ActionDialog>
