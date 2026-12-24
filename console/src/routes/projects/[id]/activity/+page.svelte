<script lang="ts">
	import { EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { roleLabel } from '#lib/components/project/roles.ts';
	import { title, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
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
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const manager = $derived(!!project?.role && MANAGERS.includes(project.role));
	const events = $derived(data.history?.ok ? data.history.value[0].events : []);
	const names = $derived(
		new Map(
			(data.history?.ok ? data.history.value[1].members : []).map((member) => [
				member.user_id,
				member.display_name
			])
		)
	);

	const EVENTS: Record<string, () => string> = {
		project_created: m.activity_project_created,
		member_added: m.activity_member_added,
		member_removed: m.activity_member_removed,
		member_left: m.activity_member_left,
		role_changed: m.activity_role_changed,
		member_role_changed: m.activity_role_changed,
		ownership_transferred: m.activity_ownership_transferred,
		project_renamed: m.activity_project_renamed
	};
	/** A support access event (#335) says so: who joined, and that it ended. */
	const SUPPORT: Record<string, () => string> = {
		member_added: m.activity_support_granted,
		member_removed: m.activity_support_ended,
		member_role_changed: m.activity_support_role_changed
	};
	const eventLabel = (e: ProjectEvent) =>
		(e.support_expires_at && Object.hasOwn(SUPPORT, e.event)
			? SUPPORT[e.event]
			: Object.hasOwn(EVENTS, e.event)
				? EVENTS[e.event]
				: null)?.() ?? title(e.event);
	// Someone no longer a member: the start of their ID tells former members apart.
	const who = (id: string | null) =>
		id ? names.get(id) || m.activity_former_member({ id: id.slice(0, 8) }) : '';

	const COLUMNS: Column<ProjectEvent>[] = [
		{ id: 'when', label: m.activity_col_when(), width: 150, format: (e) => when(e.occurred_at) },
		{ id: 'event', label: m.activity_col_event(), width: 180, format: eventLabel },
		{ id: 'member', label: m.proj_col_member(), format: (e) => who(e.target_user_id) },
		{
			id: 'role',
			label: m.common_role(),
			from: 'sm',
			width: 160,
			format: (e) =>
				[e.old_role, e.new_role]
					.filter(Boolean)
					.map((r) => roleLabel(r!))
					.join(' → ')
		},
		{
			id: 'by',
			label: m.activity_col_by(),
			from: 'md',
			width: 180,
			format: (e) => (e.actor_user_id ? who(e.actor_user_id) : (e.actor_operator ?? ''))
		},
		{ id: 'reason', label: m.common_reason(), from: 'lg', format: (e) => e.reason ?? '' }
	];
</script>

{#if !data.project.ok}
	<Unavailable why={data.project.why} />
{:else if !manager || (data.history && !data.history.ok)}
	<Unavailable
		why={data.history && !data.history.ok && data.history.why !== 'refused'
			? data.history.why
			: 'refused'}
		title={m.nav_activity()}
		{breadcrumbs}
	/>
{:else}
	<Page title={m.nav_activity()} {breadcrumbs}>
		<Table
			label={m.activity_table_label()}
			columns={COLUMNS}
			rows={events}
			key={(e: ProjectEvent & { id?: number }) => String(e.id ?? e.occurred_at + e.event)}
		>
			{#snippet empty()}<EmptyState title={m.activity_empty()} class="py-4" />{/snippet}
		</Table>
	</Page>
{/if}
