<script lang="ts">
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, q } from '#lib/api.ts';
	import { adminChange } from '#lib/components/admin/admin.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import DataTable, { type Column, ROW_LINK } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import Section from '#lib/components/Section.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
	import {
		ceilingOf,
		formatLimit,
		isWalltime,
		labelOfLimit,
		LIMITS,
		parseLimit,
		typedOf
	} from '#lib/limits.ts';
	import { when } from '#lib/messages.ts';
	import type { AdminLimits, LimitName, Platform } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const view = $derived(data.limits);

	type Row = (typeof LIMITS)[number];
	const COLUMNS: Column[] = [
		{ id: 'limit', label: 'Limit', fill: true },
		{ id: 'ceiling', label: 'Ceiling' },
		{ id: 'deployment', label: 'This Nest', from: 'sm' },
		{ id: 'changed', label: 'Last changed', from: 'lg' },
		{ id: 'actions', label: 'Actions', quiet: true }
	];
	const PROJECT_COLUMNS: Column[] = [
		{ id: 'name', label: 'Project', fill: true },
		{ id: 'limits', label: 'Limits set', align: 'end' },
		{ id: 'changed', label: 'Last changed', from: 'sm' }
	];

	interface Editing {
		platform: Platform;
		name: LimitName;
		version: number;
	}
	let editing = $state<Editing | null>(null);
	let editOpen = $state(false);
	let clearOpen = $state(false);
	let typed = $state('');

	function open(v: AdminLimits, platform: Platform, name: LimitName) {
		const current = ceilingOf(v.ceilings, platform.id, name);
		editing = { platform, name, version: current?.version ?? 0 };
		typed = typedOf(name, current?.value);
	}

	const typedCheck = $derived(
		editing && view ? parseLimit(editing.name, typed, view.max_values[editing.name], null) : null
	);

	async function send(value: number | null, reason: string, done: string) {
		const current = editing;
		if (!current) return;
		const { platform, name, version } = current;
		try {
			await adminChange(
				`/api/admin/platforms/${q(platform.slug)}/ceilings`,
				{ limit: name, value, expected_version: version, reason },
				done
			);
		} catch (failure) {
			const cause = (failure as Error).cause;
			if (cause instanceof ApiError && cause.status === 409) {
				await invalidateAll();
				if (view) current.version = ceilingOf(view.ceilings, platform.id, name)?.version ?? 0;
			}
			throw failure;
		}
	}

	async function save(reason: string) {
		if (!editing || !typedCheck) return;
		if ('error' in typedCheck) throw new Error(typedCheck.error);
		await send(
			typedCheck.value,
			reason,
			`${editing.platform.display_name}: ceiling of ${labelOfLimit(editing.name).toLowerCase()} set to ${formatLimit(editing.name, typedCheck.value)}.`
		);
	}

	async function clear(reason: string) {
		if (!editing) return;
		await send(
			null,
			reason,
			`${editing.platform.display_name}: ceiling of ${labelOfLimit(editing.name).toLowerCase()} cleared.`
		);
	}

	const editingLabel = $derived(editing ? labelOfLimit(editing.name) : '');
</script>

<Page title="Usage limits" trail={[{ label: 'Platform', href: resolve('/admin') }]}>
	{#if view}
		<div class="mb-6 grid max-w-[44rem] gap-2 text-[13px] text-muted-foreground">
			<p>
				A ceiling is the most any Project may use on a Platform. Project Owners and Admins set their
				own limits up to it; admission applies the smallest of the Project’s value, the ceiling and
				this Nest’s own setting (<code>NEST_LIMIT_*</code>).
			</p>
			<p>
				Lowering a ceiling keeps Projects’ stored values and stops no running work: it only refuses
				new work above it. Every change is recorded in the security audit log with your reason.
			</p>
		</div>
		{#if view.admission_policy === 'slurm'}
			<div class="mb-6 max-w-[44rem]">
				<Callout
					>This Nest leaves its own compute quotas to Slurm (<code>NEST_ADMISSION_POLICY=slurm</code
					>). Ceilings and Projects’ own limits still apply.</Callout
				>
			</div>
		{/if}

		{#each view.platforms as platform (platform.id)}
			<Section title={platform.display_name} id={`ceilings-${platform.slug}`} lead={platform.slug}>
				<DataTable
					label={`Ceilings on ${platform.display_name}`}
					columns={COLUMNS}
					rows={LIMITS as Row[]}
					key={(r: Row) => r.name}
				>
					{#snippet cell(r: Row, col: string)}
						{@const c = ceilingOf(view.ceilings, platform.id, r.name)}
						{#if col === 'limit'}
							<span>{r.label}</span>
							<span class="block text-xs text-muted-foreground">{r.gloss}</span>
						{:else if col === 'ceiling'}
							{#if c}{formatLimit(r.name, c.value)}{:else}<span class="text-muted-foreground"
									>None</span
								>{/if}
						{:else if col === 'deployment'}
							<span class="text-muted-foreground"
								>{view.deployment[r.name] === null
									? 'None'
									: formatLimit(r.name, view.deployment[r.name])}</span
							>
						{:else if col === 'changed'}
							<span class="text-muted-foreground">{c ? when(c.updated_at) : '—'}</span>
						{:else}
							<div class="flex justify-end gap-1">
								<Button
									variant="ghost"
									size="sm"
									class="relative z-10"
									aria-label={`Set the ceiling of ${r.label.toLowerCase()} on ${platform.display_name}`}
									onclick={() => {
										open(view, platform, r.name);
										editOpen = true;
									}}>{c ? 'Change' : 'Set'}</Button
								>
								{#if c}
									<Button
										variant="ghost"
										size="sm"
										class="relative z-10"
										aria-label={`Clear the ceiling of ${r.label.toLowerCase()} on ${platform.display_name}`}
										onclick={() => {
											open(view, platform, r.name);
											clearOpen = true;
										}}>Clear</Button
									>
								{/if}
							</div>
						{/if}
					{/snippet}
				</DataTable>
			</Section>
		{:else}
			<p class="text-[13px] text-muted-foreground">No HPC Platform is registered yet.</p>
		{/each}

		<Section
			title="Projects with their own limits"
			id="limits-projects"
			lead="Their Owners and Admins set these on the Project’s Usage limits page."
		>
			<DataTable
				label="Projects with their own limits"
				columns={PROJECT_COLUMNS}
				rows={view.projects}
				key={(p) => p.id}
			>
				{#snippet cell(p, col)}
					{#if col === 'name'}
						<a class={ROW_LINK} href={resolve('/admin/projects/[id]', { id: p.id })}>{p.name}</a>
					{:else if col === 'limits'}
						{p.limits}
					{:else}
						<span class="text-muted-foreground">{when(p.updated_at)}</span>
					{/if}
				{/snippet}
				{#snippet empty()}No Project has set limits of its own.{/snippet}
			</DataTable>
		</Section>
	{/if}
</Page>

{#if editing}
	<ActionDialog
		bind:open={editOpen}
		title={`${editingLabel}: ceiling on ${editing.platform.display_name}`}
		description="Projects can’t set more than this on this Platform. Work already queued or running keeps going."
		submit="Save ceiling"
		run={save}
		reason=""
		ready={!!typedCheck && !('error' in typedCheck)}
	>
		<div class="grid gap-1.5">
			<Label for="ceiling-value">Ceiling{isWalltime(editing.name) ? ' (minutes)' : ''}</Label>
			<Input
				id="ceiling-value"
				inputmode="numeric"
				bind:value={typed}
				autocomplete="off"
				aria-describedby="ceiling-help"
			/>
			<p id="ceiling-help" class="text-xs text-muted-foreground">
				{typed && typedCheck && 'error' in typedCheck
					? typedCheck.error
					: 'A whole number, 1 or more.'}
			</p>
		</div>
	</ActionDialog>
	<ActionDialog
		bind:open={clearOpen}
		title={`Clear the ceiling of ${editingLabel.toLowerCase()} on ${editing.platform.display_name}?`}
		description="Projects may then set any value up to this Nest’s own limit on this Platform."
		submit="Clear ceiling"
		run={clear}
		reason=""
		danger
	/>
{/if}
