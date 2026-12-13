<script lang="ts">
	import { Input, Label, StateMark } from '@cerulean-works/ui';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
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
	title="Approve the Provider"
	description="Records the operator’s sign-off that {projectName} may use this Controller’s HPC provider."
	submit={why ? 'Record approval anyway' : 'Approve'}
	ready={!!provider.trim()}
	reason="Approve {projectName} for {provider.trim() || 'the Provider'}"
	run={(reason) =>
		adminChange(
			'/api/admin/provider-approvals/approve',
			{ provider: provider.trim(), project_id: projectId, reason },
			why ? 'Approval recorded. It doesn’t change what can run here yet.' : 'Provider approved.'
		)}
>
	<div class="grid gap-1.5">
		<Label for="approve-provider">Provider</Label>
		<Input
			id="approve-provider"
			bind:value={provider}
			class="font-mono"
			autocomplete="off"
			spellcheck="false"
			placeholder="e.g. nchc"
		/>
		<p class="text-small text-muted-foreground">
			{policy.provider
				? `This Controller checks “${policy.provider}”.`
				: 'This Controller didn’t say which Provider it checks.'}
		</p>
	</div>
	{#if why}
		<div class="grid gap-1 text-body" role="note">
			<!-- Wraps on a phone: a warning about compute is never cut short. -->
			<StateMark
				state="preempting"
				label="This won’t let the Project run work here yet."
				class="whitespace-normal [&>span:last-child]:whitespace-normal"
			/>
			<p class="text-muted-foreground">{why}</p>
		</div>
	{/if}
</ActionDialog>
