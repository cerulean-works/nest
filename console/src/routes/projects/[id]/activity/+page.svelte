<script lang="ts">
	import { resolve } from '$app/paths';
	import type { Shell } from '#lib/api.ts';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import { title, when } from '#lib/messages.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import type { ProjectEvent } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(data.project.ok ? data.project.value : null);
	const label = $derived(
		project
			? labelOf({ id: project.id, name: project.name, role: project.role ?? '' }, shell.projects)
			: ''
	);
	const trail = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const manager = $derived(!!project?.role && MANAGERS.includes(project.role));
	const events = $derived(data.history?.ok ? data.history.value[0].events : []);
	const names = $derived(
		new Map(
			(data.history?.ok ? data.history.value[1].members : []).map((m) => [
				m.user_id,
				m.display_name
			])
		)
	);

	const EVENTS: Record<string, string> = {
		project_created: 'Project created',
		member_added: 'Member added',
		member_removed: 'Member removed',
		member_left: 'Member left',
		role_changed: 'Role changed',
		member_role_changed: 'Role changed',
		ownership_transferred: 'Ownership transferred',
		project_renamed: 'Project renamed'
	};
	// Someone no longer a member: the start of their ID tells former members apart.
	const who = (id: string | null) =>
		id ? names.get(id) || `Former member (${id.slice(0, 8)})` : '—';

	const COLUMNS: Column[] = [
		{ id: 'when', label: 'When' },
		{ id: 'event', label: 'Event' },
		{ id: 'member', label: 'Member', fill: true },
		{ id: 'role', label: 'Role', from: 'sm' },
		{ id: 'by', label: 'By', from: 'md' },
		{ id: 'reason', label: 'Reason', from: 'lg' }
	];
	/** A support access event (#335) says so: who joined, and that it ended. */
	const SUPPORT: Record<string, string> = {
		member_added: 'Support access granted',
		member_removed: 'Support access ended',
		member_role_changed: 'Support access role changed'
	};
	const eventLabel = (e: ProjectEvent) =>
		(e.support_expires_at ? SUPPORT[e.event] : undefined) ?? EVENTS[e.event] ?? title(e.event);
</script>

{#if !data.project.ok}
	<Unavailable why={data.project.why} />
{:else if !manager || (data.history && !data.history.ok)}
	<Unavailable
		why={data.history && !data.history.ok && data.history.why !== 'refused'
			? data.history.why
			: 'refused'}
		title="Activity"
		{trail}
	/>
{:else}
	<Page title="Activity" {trail}>
		<p class="mb-3 text-[13px] text-muted-foreground">Recent membership changes, newest first.</p>
		<DataTable
			label="Recent membership changes"
			columns={COLUMNS}
			rows={events}
			key={(e: ProjectEvent & { id?: number }) => String(e.id ?? e.occurred_at + e.event)}
		>
			{#snippet cell(e: ProjectEvent, col: string)}
				{#if col === 'when'}
					{when(e.occurred_at)}
				{:else if col === 'event'}
					{eventLabel(e)}
				{:else if col === 'member'}
					{who(e.target_user_id)}
				{:else if col === 'role'}
					{[e.old_role, e.new_role]
						.filter(Boolean)
						.map((r) => title(r!))
						.join(' → ') || '—'}
				{:else if col === 'by'}
					{e.actor_user_id ? who(e.actor_user_id) : (e.actor_operator ?? '—')}
				{:else}
					<span class="text-muted-foreground">{e.reason ?? '—'}</span>
				{/if}
			{/snippet}
			{#snippet empty()}No changes recorded yet.{/snippet}
		</DataTable>
	</Page>
{/if}
