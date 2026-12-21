<script lang="ts">
	import { Button, EmptyState, StateMark } from '@cerulean-works/ui';
	import { post, q, type Shell } from '#lib/api.ts';
	import { byState, reach, stateOf, type ApiToken } from '#lib/api-tokens.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import CreateTokenDialog from '#lib/components/account/CreateTokenDialog.svelte';
	import RotateTokenDialog from '#lib/components/account/RotateTokenDialog.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import { day, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const tokens = $derived([...data.tokens].sort(byState));
	const projectName = (id: string) => {
		const p = shell.projects.find((x) => x.id === id);
		return p ? labelOf(p, shell.projects) : undefined;
	};

	const COLUMNS: Column<ApiToken>[] = [
		{ id: 'name', label: 'Token', minWidth: 200, cell: nameCell },
		{ id: 'state', label: 'Status', from: 'sm', width: 130, cell: stateCell },
		{
			id: 'used',
			label: 'Last used',
			from: 'md',
			width: 130,
			format: (t) => (t.last_used_at ? when(t.last_used_at) : 'Never')
		},
		{
			id: 'expires',
			label: 'Expires',
			from: 'sm',
			align: 'end',
			width: 110,
			format: (t) => day(t.expires_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 130, cell: actions }
	];

	let creating = $state(false);
	let acting = $state<ApiToken | null>(null);
	let rotateOpen = $state(false);
	let revokeOpen = $state(false);
</script>

{#snippet nameCell(t: ApiToken)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{t.name}</span>
		<span class="text-muted-foreground">
			<span class="font-mono text-small">{t.prefix}…</span> · {reach(t, projectName)}
		</span>
	</span>
{/snippet}

{#snippet stateCell(t: ApiToken)}
	{@const s = stateOf(t)}
	<StateMark state={s.tone} label={s.text} />
{/snippet}

{#snippet actions(t: ApiToken)}
	{#if t.state === 'active'}
		<span class="flex gap-1">
			<Button
				size="xs"
				variant="ghost"
				aria-label="Rotate {t.name}"
				onclick={() => {
					acting = t;
					rotateOpen = true;
				}}>Rotate</Button
			>
			<Button
				size="xs"
				variant="ghost"
				class="text-destructive"
				aria-label="Revoke {t.name}"
				onclick={() => {
					acting = t;
					revokeOpen = true;
				}}>Revoke</Button
			>
		</span>
	{/if}
{/snippet}

<Page title="API tokens">
	{#snippet actions()}
		<Button size="sm" variant="primary" icon="plus" onclick={() => (creating = true)}>
			New token
		</Button>
	{/snippet}
	<Table label="Your API tokens" columns={COLUMNS} rows={tokens} key={(t) => t.id}>
		{#snippet empty()}
			<EmptyState
				icon="key-round"
				title="No API tokens"
				description="A token lets a service read GPU usage you can see."
				class="py-8"
			/>
		{/snippet}
	</Table>
</Page>

<CreateTokenDialog bind:open={creating} projects={shell.projects} admin={shell.admin} />
{#if acting}
	<RotateTokenDialog bind:open={rotateOpen} token={acting} />
	<ActionDialog
		bind:open={revokeOpen}
		title="Revoke {acting.name}?"
		description="Services using it are refused from their next request. This can’t be undone."
		submit="Revoke token"
		danger
		run={() =>
			change(() => post(`/api/account/api-tokens/${q(acting!.id)}/revoke`), 'Token revoked.')}
	/>
{/if}
