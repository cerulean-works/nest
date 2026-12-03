<script lang="ts">
	import { resolve } from '$app/paths';
	import ActivityList from '#lib/components/admin/ActivityList.svelte';
	import { nameOf, statusOf } from '#lib/components/admin/admin.ts';
	import CopyButton from '#lib/components/CopyButton.svelte';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { day, title } from '#lib/messages.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const user = $derived(data.user);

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
		<dl class="max-w-[36rem] rounded-md border border-divider px-3">
			<div class={FACT}>
				<dt class="text-muted-foreground">Email</dt>
				<dd>{user.email ?? '—'}</dd>
			</div>
			<div class={FACT}>
				<dt class="text-muted-foreground">Status</dt>
				<dd>
					<Status tone={user.status === 'active' ? 'ok' : 'bad'}>{title(user.status)}</Status>
					{#if user.disabled_at}<span class="text-muted-foreground"
							>since {day(user.disabled_at)}</span
						>{/if}
				</dd>
			</div>
			<div class={FACT}>
				<dt class="text-muted-foreground">Platform role</dt>
				<dd>
					{user.platform_roles.includes('platform_admin')
						? 'Platform administrator'
						: 'None (a regular user)'}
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
		</div>
	</Page>
{/if}
