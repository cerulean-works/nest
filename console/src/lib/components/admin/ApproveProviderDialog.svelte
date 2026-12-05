<script lang="ts">
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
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
		<p class="text-xs text-muted-foreground">
			{policy.provider
				? `This Controller checks “${policy.provider}”.`
				: 'This Controller didn’t say which Provider it checks.'}
		</p>
	</div>
	{#if why}
		<div
			class="rounded-md border border-state-preempting/40 bg-state-preempting/10 px-3 py-2 text-[13px]"
			role="note"
		>
			<p class="font-medium">This won’t let the Project run work here yet.</p>
			<p class="mt-0.5 text-muted-foreground">{why}</p>
		</div>
	{/if}
</ActionDialog>
