<script lang="ts">
	import {
		Button,
		DataTable,
		Icon,
		listKeys,
		Section,
		StateMark,
		type DataTableColumn
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { eligibility, NEED, status } from '#lib/components/project/eligibility.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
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
		text: string;
		href: string | null;
		action: string | null;
	}

	// Only what applies to this person now, most pressing first.
	const steps = $derived.by(() => {
		const list: Step[] = [];
		if (pending)
			list.push({
				head: `${pending} pending invitation${pending === 1 ? '' : 's'}`,
				text: 'Review and accept the Projects you were invited to.',
				href: resolve('/invitations'),
				action: 'Review invitations'
			});
		if (!projects.length)
			list.push({
				head: 'You aren’t in any Project yet',
				text: 'A Project gives you access to run work. Ask a platform administrator to create one for you, or a Project’s Owner to invite you.',
				href: resolve('/invitations'),
				action: 'Join with an invitation link'
			});
		else
			list.push({
				head: 'Connect your computer',
				text: 'Install Nest, sign in from the command line and choose your Project.',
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
				head: `${labelOf(p, projects)} can’t run work yet`,
				text: `It needs ${needs.join(', ')}. A platform administrator sets these up.`,
				href: resolve('/projects/[id]', { id: p.id }),
				action: 'Open the Project'
			});
		}
		if (shell.admin)
			list.push({
				head: 'Platform administration',
				text: 'Create Projects, set up where they run, and look up users.',
				href: resolve('/admin'),
				action: 'Open Platform'
			});
		return list;
	});

	const columns: DataTableColumn<Project>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, cell: nameCell },
		{ id: 'role', label: 'Your role', width: 110, format: (p) => title(p.role) },
		{ id: 'status', label: 'On this Controller', cell: statusCell },
		{ id: 'created', label: 'Created', align: 'end', format: (p) => day(p.created_at) }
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
			<Section title="Your projects" id="yours-h">
				{#snippet actions()}
					<Button variant="link" href={resolve('/projects')}>
						All projects ({projects.length})
					</Button>
				{/snippet}
				<DataTable
					label="Your projects"
					{columns}
					rows={projects.slice(0, 8)}
					key={(p) => p.id}
					href={(p) => resolve('/projects/[id]', { id: p.id })}
					rowLabel={(p) => labelOf(p, projects)}
					{@attach listKeys()}
				/>
			</Section>
		{/if}
	</Page>
{/if}
