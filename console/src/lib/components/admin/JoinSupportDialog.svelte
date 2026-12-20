<script lang="ts">
	import { Checkbox, Input, Label, Select } from '@cerulean-works/ui';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { title } from '#lib/messages.ts';
	import { SUPPORT_DEFAULT_HOURS, SUPPORT_MAX_HOURS, supportLabel } from '#lib/projects.ts';
	import { adminChange } from './admin.ts';

	interface Props {
		open: boolean;
		projectId: string;
		projectName: string;
	}

	let { open = $bindable(), projectId, projectName }: Props = $props();

	const ROLES = [
		{ value: 'viewer', label: 'Viewer (look only)' },
		{ value: 'member', label: 'Member (can run work)' },
		{ value: 'admin', label: 'Admin (can run work and manage members)' }
	];

	let role = $state('viewer');
	let hours = $state(SUPPORT_DEFAULT_HOURS);
	let elevated = $state(false);
	$effect(() => {
		if (open) {
			role = 'viewer';
			hours = SUPPORT_DEFAULT_HOURS;
			elevated = false;
		}
	});
	// Member and Admin run work on the Project's HPC allocation: a separate, explicit choice.
	$effect(() => {
		if (role === 'viewer') elevated = false;
	});
	const elevatedText = $derived(
		`I need the ${title(role)} role: it can run work charged to ${projectName}’s HPC allocation` +
			`${role === 'admin' ? ' and manage its members' : ''}. This choice is audited.`
	);
	const validHours = $derived(Number.isInteger(hours) && hours >= 1 && hours <= SUPPORT_MAX_HOURS);
</script>

<ActionDialog
	bind:open
	title="Join {projectName} as support"
	description="You become a member for a limited time, to help. The Owner and Admins are emailed, and the reason is kept in the Project’s Activity and the platform audit log. They can remove you at any time."
	submit="Join as support"
	ready={validHours && (role === 'viewer' || elevated)}
	reason=""
	run={(reason) =>
		adminChange<{ membership: { support_expires_at: string } }>(
			`/api/admin/projects/${projectId}/support`,
			{ reason, role, expires_in_hours: hours, elevated: role !== 'viewer' && elevated },
			(r) =>
				`Joined as ${title(role)}. ${supportLabel(r.membership.support_expires_at) ?? ''}`.trim()
		)}
>
	<div class="grid gap-3">
		<div class="grid gap-1.5">
			<Label for="support-role">Role</Label>
			<Select.Root type="single" bind:value={role} items={ROLES}>
				<Select.Trigger id="support-role" class="w-full" />
				<Select.Content>
					{#each ROLES as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
				</Select.Content>
			</Select.Root>
		</div>
		{#if role !== 'viewer'}
			<Label class="items-start" data-testid="support-elevated">
				<Checkbox bind:checked={elevated} class="mt-0.5" />
				<span>{elevatedText}</span>
			</Label>
		{/if}
		<div class="grid gap-1.5">
			<Label for="support-hours">Expires after (hours)</Label>
			<Input
				id="support-hours"
				type="number"
				min="1"
				max={SUPPORT_MAX_HOURS}
				step="1"
				bind:value={hours}
			/>
			<p class="text-small text-muted-foreground">
				{SUPPORT_DEFAULT_HOURS} hours by default, at most {SUPPORT_MAX_HOURS} (seven days). It is removed
				automatically when it expires, and you can leave sooner.
			</p>
		</div>
	</div>
</ActionDialog>
