<script lang="ts">
	import {
		Button,
		CopyButton,
		EmptyState,
		Properties,
		Property,
		Section,
		StateMark
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import DeleteUserDialog from '#lib/components/admin/DeleteUserDialog.svelte';
	import PlatformRoleDialog from '#lib/components/admin/PlatformRoleDialog.svelte';
	import ActivityList from '#lib/components/admin/ActivityList.svelte';
	import ApiTokenTable from '#lib/components/admin/ApiTokenTable.svelte';
	import { nameOf, statusOf } from '#lib/components/admin/admin.ts';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, title, when } from '#lib/messages.ts';
	import type { DirectoryUserDetail, Membership, RoleEvent } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const user = $derived(data.user);
	const isAdmin = $derived(!!user?.platform_roles.includes('platform_admin'));
	const active = $derived(user?.status === 'active');
	const deleted = $derived(user?.status === 'deleted');
	/** Whose page this is: one's own role is left to another administrator, or the operator. */
	const self = $derived((page.data.shell as Shell | null)?.session.user_id === user?.id);
	let dialog = $state<'grant' | 'revoke' | null>(null);
	let dialogOpen = $state(false);
	function ask(action: 'grant' | 'revoke') {
		dialog = action;
		dialogOpen = true;
	}
	let deleting = $state(false);

	type Identity = NonNullable<DirectoryUserDetail['identities']>[number];
	type LiveSession = NonNullable<DirectoryUserDetail['active_sessions']>[number];
	/** Their sign-ins in the security audit log, through its existing filter. */
	const signInAudit = $derived(
		user ? `/api/admin/audit?event=session.created&target_user_id=${user.id}&limit=200` : ''
	);
	const identityColumns: Column<Identity>[] = [
		{ id: 'issuer', label: 'Signs in with', minWidth: 160, cell: issuerCell },
		{ id: 'linked', label: 'Linked', from: 'md', align: 'end', format: (i) => day(i.created_at) },
		{
			id: 'last',
			label: 'Last sign-in',
			align: 'end',
			format: (i) => (i.last_login_at ? when(i.last_login_at) : 'Never')
		}
	];
	const sessionColumns: Column<LiveSession>[] = [
		{
			id: 'kind',
			label: 'Kind',
			width: 110,
			format: (s) => (s.kind === 'cli' ? 'CLI' : 'Console')
		},
		{ id: 'created', label: 'Created', from: 'sm', format: (s) => when(s.created_at) },
		{
			id: 'used',
			label: 'Last used',
			format: (s) => (s.last_used_at ? when(s.last_used_at) : 'Not yet')
		},
		{ id: 'expires', label: 'Expires', from: 'md', align: 'end', format: (s) => when(s.expires_at) }
	];

	const roleBy = (e: RoleEvent) =>
		e.actor_user_id
			? (data.names?.[e.actor_user_id] ?? 'Unknown user')
			: e.actor_operator
				? `${e.actor_operator} (operator)`
				: 'Nest';
	const roleChange = (e: RoleEvent) =>
		e.event === 'platform_role_granted'
			? 'Made platform administrator'
			: e.event === 'platform_role_revoked'
				? 'Platform administrator role removed'
				: e.event === 'support_access_granted'
					? 'Joined a Project as support'
					: e.event === 'support_access_role_changed'
						? 'Support access role changed'
						: e.event === 'support_access_ended'
							? 'Support access ended'
							: e.event;
	const roleColumns: Column<RoleEvent>[] = [
		{ id: 'when', label: 'When', width: 150, cell: whenCell },
		{ id: 'event', label: 'Change', format: roleChange },
		{ id: 'by', label: 'By', from: 'sm', width: 180, format: roleBy },
		{ id: 'reason', label: 'Reason', from: 'md', cell: reasonCell }
	];

	const columns: Column<Membership>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, cell: nameCell },
		{ id: 'role', label: 'Role', width: 110, format: (m) => title(m.role) },
		{ id: 'status', label: 'Status', from: 'sm', cell: statusCell },
		{
			id: 'since',
			label: 'Member since',
			from: 'md',
			align: 'end',
			format: (m) => day(m.created_at)
		}
	];
</script>

{#snippet whenCell(e: RoleEvent)}
	<span class="truncate text-muted-foreground tabular-nums">{when(e.occurred_at)}</span>
{/snippet}

{#snippet reasonCell(e: RoleEvent)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>{e.reason}</span>
{/snippet}

{#snippet issuerCell(i: Identity)}
	<span class="min-w-0 truncate font-mono text-small" data-cell-hint>{i.issuer}</span>
{/snippet}

{#snippet nameCell(m: Membership)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{m.project.name}</span>
{/snippet}

{#snippet statusCell(m: Membership)}
	{@const s = statusOf(m.project)}
	<StateMark state={s.state} label={s.text} />
{/snippet}

{#if user}
	<Page
		title={nameOf(user)}
		breadcrumbs={[
			{ label: 'Platform', href: resolve('/admin') },
			{ label: 'Users', href: resolve('/admin/users') }
		]}
	>
		{#if deleted}
			<div class="mb-4 grid max-w-xl gap-1 text-body" role="status" data-testid="deleted-notice">
				<p class="font-medium">Deleted user</p>
				<p class="text-muted-foreground">
					Deleted {day(user.deleted_at)}. They can’t sign in or start work, and they’re hidden from
					the directory. Their Projects, past work and audit history below are kept as records.
				</p>
			</div>
		{/if}
		<Properties label="User">
			<Property label="Email" value={user.email} />
			<Property label="Status">
				<StateMark
					state={active ? 'finished' : deleted ? 'idle' : 'failed'}
					label={title(user.status)}
				/>
				{#if deleted}
					<span class="text-muted-foreground">since {day(user.deleted_at)}</span>
				{:else if user.disabled_at}
					<span class="text-muted-foreground">since {day(user.disabled_at)}</span>
				{/if}
			</Property>
			<Property label="Service role">
				<!-- Property has no hook for a test ID, so the value carries it. -->
				<span data-testid="service-role">
					{#if isAdmin && active}
						<StateMark state="running" label="Platform administrator" />
					{:else if isAdmin}
						<StateMark state="idle" label="Platform administrator (inactive while disabled)" />
					{:else}
						None (a regular user)
					{/if}
				</span>
			</Property>
			<Property label="Joined" value={day(user.created_at)} />
			<Property label="Last sign-in">
				<span data-testid="last-sign-in"
					>{user.last_sign_in_at ? when(user.last_sign_in_at) : 'Never'}</span
				>
			</Property>
			<Property label="Last active">
				<span data-testid="last-active"
					>{user.last_active_at ? when(user.last_active_at) : 'Never'}</span
				>
			</Property>
			<Property label="User ID" mono>
				{user.id}
				<CopyButton text={user.id} label="Copy user ID" size="icon-xs" />
			</Property>
		</Properties>

		<Section id="service-role-h" title="Service role">
			{#snippet actions()}
				{#if !self && !deleted}
					{#if isAdmin}
						<Button size="sm" onclick={() => ask('revoke')}>Remove administrator</Button>
					{:else if active}
						<Button size="sm" onclick={() => ask('grant')}>Make administrator</Button>
					{/if}
				{/if}
			{/snippet}
			<p class="mb-3 max-w-2xl text-body text-muted-foreground">
				Platform administrators manage this whole Nest. This is separate from Project roles and
				grants no compute access.
			</p>
			<p class="mb-3 text-body text-muted-foreground" data-testid="service-role-note">
				{#if deleted}
					Deleted users have no service role.
				{:else if self}
					This is you. You can’t change your own service role here; another platform administrator
					can, or the operator with <code class="font-mono text-small">nest-db admin</code>.
				{:else if !active && !isAdmin}
					Disabled users can’t be made platform administrators.
				{:else if isAdmin}
					{nameOf(user)} is a platform administrator. Their Projects and compute access are listed separately
					below.
				{:else}
					{nameOf(user)} is a regular user.
				{/if}
			</p>
			{#if data.roleEvents}
				<Table
					label="Service role history"
					columns={roleColumns}
					rows={data.roleEvents}
					key={(e) => String(e.id)}
				>
					{#snippet empty()}
						<EmptyState title="No service role changes recorded" class="py-4" />
					{/snippet}
				</Table>
			{:else}
				<p class="text-body text-muted-foreground">The role history couldn’t be read.</p>
			{/if}
		</Section>
		<Section id="sign-ins-h" title="Sign-ins and sessions">
			{#snippet actions()}
				<!-- The audit API's own filter, not a page of the Console. -->
				<!-- eslint-disable svelte/no-navigation-without-resolve -->
				<a
					href={signInAudit}
					target="_blank"
					rel="noopener"
					class="text-body text-link underline-offset-4 hover:underline"
					data-testid="sign-in-audit">Sign-in audit entries</a
				>
				<!-- eslint-enable svelte/no-navigation-without-resolve -->
			{/snippet}
			<p class="mb-3 max-w-2xl text-body text-muted-foreground">
				Last active is the latest sign-in or session refresh, not each request, so it can lag by up
				to a session’s refresh interval.
			</p>
			<Table
				label="Sign-in identities"
				columns={identityColumns}
				rows={user.identities ?? []}
				key={(i) => i.issuer + (i.created_at ?? '')}
			>
				{#snippet empty()}
					<EmptyState title="Never signed in" class="py-4" />
				{/snippet}
			</Table>
			<h3 class="mt-4 mb-2 text-body font-medium">Active sessions</h3>
			<Table
				label="Active sessions"
				columns={sessionColumns}
				rows={user.active_sessions ?? []}
				key={(s) => `${s.kind}-${s.created_at}-${s.expires_at}`}
			>
				{#snippet empty()}
					<EmptyState title="No active sessions" class="py-4" />
				{/snippet}
			</Table>
		</Section>
		<Section id="api-tokens-h" title="API tokens">
			{#if data.tokens}
				<ApiTokenTable tokens={data.tokens} label="Their API tokens" owners={false} />
			{:else}
				<p class="text-body text-muted-foreground">Their API tokens couldn’t be read.</p>
			{/if}
		</Section>
		<Section id="projects-h" title="Projects">
			{#if data.memberships}
				<Table
					label="Their Projects"
					{columns}
					rows={data.memberships}
					key={(m) => m.project.id}
					href={(m) => resolve('/admin/projects/[id]', { id: m.project.id })}
					rowLabel={(m) => m.project.name}
				>
					{#snippet empty()}
						<EmptyState title="Not a member of any Project" class="py-4" />
					{/snippet}
				</Table>
			{:else}
				<p class="text-body text-muted-foreground">Their Projects couldn’t be read.</p>
			{/if}
		</Section>
		<Section id="activity-h" title="Recent activity">
			{#if data.events}
				<ActivityList events={data.events} names={data.names} label="Recent activity" />
			{:else}
				<p class="text-body text-muted-foreground">The audit log couldn’t be read.</p>
			{/if}
		</Section>
		{#if !deleted}
			<Section id="delete-h" title="Delete user">
				{#snippet actions()}
					{#if !self}
						<Button size="sm" variant="destructive" onclick={() => (deleting = true)}>
							Delete user…
						</Button>
					{/if}
				{/snippet}
				<p class="text-body text-muted-foreground" data-testid="delete-note">
					{#if self}
						This is you. Another platform administrator can delete your account.
					{:else}
						You’ll see what it affects before anything changes. Someone who still owns a Project
						can’t be deleted until its ownership is transferred.
					{/if}
				</p>
			</Section>
		{/if}
	</Page>
	{#if dialog}
		<PlatformRoleDialog bind:open={dialogOpen} {user} action={dialog} />
	{/if}
	<!-- Kept mounted until it closes itself: the page reads the user as deleted before that. -->
	{#if deleting && !self}
		<DeleteUserDialog bind:open={deleting} {user} />
	{/if}
{/if}
