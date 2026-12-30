<script lang="ts">
	import { Input, Label } from '@cerulean-works/ui';
	import { get } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Rich from '#lib/components/Rich.svelte';
	import { describe, REASONS } from '#lib/messages.ts';
	import { Newest } from '#lib/newest.ts';
	import { m } from '#lib/paraglide/messages.js';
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

	// Each opening, and another user shown while it is open, reads the impact again, so the dialog
	// never confirms against stale counts. Only the newest read may change what it says.
	const id = $derived(user.id);
	const reads = new Newest();
	$effect(() => {
		if (!open) return;
		impact = null;
		loadError = null;
		typed = '';
		const current = reads.start();
		get<DeletionImpact>(`/api/admin/users/${id}/deletion-impact`).then(
			(r) => {
				if (current()) impact = r;
			},
			(failure) => {
				if (!revoked(failure) && current()) loadError = describe(failure);
			}
		);
	});

	const BLOCKERS: Record<DeletionBlocker, string> = {
		self_deletion: REASONS.self_deletion(),
		already_deleted: m.adminu_blocker_already_deleted(),
		project_owner: REASONS.project_owner(),
		last_project_admin: REASONS.last_project_admin(),
		last_org_admin: REASONS.last_org_admin(),
		last_platform_admin: m.adminu_blocker_last_platform_admin()
	};

	const blocked = $derived(!!impact && impact.blockers.length > 0);
	const confirmed = $derived(typed.trim().toLowerCase() === confirmText.toLowerCase());
	/** "1 session", "2 sessions": the message for one, or for any other count. */
	const plural = (n: number, one: (i: { count: number }) => string, other: typeof one) =>
		(n === 1 ? one : other)({ count: n });
	const names = (items: { name: string }[]) =>
		items.map((x) => x.name).join(m.adminu_list_separator());
</script>

<!-- Deletion is final and names its target: no suggested reason, and the admin types who. -->
<ActionDialog
	bind:open
	title={m.adminu_delete_title({ name })}
	description={m.adminu_delete_description({ name })}
	submit={m.adminu_delete_user()}
	danger
	reason=""
	ready={!!impact && !blocked && confirmed}
	run={(reason) =>
		adminChange<{ changed: boolean }>(`/api/admin/users/${user.id}/delete`, { reason }, (r) =>
			r.changed ? m.adminu_deleted_done({ name }) : m.adminu_deleted_already({ name })
		)}
>
	{#if loadError}
		<p class="text-body text-destructive" role="alert">{loadError}</p>
	{:else if !impact}
		<p class="text-body text-muted-foreground" aria-live="polite">{m.adminu_delete_checking()}</p>
	{:else}
		{#if blocked}
			<div
				class="grid gap-1 rounded-md border border-destructive/40 p-3 text-body"
				role="alert"
				data-testid="delete-blockers"
			>
				<p class="font-medium">{m.adminu_delete_blocked()}</p>
				<ul class="list-disc space-y-0.5 pl-5">
					{#each impact.blockers as b (b)}
						<li>{BLOCKERS[b] ?? b}</li>
					{/each}
				</ul>
				{#if impact.owned_projects.length}
					<p class="text-muted-foreground">
						{m.adminu_delete_owned({ projects: names(impact.owned_projects) })}
					</p>
				{/if}
				{#if impact.sole_admin_projects.length}
					<p class="text-muted-foreground">
						{m.adminu_delete_sole_admin({ projects: names(impact.sole_admin_projects) })}
					</p>
				{/if}
				{#if impact.sole_org_admin_organizations.length}
					<p class="text-muted-foreground">
						{m.adminu_delete_sole_org_admin({
							organizations: names(impact.sole_org_admin_organizations)
						})}
					</p>
				{/if}
				{#if impact.owned_projects.length || impact.sole_admin_projects.length || impact.sole_org_admin_organizations.length}
					<p class="text-muted-foreground">{m.adminu_delete_transfer_first()}</p>
				{/if}
			</div>
		{/if}
		<div
			class="grid gap-2 rounded-md border border-divider p-3 text-body"
			data-testid="delete-impact"
		>
			<p class="font-medium">{m.adminu_delete_changes_now()}</p>
			<ul class="list-disc space-y-0.5 pl-5">
				<li>
					{m.adminu_delete_sessions({
						sessions: plural(
							impact.active_sessions,
							m.adminu_n_sessions_one,
							m.adminu_n_sessions_other
						)
					})}
				</li>
				<li>{m.adminu_delete_no_sign_in()}</li>
				<li>
					{m.adminu_delete_memberships({
						projects: plural(
							impact.project_memberships,
							m.adminu_n_projects_one,
							m.adminu_n_projects_other
						),
						organizations: plural(
							impact.organization_memberships,
							m.adminu_n_organizations_one,
							m.adminu_n_organizations_other
						)
					})}
				</li>
				<li>
					{m.adminu_delete_invitations({
						invitations: plural(
							impact.pending_invitations,
							m.adminu_n_invitations_one,
							m.adminu_n_invitations_other
						)
					})}
				</li>
				<li>{m.adminu_delete_hidden()}</li>
			</ul>
			<p class="font-medium">{m.adminu_delete_kept()}</p>
			<ul class="list-disc space-y-0.5 pl-5 text-muted-foreground">
				<li>
					{#if impact.active_executions}
						{plural(
							impact.active_executions,
							m.adminu_delete_running_one,
							m.adminu_delete_running_other
						)}
					{:else}
						{m.adminu_delete_running_none()}
					{/if}
				</li>
				<li>
					{m.adminu_delete_kept_records({ bindings: impact.hpc_bindings })}
				</li>
				<li>{m.adminu_delete_kept_projects()}</li>
			</ul>
			<p class="text-muted-foreground">
				{m.adminu_delete_final()}
			</p>
		</div>
		{#if !blocked}
			<div class="grid gap-1.5">
				<Label for="delete-confirm"
					><Rich
						message={m.adminu_delete_type_to_confirm}
						code={{ text: confirmText }}
						as="span"
						codeClass="font-mono"
					/></Label
				>
				<Input id="delete-confirm" bind:value={typed} autocomplete="off" spellcheck={false} />
			</div>
		{/if}
	{/if}
</ActionDialog>
