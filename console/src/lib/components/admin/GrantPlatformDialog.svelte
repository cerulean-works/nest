<script lang="ts">
	import { Input, Label, Select } from '@cerulean-works/ui';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { platformName } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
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
	title={m.admin_grant_title()}
	description={m.admin_grant_description({ project: projectName })}
	submit={m.admin_grant_submit()}
	ready={!!platform.trim()}
	reason={m.admin_grant_reason({
		platform: chosen?.display_name ?? (platform.trim() || m.admin_grant_a_platform()),
		project: projectName
	})}
	run={(reason) =>
		adminChange(
			`/api/admin/projects/${projectId}/platforms/grant`,
			{ platform: platform.trim(), reason },
			m.admin_grant_done({ platform: chosen?.display_name ?? platform.trim() })
		)}
>
	<div class="grid gap-1.5">
		<Label for="grant-platform">{m.nav_platform()}</Label>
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
				placeholder={m.admin_grant_placeholder()}
			/>
			<p class="text-small text-muted-foreground">
				{m.admin_grant_no_list()}
			</p>
		{/if}
	</div>
</ActionDialog>
