<script lang="ts">
	import { get } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
	import { describe, REASONS } from '#lib/messages.ts';
	import type { DeletionBlocker, DeletionImpact, DirectoryUser } from '#lib/types.ts';
	import { adminChange, nameOf, revoked } from './admin.ts';

	interface Props {
		open: boolean;
		user: DirectoryUser;
	}

	let { open = $bindable(), user }: Props = $props();

	const name = $derived(nameOf(user));
	/** What the admin types to confirm: the address, which names one person, else the name. */
	const confirmText = $derived(user.email || user.display_name || user.id);

	let impact = $state<DeletionImpact | null>(null);
	let loadError = $state<string | null>(null);
	let typed = $state('');

	// Each opening reads the impact again, so the dialog never confirms against stale counts.
	let wasOpen = false;
	$effect(() => {
		if (open && !wasOpen) {
			impact = null;
			loadError = null;
			typed = '';
			const id = user.id;
			get<DeletionImpact>(`/api/admin/users/${id}/deletion-impact`).then(
				(r) => {
					if (id === user.id) impact = r;
				},
				(failure) => {
					if (!revoked(failure)) loadError = describe(failure);
				}
			);
		}
		wasOpen = open;
	});

	const BLOCKERS: Record<DeletionBlocker, string> = {
		self_deletion: REASONS.self_deletion,
		already_deleted: 'They are already deleted.',
		project_owner: REASONS.project_owner,
		last_project_admin: REASONS.last_project_admin,
		last_org_admin: REASONS.last_org_admin,
		last_platform_admin:
			'Nest needs at least one active platform administrator, and they are the last one.'
	};

	const blocked = $derived(!!impact && impact.blockers.length > 0);
	const confirmed = $derived(typed.trim().toLowerCase() === confirmText.toLowerCase());
	const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
</script>

<!-- Deletion is final and names its target: no suggested reason, and the admin types who. -->
<ActionDialog
	bind:open
	title={`Delete ${name}?`}
	description={`${name} will be signed out everywhere and can never sign in to this Nest again with the same account. Their history is kept.`}
	submit="Delete user"
	danger
	reason=""
	ready={!!impact && !blocked && confirmed}
	run={(reason) =>
		adminChange<{ changed: boolean }>(`/api/admin/users/${user.id}/delete`, { reason }, (r) =>
			r.changed ? `${name} was deleted.` : `${name} was already deleted.`
		)}
>
	{#if loadError}
		<p class="text-[13px] text-destructive" role="alert">{loadError}</p>
	{:else if !impact}
		<p class="text-[13px] text-muted-foreground" aria-live="polite">Checking what this affects…</p>
	{:else}
		{#if blocked}
			<div
				class="grid gap-1 rounded-md border border-destructive/40 p-3 text-[13px]"
				role="alert"
				data-testid="delete-blockers"
			>
				<p class="font-medium">Can’t delete yet</p>
				<ul class="list-disc space-y-0.5 pl-5">
					{#each impact.blockers as b (b)}
						<li>{BLOCKERS[b] ?? b}</li>
					{/each}
				</ul>
				{#if impact.owned_projects.length}
					<p class="text-muted-foreground">
						Owned: {impact.owned_projects.map((p) => p.name).join(', ')}
					</p>
				{/if}
				{#if impact.sole_admin_projects.length}
					<p class="text-muted-foreground">
						Only admin of: {impact.sole_admin_projects.map((p) => p.name).join(', ')}
					</p>
				{/if}
				{#if impact.sole_admin_organizations.length}
					<p class="text-muted-foreground">
						Only org admin of: {impact.sole_admin_organizations.map((o) => o.name).join(', ')}
					</p>
				{/if}
				{#if impact.owned_projects.length || impact.sole_admin_projects.length || impact.sole_admin_organizations.length}
					<p class="text-muted-foreground">Transfer each of these roles first, then delete.</p>
				{/if}
			</div>
		{/if}
		<div
			class="grid gap-2 rounded-md border border-divider p-3 text-[13px]"
			data-testid="delete-impact"
		>
			<p class="font-medium">What this changes now</p>
			<ul class="list-disc space-y-0.5 pl-5">
				<li>
					Every browser and CLI session is ended ({plural(
						impact.active_sessions,
						'active session'
					)}).
				</li>
				<li>They can’t sign in, refresh a session, or start new work.</li>
				<li>
					Their Projects, Organizations and any platform role stop granting anything ({plural(
						impact.project_memberships,
						'Project'
					)}, {plural(impact.organization_memberships, 'Organization')}).
				</li>
				<li>
					{#if impact.pending_invitations}
						Invitations they sent are revoked ({plural(
							impact.pending_invitations,
							'pending invitation or invite link',
							'pending invitations and invite links'
						)}).
					{:else}
						Invitations they sent are revoked (none is pending now).
					{/if}
				</li>
				<li>They no longer appear in the user directory or people pickers.</li>
			</ul>
			<p class="font-medium">What is kept</p>
			<ul class="list-disc space-y-0.5 pl-5 text-muted-foreground">
				<li>
					{#if impact.active_executions}
						Work already running: {plural(impact.active_executions, 'execution')} in flight
						{impact.active_executions === 1 ? 'keeps' : 'keep'} running; none is cancelled.
					{:else}
						Work already running: none is in flight now, and none would be cancelled.
					{/if}
				</li>
				<li>
					Their Projects, memberships, HPC bindings ({impact.hpc_bindings}), accounting and the
					audit log, for history.
				</li>
				<li>No Project is deleted or given a new Owner.</li>
			</ul>
			<p class="text-muted-foreground">
				Deletion is final: it can’t be undone, by you or anyone else.
			</p>
		</div>
		{#if !blocked}
			<div class="grid gap-1.5">
				<Label for="delete-confirm"
					>Type <span class="font-mono">{confirmText}</span> to confirm</Label
				>
				<Input id="delete-confirm" bind:value={typed} autocomplete="off" spellcheck={false} />
			</div>
		{/if}
	{/if}
</ActionDialog>
