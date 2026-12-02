<script lang="ts">
	import ArrowRightIcon from '@lucide/svelte/icons/arrow-right';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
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

	const COLUMNS: Column[] = [
		{ id: 'name', label: 'Project', fill: true },
		{ id: 'role', label: 'Your role' },
		{ id: 'status', label: 'On this Controller', from: 'sm' },
		{ id: 'created', label: 'Created', align: 'end', from: 'md' }
	];
</script>

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Home" width="narrow">
		<p class="text-[20px] leading-[1.2] font-medium tracking-[-0.01em]">{greeting}</p>

		<Section title="Next steps" id="next-h">
			<ul class="grid gap-px">
				{#each steps as step (step.head)}
					<li class="flex items-start gap-3 border-b border-divider py-3 last:border-b-0">
						<span class="mt-1.5 size-1.5 flex-none rounded-full bg-nest" aria-hidden="true"></span>
						<div class="min-w-0 flex-1">
							<p class="text-[13px] font-medium">{step.head}</p>
							<p class="mt-0.5 text-[13px] text-muted-foreground">{step.text}</p>
						</div>
						{#if step.href && step.action}
							<!-- Each step's href is built with resolve() above. -->
							<!-- eslint-disable svelte/no-navigation-without-resolve -->
							<a
								href={step.href}
								class="inline-flex flex-none items-center gap-1 self-center rounded-sm text-[13px] text-link underline-offset-3 outline-none hover:underline focus-visible:ring-3 focus-visible:ring-ring/50"
							>
								{step.action}
								<ArrowRightIcon class="size-3.5" aria-hidden="true" />
							</a>
							<!-- eslint-enable svelte/no-navigation-without-resolve -->
						{/if}
					</li>
				{/each}
			</ul>
		</Section>

		{#if projects.length}
			<Section title="Your projects" id="yours-h">
				{#snippet action()}
					<a
						href={resolve('/projects')}
						class="rounded-sm text-[13px] text-link underline-offset-3 outline-none hover:underline focus-visible:ring-3 focus-visible:ring-ring/50"
						>All projects ({projects.length})</a
					>
				{/snippet}
				<DataTable
					label="Your projects"
					columns={COLUMNS}
					rows={projects.slice(0, 8)}
					key={(p: Project) => p.id}
				>
					{#snippet cell(p: Project, col: string)}
						{#if col === 'name'}
							<a href={resolve('/projects/[id]', { id: p.id })} class={[ROW_LINK, 'font-medium']}
								>{labelOf(p, projects)}</a
							>
						{:else if col === 'role'}
							{title(p.role)}
						{:else if col === 'status'}
							{@const s = status(eligibility(data.connect, p.id))}
							<Status tone={s.tone}>{s.text}</Status>
						{:else}
							{day(p.created_at)}
						{/if}
					{/snippet}
				</DataTable>
			</Section>
		{/if}
	</Page>
{/if}
