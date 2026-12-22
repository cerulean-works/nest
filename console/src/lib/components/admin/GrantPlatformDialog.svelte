<script lang="ts">
	import { Input, Label, Select } from '@cerulean-works/ui';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { platformName } from '#lib/messages.ts';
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
	const options = $derived(
		choices.map((p) => ({ value: p.slug, label: `${platformName(p)} (${p.slug})` }))
	);
</script>

<ActionDialog
	bind:open
	title="Grant a platform"
	description="Lets {projectName}’s members run work on this HPC system. They still need a Slurm account on it to be charged to."
	submit="Grant Platform"
	ready={!!platform.trim()}
	reason="Grant {chosen?.display_name ?? (platform.trim() || 'a platform')} to {projectName}"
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
			<Select.Root type="single" bind:value={platform} items={options}>
				<Select.Trigger id="grant-platform" class="w-full" />
				<Select.Content>
					{#each options as o (o.value)}<Select.Item value={o.value} label={o.label} />{/each}
				</Select.Content>
			</Select.Root>
		{:else}
			<Input
				id="grant-platform"
				bind:value={platform}
				autocomplete="off"
				placeholder="e.g. nano4"
			/>
			<p class="text-small text-muted-foreground">
				This Nest didn’t list its platforms, so type the platform’s short name (its slug).
			</p>
		{/if}
	</div>
</ActionDialog>
