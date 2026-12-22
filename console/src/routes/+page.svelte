<script lang="ts">
	import { Button, Icon, Section, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { eligibility, NEED, status } from '#lib/components/project/eligibility.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, title } from '#lib/messages.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const projects = $derived(shell.projects);
	const pending = $derived(shell.invitations ?? 0);
	const who = $derived(shell.session);
	const greeting = $derived(who.display_name ? `Welcome, ${who.display_name}` : 'Welcome to Nest');

	interface Step {
		head: string;
		href: string;
		action: string;
	}

	// Only what applies to this person now, most pressing first: one line each.
	const steps = $derived.by(() => {
		const list: Step[] = [];
		if (pending)
			list.push({
				head: `${pending} pending invitation${pending === 1 ? '' : 's'}`,
				href: resolve('/invitations'),
				action: 'Review invitations'
			});
		if (!projects.length)
			list.push({
				head: 'You aren’t in any project yet',
				href: resolve('/invitations'),
				action: 'Join with an invitation link'
			});
		else
			list.push({
				head: 'Connect your computer',
				href: resolve('/connect'),
				action: 'Open the setup steps'
			});
		for (const p of projects) {
			if (!MANAGERS.includes(p.role)) continue;
			const e = eligibility(data.connect, p.id);
			if (!e.known || e.eligible) continue;
			const needs = e.reasons.filter((r) => r !== 'role').map((r) => NEED[r] ?? 'a requirement');
			if (!needs.length) continue;
			list.push({
				head: `${labelOf(p, projects)} needs ${needs.join(', ')}`,
				href: resolve('/projects/[id]', { id: p.id }),
				action: 'Open the project'
			});
		}
		return list;
	});

	const columns: Column<Project>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, cell: nameCell },
		{ id: 'role', label: 'Your role', width: 110, format: (p) => title(p.role) },
		{ id: 'status', label: 'On this controller', from: 'sm', cell: statusCell },
		{ id: 'created', label: 'Created', from: 'sm', align: 'end', format: (p) => day(p.created_at) }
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
		<Section title="Next steps" id="next-h">
			<ul class="grid">
				{#each steps as step (step.head)}
					<li class="flex h-11 items-center gap-3 border-b border-divider last:border-b-0">
						<p class="min-w-0 flex-1 truncate text-body">{step.head}</p>
						<!-- Each step's href is built with resolve() above. -->
						<Button variant="link" class="flex-none" href={step.href}>
							{step.action}
							<Icon name="arrow-right" size="sm" />
						</Button>
					</li>
				{/each}
			</ul>
		</Section>

		{#if projects.length}
			<Section title="Your projects" id="yours-h">
				{#snippet actions()}
					<Button variant="link" href={resolve('/projects')}>
						All projects ({projects.length})
					</Button>
				{/snippet}
				<Table
					label="Your projects"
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
