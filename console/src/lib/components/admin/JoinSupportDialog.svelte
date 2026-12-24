<script lang="ts">
	import { Checkbox, Input, Label, Select } from '@cerulean-works/ui';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { title } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { SUPPORT_DEFAULT_HOURS, SUPPORT_MAX_HOURS, supportLabel } from '#lib/projects.ts';
	import { adminChange } from './admin.ts';

	interface Props {
		open: boolean;
		projectId: string;
		projectName: string;
	}

	let { open = $bindable(), projectId, projectName }: Props = $props();

	const ROLES = [
		{ value: 'viewer', label: m.admin_support_role_viewer() },
		{ value: 'member', label: m.admin_support_role_member() },
		{ value: 'admin', label: m.admin_support_role_admin() }
	];
	const ROLE_NAMES: Record<string, () => string> = {
		viewer: m.role_viewer,
		member: m.role_member,
		admin: m.role_admin
	};
	/** A role's name, in the page's language. */
	const roleName = (r: string) => (Object.hasOwn(ROLE_NAMES, r) ? ROLE_NAMES[r]() : title(r));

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
		role === 'admin'
			? m.admin_support_elevated_admin({ project: projectName })
			: m.admin_support_elevated_member({ project: projectName })
	);
	const validHours = $derived(Number.isInteger(hours) && hours >= 1 && hours <= SUPPORT_MAX_HOURS);
</script>

<ActionDialog
	bind:open
	title={m.admin_support_title({ project: projectName })}
	description={m.admin_support_description()}
	submit={m.admin_project_join_support()}
	ready={validHours && (role === 'viewer' || elevated)}
	reason=""
	run={(reason) =>
		adminChange<{ membership: { support_expires_at: string } }>(
			`/api/admin/projects/${projectId}/support`,
			{ reason, role, expires_in_hours: hours, elevated: role !== 'viewer' && elevated },
			(r) =>
				`${m.admin_support_joined({ role: roleName(role) })} ${supportLabel(r.membership.support_expires_at) ?? ''}`.trim()
		)}
>
	<div class="grid gap-3">
		<div class="grid gap-1.5">
			<Label for="support-role">{m.common_role()}</Label>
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
			<Label for="support-hours">{m.admin_support_hours()}</Label>
			<Input
				id="support-hours"
				type="number"
				min="1"
				max={SUPPORT_MAX_HOURS}
				step="1"
				bind:value={hours}
			/>
			<p class="text-small text-muted-foreground">
				{m.admin_support_hours_hint({
					default: String(SUPPORT_DEFAULT_HOURS),
					max: String(SUPPORT_MAX_HOURS)
				})}
			</p>
		</div>
	</div>
</ActionDialog>
