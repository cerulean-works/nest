<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import DeleteUserDialog from '#lib/components/admin/DeleteUserDialog.svelte';
	import PlatformRoleDialog from '#lib/components/admin/PlatformRoleDialog.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import ActivityList from '#lib/components/admin/ActivityList.svelte';
	import { nameOf, statusOf } from '#lib/components/admin/admin.ts';
	import CopyButton from '#lib/components/CopyButton.svelte';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { day, title, when } from '#lib/messages.ts';
	import type { RoleEvent } from '#lib/types.ts';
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

	const ROLE_COLUMNS: Column[] = [
		{ id: 'when', label: 'When' },
		{ id: 'event', label: 'Change', fill: true },
		{ id: 'by', label: 'By', from: 'sm' },
		{ id: 'reason', label: 'Reason', from: 'md' }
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

	const COLUMNS: Column[] = [
		{ id: 'name', label: 'Project', fill: true },
		{ id: 'role', label: 'Role' },
		{ id: 'status', label: 'Status', from: 'sm' },
		{ id: 'since', label: 'Member since', align: 'end', from: 'md' }
	];
	const FACT =
		'grid grid-cols-[8rem_1fr] gap-2 border-b border-divider py-2 text-[13px] last:border-b-0';
</script>

{#if user}
	<Page
		title={nameOf(user)}
		trail={[
			{ label: 'Platform', href: resolve('/admin') },
			{ label: 'Users', href: resolve('/admin/users') }
		]}
	>
		{#if deleted}
			<div
				class="mb-5 max-w-[36rem] rounded-md border border-divider bg-muted/40 p-3 text-[13px]"
				role="status"
				data-testid="deleted-notice"
			>
				<p class="font-medium">Deleted user</p>
				<p class="text-muted-foreground">
					Deleted {day(user.deleted_at)}. They can’t sign in or start work, and they’re hidden from
					the directory. Their Projects, past work and audit history below are kept as records.
				</p>
			</div>
		{/if}
		<dl class="max-w-[36rem] rounded-md border border-divider px-3">
			<div class={FACT}>
				<dt class="text-muted-foreground">Email</dt>
				<dd>{user.email ?? '—'}</dd>
			</div>
			<div class={FACT}>
				<dt class="text-muted-foreground">Status</dt>
				<dd>
					<Status tone={active ? 'ok' : deleted ? 'plain' : 'bad'}>{title(user.status)}</Status>
					{#if deleted}<span class="text-muted-foreground">since {day(user.deleted_at)}</span
						>{:else if user.disabled_at}<span class="text-muted-foreground"
							>since {day(user.disabled_at)}</span
						>{/if}
				</dd>
			</div>
			<div class={FACT}>
				<dt class="text-muted-foreground">Service role</dt>
				<dd data-testid="service-role">
					{#if isAdmin && active}
						<Status tone="info">Platform administrator</Status>
					{:else if isAdmin}
						<Status tone="plain">Platform administrator (inactive while disabled)</Status>
					{:else}
						None (a regular user)
					{/if}
				</dd>
			</div>
			<div class={FACT}>
				<dt class="text-muted-foreground">Joined</dt>
				<dd>{day(user.created_at)}</dd>
			</div>
			<div class={FACT}>
				<dt class="text-muted-foreground">User ID</dt>
				<dd class="flex items-center gap-0.5">
					<span class="min-w-0 truncate font-mono text-[12px]">{user.id}</span>
					<CopyButton text={user.id} label="Copy user ID" />
				</dd>
			</div>
		</dl>

		<div class="mt-9">
			<Section
				id="service-role-h"
				title="Service role"
				lead="Platform administrators manage this whole Nest. This is separate from Project roles and grants no compute access."
			>
				{#snippet action()}
					{#if !self && !deleted}
						{#if isAdmin}
							<Button size="sm" variant="outline" onclick={() => ask('revoke')}
								>Remove administrator</Button
							>
						{:else if active}
							<Button size="sm" variant="outline" onclick={() => ask('grant')}
								>Make administrator</Button
							>
						{/if}
					{/if}
				{/snippet}
				<p class="mb-3 text-[13px] text-muted-foreground" data-testid="service-role-note">
					{#if deleted}
						Deleted users have no service role.
					{:else if self}
						This is you. You can’t change your own service role here; another platform administrator
						can, or the operator with <code class="font-mono text-[12px]">nest-db admin</code>.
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
					<DataTable
						columns={ROLE_COLUMNS}
						rows={data.roleEvents}
						key={(e) => String(e.id)}
						label="Service role history"
					>
						{#snippet cell(e, id)}
							{#if id === 'when'}
								<span class="text-muted-foreground tabular-nums">{when(e.occurred_at)}</span>
							{:else if id === 'event'}
								{roleChange(e)}
							{:else if id === 'by'}
								{roleBy(e)}
							{:else}
								<span class="text-muted-foreground">{e.reason || '—'}</span>
							{/if}
						{/snippet}
						{#snippet empty()}No service role changes recorded.{/snippet}
					</DataTable>
				{:else}
					<p class="text-[13px] text-muted-foreground">The role history couldn’t be read.</p>
				{/if}
			</Section>
			<Section
				id="projects-h"
				title="Projects"
				lead="The Projects they belong to, and their role in each."
			>
				{#if data.memberships}
					<DataTable
						columns={COLUMNS}
						rows={data.memberships}
						key={(m) => m.project.id}
						label="Their Projects"
					>
						{#snippet cell(m, id)}
							{#if id === 'name'}
								<a
									href={resolve('/admin/projects/[id]', { id: m.project.id })}
									class={[ROW_LINK, 'font-medium']}>{m.project.name}</a
								>
							{:else if id === 'role'}
								{title(m.role)}
							{:else if id === 'status'}
								{@const s = statusOf(m.project)}
								<Status tone={s.tone}>{s.text}</Status>
							{:else}
								<span class="text-muted-foreground">{day(m.created_at)}</span>
							{/if}
						{/snippet}
						{#snippet empty()}Not a member of any Project.{/snippet}
					</DataTable>
				{:else}
					<p class="text-[13px] text-muted-foreground">Their Projects couldn’t be read.</p>
				{/if}
			</Section>
			<Section
				id="activity-h"
				title="Recent activity"
				lead="Changes they made, and changes made to them, from the security audit log."
			>
				{#if data.events}
					<ActivityList events={data.events} names={data.names} label="Recent activity" />
				{:else}
					<p class="text-[13px] text-muted-foreground">The audit log couldn’t be read.</p>
				{/if}
			</Section>
			{#if !deleted}
				<Section
					id="delete-h"
					title="Delete user"
					lead="Offboard this person: end their sessions and access for good, keeping their history."
				>
					{#snippet action()}
						{#if !self}
							<Button size="sm" variant="destructive" onclick={() => (deleting = true)}
								>Delete user…</Button
							>
						{/if}
					{/snippet}
					<p class="text-[13px] text-muted-foreground" data-testid="delete-note">
						{#if self}
							This is you. Another platform administrator can delete your account.
						{:else}
							You’ll see what it affects before anything changes. Someone who still owns a Project
							can’t be deleted until its ownership is transferred.
						{/if}
					</p>
				</Section>
			{/if}
		</div>
	</Page>
	{#if dialog}
		<PlatformRoleDialog bind:open={dialogOpen} {user} action={dialog} />
	{/if}
	<!-- Kept mounted until it closes itself: the page reads the user as deleted before that. -->
	{#if deleting && !self}
		<DeleteUserDialog bind:open={deleting} {user} />
	{/if}
{/if}
