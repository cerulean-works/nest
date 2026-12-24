<script lang="ts">
	import { Button, Icon, Section, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { eligibility, need, status } from '#lib/components/project/eligibility.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const projects = $derived(shell.projects);
	const pending = $derived(shell.invitations ?? 0);
	const who = $derived(shell.session);
	const greeting = $derived(
		who.display_name ? m.home_welcome_name({ name: who.display_name }) : m.home_welcome()
	);

	/** A Project role in words; one this Console doesn't know, as the server names it. */
	const ROLES: Record<string, () => string> = {
		owner: m.role_owner,
		admin: m.role_admin,
		member: m.role_member,
		viewer: m.role_viewer
	};
	const roleLabel = (role: string) => (Object.hasOwn(ROLES, role) ? ROLES[role]() : role);

	interface Step {
		head: string;
		text: string;
		href: string | null;
		action: string | null;
	}

	// Only what applies to this person now, most pressing first.
	const steps = $derived.by(() => {
		const list: Step[] = [];
		if (pending)
			list.push({
				head: (pending === 1 ? m.home_invitations_one : m.home_invitations_other)({
					count: String(pending)
				}),
				text: m.home_invitations_text(),
				href: resolve('/invitations'),
				action: m.home_invitations_action()
			});
		if (!projects.length)
			list.push({
				head: m.home_no_project_head(),
				text: m.home_no_project_text(),
				href: resolve('/invitations'),
				action: m.home_no_project_action()
			});
		else
			list.push({
				head: m.home_connect_head(),
				text: m.home_connect_text(),
				href: resolve('/connect'),
				action: m.home_connect_action()
			});
		for (const p of projects) {
			if (!MANAGERS.includes(p.role)) continue;
			const e = eligibility(data.connect, p.id);
			if (!e.known || e.eligible) continue;
			const needs = e.reasons.filter((r) => r !== 'role').map(need);
			if (!needs.length) continue;
			list.push({
				head: m.home_cannot_run_head({ project: labelOf(p, projects) }),
				text: m.home_cannot_run_text({ needs: needs.join(m.home_list_separator()) }),
				href: resolve('/projects/[id]', { id: p.id }),
				action: m.home_open_project()
			});
		}
		if (shell.admin)
			list.push({
				head: m.home_admin_head(),
				text: m.home_admin_text(),
				href: resolve('/admin'),
				action: m.home_admin_action()
			});
		return list;
	});

	const columns: Column<Project>[] = [
		{ id: 'name', label: m.common_project(), minWidth: 160, cell: nameCell },
		{ id: 'role', label: m.home_col_role(), width: 110, format: (p) => roleLabel(p.role) },
		{ id: 'status', label: m.home_col_status(), from: 'sm', cell: statusCell },
		{
			id: 'created',
			label: m.home_col_created(),
			from: 'md',
			align: 'end',
			format: (p) => day(p.created_at)
		}
	];
</script>

{#snippet nameCell(p: Project)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{labelOf(p, projects)}</span>
{/snippet}

{#snippet statusCell(p: Project)}
	{@const s = status(eligibility(data.connect, p.id))}
	<StateMark state={s.state} label={s.text} />
{/snippet}

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<!-- The greeting is the page's name: the sidebar already says this is Home. -->
	<Page title={greeting} width="narrow">
		<Section title={m.home_next_steps()} id="next-h">
			<ul class="grid">
				{#each steps as step (step.head)}
					<li class="flex items-start gap-3 border-b border-divider py-3 last:border-b-0">
						<span class="mt-2 size-1.5 flex-none rounded-full bg-primary" aria-hidden="true"></span>
						<div class="min-w-0 flex-1 text-body">
							<p class="font-medium">{step.head}</p>
							<p class="text-muted-foreground">{step.text}</p>
						</div>
						{#if step.href && step.action}
							<!-- Each step's href is built with resolve() above. -->
							<Button variant="link" class="flex-none self-center" href={step.href}>
								{step.action}
								<Icon name="arrow-right" size="sm" />
							</Button>
						{/if}
					</li>
				{/each}
			</ul>
		</Section>

		{#if projects.length}
			<Section title={m.nav_your_projects()} id="yours-h">
				{#snippet actions()}
					<Button variant="link" href={resolve('/projects')}>
						{m.home_all_projects({ count: String(projects.length) })}
					</Button>
				{/snippet}
				<Table
					label={m.nav_your_projects()}
					{columns}
					rows={projects.slice(0, 8)}
					key={(p) => p.id}
					href={(p) => resolve('/projects/[id]', { id: p.id })}
					rowLabel={(p) => labelOf(p, projects)}
				/>
			</Section>
		{/if}
	</Page>
{/if}
