<script lang="ts">
	import { Button, EmptyState, hint, Input, Label, Section } from '@cerulean-works/ui';
	import type { Snippet } from 'svelte';
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, q } from '#lib/api.ts';
	import { adminChange } from '#lib/components/admin/admin.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Rich from '#lib/components/Rich.svelte';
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
	import { m } from '#lib/paraglide/messages.js';
	import type { AdminLimits, LimitName, Platform } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const view = $derived(data.limits);

	type Row = (typeof LIMITS)[number];
	type ProjectRow = AdminLimits['projects'][number];
	const PROJECT_COLUMNS: Column<ProjectRow>[] = [
		{ id: 'name', label: m.common_project(), minWidth: 160, format: (p) => p.name },
		{
			id: 'limits',
			label: m.limits_col_limits_set(),
			align: 'end',
			format: (p) => String(p.limits)
		},
		{
			id: 'changed',
			label: m.limits_col_last_changed(),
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
		{ id: 'limit', label: m.limits_col_limit(), minWidth: 130, cell: limitCell },
		{
			id: 'ceiling',
			label: m.limits_col_ceiling(),
			width: 110,
			format: (r) => {
				const c = ceilingOf(v.ceilings, platform.id, r.name);
				return c ? formatLimit(r.name, c.value) : m.common_none();
			}
		},
		{
			id: 'deployment',
			label: m.limits_source_deployment(),
			from: 'sm',
			width: 110,
			format: (r) =>
				v.deployment[r.name] === null ? m.common_none() : formatLimit(r.name, v.deployment[r.name])
		},
		{
			id: 'changed',
			label: m.limits_col_last_changed(),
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
			m.limits_ceiling_set_done({
				platform: editing.platform.display_name,
				limit: labelOfLimit(editing.name).toLowerCase(),
				value: formatLimit(editing.name, typedCheck.value)
			})
		);
	}

	async function clear(reason: string) {
		if (!editing) return;
		await send(
			null,
			reason,
			m.limits_ceiling_cleared_done({
				platform: editing.platform.display_name,
				limit: labelOfLimit(editing.name).toLowerCase()
			})
		);
	}

	const editingLabel = $derived(editing ? labelOfLimit(editing.name) : '');
</script>

{#snippet limitCell(r: Row)}
	<span class="min-w-0 truncate" {@attach hint(r.gloss)}>{r.label}</span>
{/snippet}

<Page
	title={m.nav_usage_limits()}
	breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}
>
	{#if view}
		<div class="grid max-w-2xl gap-2 text-body text-muted-foreground">
			<p><Rich message={m.limits_intro_ceiling} code={{ setting: 'NEST_LIMIT_*' }} /></p>
			<p>{m.limits_intro_lowering()}</p>
		</div>
		{#if view.admission_policy === 'slurm'}
			<Notice class="mt-4 max-w-2xl">
				<Rich
					message={m.limits_slurm_policy_admin}
					code={{ setting: 'NEST_ADMISSION_POLICY=slurm' }}
				/>
			</Notice>
		{/if}

		{#each view.platforms as platform (platform.id)}
			{#snippet actionsCell(r: Row)}
				{@const c = ceilingOf(view.ceilings, platform.id, r.name)}
				<Button
					variant="ghost"
					size="xs"
					aria-label={m.limits_ceiling_set_aria({
						limit: r.label.toLowerCase(),
						platform: platform.display_name
					})}
					onclick={() => {
						open(view, platform, r.name);
						editOpen = true;
					}}>{c ? m.limits_change() : m.limits_set()}</Button
				>
				{#if c}
					<Button
						variant="ghost"
						size="xs"
						aria-label={m.limits_ceiling_clear_aria({
							limit: r.label.toLowerCase(),
							platform: platform.display_name
						})}
						onclick={() => {
							open(view, platform, r.name);
							clearOpen = true;
						}}>{m.common_clear()}</Button
					>
				{/if}
			{/snippet}
			<Section
				title={platformName(platform)}
				count={platform.slug}
				id={`ceilings-${platform.slug}`}
			>
				<Table
					label={m.limits_ceilings_on({ platform: platform.display_name })}
					columns={columnsFor(view, platform, actionsCell)}
					rows={LIMITS}
					key={(r) => r.name}
				/>
			</Section>
		{:else}
			<EmptyState title={m.limits_no_platform()} />
		{/each}

		<Section title={m.limits_projects_own()} id="limits-projects">
			<Table
				label={m.limits_projects_own()}
				columns={PROJECT_COLUMNS}
				rows={view.projects}
				key={(p) => p.id}
				href={(p) => resolve('/admin/projects/[id]', { id: p.id })}
				rowLabel={(p) => p.name}
			>
				{#snippet empty()}
					<EmptyState title={m.limits_no_project_own()} class="py-4" />
				{/snippet}
			</Table>
		</Section>
	{/if}
</Page>

{#if editing}
	<ActionDialog
		bind:open={editOpen}
		title={m.limits_ceiling_edit_title({
			limit: editingLabel,
			platform: editing.platform.display_name
		})}
		description={m.limits_ceiling_edit_description()}
		submit={m.limits_ceiling_save()}
		run={save}
		reason=""
		ready={!!typedCheck && !('error' in typedCheck)}
	>
		<div class="grid gap-1.5">
			<Label for="ceiling-value"
				>{isWalltime(editing.name)
					? m.limits_label_minutes({ label: m.limits_col_ceiling() })
					: m.limits_col_ceiling()}</Label
			>
			<Input
				id="ceiling-value"
				inputmode="numeric"
				bind:value={typed}
				autocomplete="off"
				aria-describedby="ceiling-help"
			/>
			<p id="ceiling-help" class="text-small text-muted-foreground">
				{typed && typedCheck && 'error' in typedCheck ? typedCheck.error : m.limits_whole_hint()}
			</p>
		</div>
	</ActionDialog>
	<ActionDialog
		bind:open={clearOpen}
		title={m.limits_ceiling_clear_title({
			limit: editingLabel.toLowerCase(),
			platform: editing.platform.display_name
		})}
		description={m.limits_ceiling_clear_description()}
		submit={m.limits_ceiling_clear()}
		run={clear}
		reason=""
		danger
	/>
{/if}
