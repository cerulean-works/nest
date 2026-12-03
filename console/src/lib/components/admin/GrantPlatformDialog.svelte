<script lang="ts">
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
	import type { Platform } from '#lib/types.ts';
	import { adminChange } from './admin.ts';

	interface Props {
		open: boolean;
		projectId: string;
		projectName: string;
		/** Platforms that could be granted: enabled, and not granted yet. */
		choices: Platform[];
	}

	let { open = $bindable(), projectId, projectName, choices }: Props = $props();

	let platform = $state('');
	$effect(() => {
		if (open) platform = choices[0]?.slug ?? '';
	});
	const chosen = $derived(choices.find((p) => p.slug === platform));
</script>

<ActionDialog
	bind:open
	title="Grant a Platform"
	description="Lets {projectName}’s members run work on this HPC system. They still need a Slurm account on it to be charged to."
	submit="Grant Platform"
	ready={!!platform.trim()}
	reason="Grant {chosen?.display_name ?? (platform.trim() || 'a Platform')} to {projectName}"
	run={(reason) =>
		adminChange(
			`/api/admin/projects/${projectId}/platforms/grant`,
			{ platform: platform.trim(), reason },
			`Granted ${chosen?.display_name ?? platform.trim()}.`
		)}
>
	<div class="grid gap-1.5">
		<Label for="grant-platform">Platform</Label>
		{#if choices.length}
			<select
				id="grant-platform"
				bind:value={platform}
				class="h-8 rounded-md border border-input bg-transparent px-2 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
			>
				{#each choices as p (p.id)}
					<option value={p.slug}>{p.display_name} ({p.slug})</option>
				{/each}
			</select>
		{:else}
			<Input
				id="grant-platform"
				bind:value={platform}
				autocomplete="off"
				placeholder="e.g. nano4"
			/>
			<p class="text-xs text-muted-foreground">
				This Nest didn’t list its Platforms, so type the Platform’s short name (its slug).
			</p>
		{/if}
	</div>
</ActionDialog>
