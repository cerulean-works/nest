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
	import { nameOf, roleLabel, statusOf, userStatusLabel } from '#lib/components/admin/admin.ts';
	import Page from '#lib/components/Page.svelte';
	import Rich from '#lib/components/Rich.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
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
		{ id: 'issuer', label: m.adminu_col_signs_in_with(), minWidth: 160, cell: issuerCell },
		{
			id: 'linked',
			label: m.adminu_col_linked(),
			from: 'md',
			align: 'end',
			format: (i) => day(i.created_at)
		},
		{
			id: 'last',
			label: m.adminu_last_sign_in(),
			align: 'end',
			format: (i) => (i.last_login_at ? when(i.last_login_at) : m.adminu_never())
		}
	];
	const sessionColumns: Column<LiveSession>[] = [
		{
			id: 'kind',
			label: m.adminu_col_kind(),
			width: 110,
			format: (s) => (s.kind === 'cli' ? 'CLI' : m.adminu_kind_console())
		},
		{ id: 'created', label: m.adminu_col_created(), from: 'sm', format: (s) => when(s.created_at) },
		{
			id: 'used',
			label: m.adminu_col_last_used(),
			format: (s) => (s.last_used_at ? when(s.last_used_at) : m.adminu_not_yet())
		},
		{
			id: 'expires',
			label: m.adminu_col_expires(),
			from: 'md',
			align: 'end',
			format: (s) => when(s.expires_at)
		}
	];

	const roleBy = (e: RoleEvent) =>
		e.actor_user_id
			? (data.names?.[e.actor_user_id] ?? m.adminu_unknown_user())
			: e.actor_operator
				? m.adminu_by_operator({ name: e.actor_operator })
				: 'Nest';
	const roleChange = (e: RoleEvent) =>
		e.event === 'platform_role_granted'
			? m.adminu_event_admin_platform_role_grant()
			: e.event === 'platform_role_revoked'
				? m.adminu_event_admin_platform_role_revoke()
				: e.event === 'support_access_granted'
					? m.adminu_role_event_support_granted()
					: e.event === 'support_access_role_changed'
						? m.adminu_role_event_support_role_changed()
						: e.event === 'support_access_ended'
							? m.adminu_role_event_support_ended()
							: e.event;
	const roleColumns: Column<RoleEvent>[] = [
		{ id: 'when', label: m.adminu_col_when(), width: 150, cell: whenCell },
		{ id: 'event', label: m.adminu_col_change(), format: roleChange },
		{ id: 'by', label: m.adminu_col_by(), from: 'sm', width: 180, format: roleBy },
		{ id: 'reason', label: m.adminu_col_reason(), from: 'md', cell: reasonCell }
	];

	const columns: Column<Membership>[] = [
		{ id: 'name', label: m.common_project(), minWidth: 160, cell: nameCell },
		{ id: 'role', label: m.adminu_col_role(), width: 110, format: (ms) => roleLabel(ms.role) },
		{ id: 'status', label: m.adminu_col_status(), from: 'sm', cell: statusCell },
		{
			id: 'since',
			label: m.adminu_col_member_since(),
			from: 'md',
			align: 'end',
			format: (ms) => day(ms.created_at)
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

{#snippet nameCell(ms: Membership)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{ms.project.name}</span>
{/snippet}

{#snippet statusCell(ms: Membership)}
	{@const s = statusOf(ms.project)}
	<StateMark state={s.state} label={s.text} />
{/snippet}

{#if user}
	<Page
		title={nameOf(user)}
		breadcrumbs={[
			{ label: m.nav_platform(), href: resolve('/admin') },
			{ label: m.nav_users(), href: resolve('/admin/users') }
		]}
	>
		{#if deleted}
			<div class="mb-4 grid max-w-xl gap-1 text-body" role="status" data-testid="deleted-notice">
				<p class="font-medium">{m.adminu_deleted_user()}</p>
				<p class="text-muted-foreground">
					{m.adminu_deleted_notice({ date: day(user.deleted_at) })}
				</p>
			</div>
		{/if}
		<Properties label={m.adminu_user()}>
			<Property label={m.adminu_col_email()} value={user.email} />
			<Property label={m.adminu_col_status()}>
				<StateMark
					state={active ? 'finished' : deleted ? 'idle' : 'failed'}
					label={userStatusLabel(user.status)}
				/>
				{#if deleted}
					<span class="text-muted-foreground">{m.adminu_since({ date: day(user.deleted_at) })}</span
					>
				{:else if user.disabled_at}
					<span class="text-muted-foreground"
						>{m.adminu_since({ date: day(user.disabled_at) })}</span
					>
				{/if}
			</Property>
			<Property label={m.adminu_service_role()}>
				<!-- Property has no hook for a test ID, so the value carries it. -->
				<span data-testid="service-role">
					{#if isAdmin && active}
						<StateMark state="running" label={m.adminu_platform_administrator()} />
					{:else if isAdmin}
						<StateMark state="idle" label={m.adminu_platform_administrator_inactive()} />
					{:else}
						{m.adminu_service_role_none()}
					{/if}
				</span>
			</Property>
			<Property label={m.adminu_joined()} value={day(user.created_at)} />
			<Property label={m.adminu_last_sign_in()}>
				<span data-testid="last-sign-in"
					>{user.last_sign_in_at ? when(user.last_sign_in_at) : m.adminu_never()}</span
				>
			</Property>
			<Property label={m.adminu_last_active()}>
				<span data-testid="last-active"
					>{user.last_active_at ? when(user.last_active_at) : m.adminu_never()}</span
				>
			</Property>
			<Property label={m.adminu_user_id()} mono>
				{user.id}
				<CopyButton text={user.id} label={m.adminu_copy_user_id()} size="icon-xs" />
			</Property>
		</Properties>

		<Section id="service-role-h" title={m.adminu_service_role()}>
			{#snippet actions()}
				{#if !self && !deleted}
					{#if isAdmin}
						<Button size="sm" onclick={() => ask('revoke')}
							>{m.adminu_remove_administrator()}</Button
						>
					{:else if active}
						<Button size="sm" onclick={() => ask('grant')}>{m.adminu_make_administrator()}</Button>
					{/if}
				{/if}
			{/snippet}
			<p class="mb-3 max-w-2xl text-body text-muted-foreground">
				{m.adminu_service_role_about()}
			</p>
			<p class="mb-3 text-body text-muted-foreground" data-testid="service-role-note">
				{#if deleted}
					{m.adminu_note_deleted()}
				{:else if self}
					<Rich message={m.adminu_note_self} code={{ command: 'nest-db admin' }} />
				{:else if !active && !isAdmin}
					{m.adminu_note_disabled()}
				{:else if isAdmin}
					{m.adminu_note_admin({ name: nameOf(user) })}
				{:else}
					{m.adminu_note_regular({ name: nameOf(user) })}
				{/if}
			</p>
			{#if data.roleEvents}
				<Table
					label={m.adminu_service_role_history()}
					columns={roleColumns}
					rows={data.roleEvents}
					key={(e) => String(e.id)}
				>
					{#snippet empty()}
						<EmptyState title={m.adminu_no_role_changes()} class="py-4" />
					{/snippet}
				</Table>
			{:else}
				<p class="text-body text-muted-foreground">{m.adminu_role_history_unreadable()}</p>
			{/if}
		</Section>
		<Section id="sign-ins-h" title={m.adminu_sign_ins_and_sessions()}>
			{#snippet actions()}
				<!-- The audit API's own filter, not a page of the Console. -->
				<!-- eslint-disable svelte/no-navigation-without-resolve -->
				<a
					href={signInAudit}
					target="_blank"
					rel="noopener"
					class="text-body text-link underline-offset-4 hover:underline"
					data-testid="sign-in-audit">{m.adminu_sign_in_audit_entries()}</a
				>
				<!-- eslint-enable svelte/no-navigation-without-resolve -->
			{/snippet}
			<p class="mb-3 max-w-2xl text-body text-muted-foreground">
				{m.adminu_last_active_about()}
			</p>
			<Table
				label={m.adminu_sign_in_identities()}
				columns={identityColumns}
				rows={user.identities ?? []}
				key={(i) => i.issuer + (i.created_at ?? '')}
			>
				{#snippet empty()}
					<EmptyState title={m.adminu_never_signed_in()} class="py-4" />
				{/snippet}
			</Table>
			<h3 class="mt-4 mb-2 text-body font-medium">{m.adminu_active_sessions()}</h3>
			<Table
				label={m.adminu_active_sessions()}
				columns={sessionColumns}
				rows={user.active_sessions ?? []}
				key={(s) => `${s.kind}-${s.created_at}-${s.expires_at}`}
			>
				{#snippet empty()}
					<EmptyState title={m.adminu_no_active_sessions()} class="py-4" />
				{/snippet}
			</Table>
		</Section>
		<Section id="projects-h" title={m.nav_projects()}>
			{#if data.memberships}
				<Table
					label={m.adminu_their_projects()}
					{columns}
					rows={data.memberships}
					key={(ms) => ms.project.id}
					href={(ms) => resolve('/admin/projects/[id]', { id: ms.project.id })}
					rowLabel={(ms) => ms.project.name}
				>
					{#snippet empty()}
						<EmptyState title={m.adminu_no_projects()} class="py-4" />
					{/snippet}
				</Table>
			{:else}
				<p class="text-body text-muted-foreground">{m.adminu_projects_unreadable()}</p>
			{/if}
		</Section>
		<Section id="api-tokens-h" title={m.nav_api_tokens()}>
			{#if data.tokens}
				<ApiTokenTable tokens={data.tokens} label={m.adminu_their_api_tokens()} owners={false} />
			{:else}
				<p class="text-body text-muted-foreground">{m.adminu_tokens_unreadable()}</p>
			{/if}
		</Section>
		<Section id="activity-h" title={m.adminu_recent_activity()}>
			{#if data.events}
				<ActivityList events={data.events} names={data.names} label={m.adminu_recent_activity()} />
			{:else}
				<p class="text-body text-muted-foreground">{m.adminu_audit_unreadable()}</p>
			{/if}
		</Section>
		{#if !deleted}
			<Section id="delete-h" title={m.adminu_delete_user()}>
				{#snippet actions()}
					{#if !self}
						<Button size="sm" variant="destructive" onclick={() => (deleting = true)}>
							{m.adminu_delete_user_ellipsis()}
						</Button>
					{/if}
				{/snippet}
				<p class="text-body text-muted-foreground" data-testid="delete-note">
					{#if self}
						{m.adminu_delete_note_self()}
					{:else}
						{m.adminu_delete_note()}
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
