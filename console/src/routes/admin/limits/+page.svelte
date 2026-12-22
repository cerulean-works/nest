<script lang="ts">
	import { Button, EmptyState, hint, Input, Label, Section } from '@cerulean-works/ui';
	import type { Snippet } from 'svelte';
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, q } from '#lib/api.ts';
	import { adminChange } from '#lib/components/admin/admin.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import {
		ceilingOf,
		formatLimit,
		isWalltime,
		labelOfLimit,
		LIMITS,
		parseLimit,
		typedOf
	} from '#lib/limits.ts';
	import { platformName, when } from '#lib/messages.ts';
	import type { AdminLimits, LimitName, Platform } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const view = $derived(data.limits);

	type Row = (typeof LIMITS)[number];
	type ProjectRow = AdminLimits['projects'][number];
	const PROJECT_COLUMNS: Column<ProjectRow>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, format: (p) => p.name },
		{ id: 'limits', label: 'Limits set', align: 'end', format: (p) => String(p.limits) },
		{
			id: 'changed',
			label: 'Last changed',
			from: 'sm',
			width: 170,
			format: (p) => when(p.updated_at)
		}
	];
	/** One Platform's table: each row reads and changes that Platform's ceiling. */
	const columnsFor = (
		v: AdminLimits,
		platform: Platform,
		actionsCell: Snippet<[Row]>
	): Column<Row>[] => [
		{ id: 'limit', label: 'Limit', minWidth: 130, cell: limitCell },
		{
			id: 'ceiling',
			label: 'Ceiling',
			width: 110,
			format: (r) => {
				const c = ceilingOf(v.ceilings, platform.id, r.name);
				return c ? formatLimit(r.name, c.value) : 'None';
			}
		},
		{
			id: 'deployment',
			label: 'This Nest',
			from: 'sm',
			width: 110,
			format: (r) =>
				v.deployment[r.name] === null ? 'None' : formatLimit(r.name, v.deployment[r.name])
		},
		{
			id: 'changed',
			label: 'Last changed',
			from: 'lg',
			width: 170,
			format: (r) => {
				const c = ceilingOf(v.ceilings, platform.id, r.name);
				return c ? when(c.updated_at) : '';
			}
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 110, cell: actionsCell }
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

{#snippet limitCell(r: Row)}
	<span class="min-w-0 truncate" {@attach hint(r.gloss)}>{r.label}</span>
{/snippet}

<Page title="Limits" breadcrumbs={[{ label: 'Platform', href: resolve('/admin') }]}>
	{#if view}
		<div class="grid max-w-2xl gap-2 text-body text-muted-foreground">
			<p>
				A ceiling is the most any project may use on a platform. Project Owners and Admins set their
				own limits up to it; admission applies the smallest of the project’s value, the ceiling and
				this Nest’s own setting (<code class="font-mono text-small">NEST_LIMIT_*</code>).
			</p>
			<p>
				Lowering a ceiling keeps projects’ stored values and stops no running work: it only refuses
				new work above it. Every change is recorded in the security audit log with your reason.
			</p>
		</div>
		{#if view.admission_policy === 'slurm'}
			<Notice class="mt-4 max-w-2xl">
				This Nest leaves its own compute quotas to Slurm (<code class="font-mono text-small"
					>NEST_ADMISSION_POLICY=slurm</code
				>). Ceilings and projects’ own limits still apply.
			</Notice>
		{/if}

		{#each view.platforms as platform (platform.id)}
			{#snippet actionsCell(r: Row)}
				{@const c = ceilingOf(view.ceilings, platform.id, r.name)}
				<!-- Shown on the row's hover or focus, always on touch, as every row's actions. -->
				<span
					class="flex items-center gap-1 opacity-0 group-hover/row:opacity-100 focus-within:opacity-100 pointer-coarse:opacity-100"
				>
					<Button
						variant="ghost"
						size="xs"
						aria-label={`Set the ceiling of ${r.label.toLowerCase()} on ${platform.display_name}`}
						onclick={() => {
							open(view, platform, r.name);
							editOpen = true;
						}}>{c ? 'Change' : 'Set'}</Button
					>
					{#if c}
						<Button
							variant="ghost"
							size="xs"
							aria-label={`Clear the ceiling of ${r.label.toLowerCase()} on ${platform.display_name}`}
							onclick={() => {
								open(view, platform, r.name);
								clearOpen = true;
							}}>Clear</Button
						>
					{/if}
				</span>
			{/snippet}
			<Section
				title={platformName(platform)}
				count={platform.slug}
				id={`ceilings-${platform.slug}`}
			>
				<Table
					label={`Ceilings on ${platform.display_name}`}
					columns={columnsFor(view, platform, actionsCell)}
					rows={LIMITS}
					key={(r) => r.name}
				/>
			</Section>
		{:else}
			<EmptyState title="No HPC platform is registered yet" />
		{/each}

		<Section title="Projects with their own limits" id="limits-projects">
			<Table
				label="Projects with their own limits"
				columns={PROJECT_COLUMNS}
				rows={view.projects}
				key={(p) => p.id}
				href={(p) => resolve('/admin/projects/[id]', { id: p.id })}
				rowLabel={(p) => p.name}
			>
				{#snippet empty()}
					<EmptyState title="No project has set limits of its own" class="py-4" />
				{/snippet}
			</Table>
		</Section>
	{/if}
</Page>

{#if editing}
	<ActionDialog
		bind:open={editOpen}
		title={`${editingLabel}: ceiling on ${editing.platform.display_name}`}
		description="Projects can’t set more than this on this platform. Work already queued or running keeps going."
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
			<p id="ceiling-help" class="text-small text-muted-foreground">
				{typed && typedCheck && 'error' in typedCheck
					? typedCheck.error
					: 'A whole number, 1 or more.'}
			</p>
		</div>
	</ActionDialog>
	<ActionDialog
		bind:open={clearOpen}
		title={`Clear the ceiling of ${editingLabel.toLowerCase()} on ${editing.platform.display_name}?`}
		description="Projects may then set any value up to this Nest’s own limit on this platform."
		submit="Clear ceiling"
		run={clear}
		reason=""
		danger
	/>
{/if}
