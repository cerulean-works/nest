<script lang="ts">
	import { Button, getSidebar, hint, Icon } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';

	interface Props {
		shell: Shell;
	}

	let { shell }: Props = $props();

	const sidebar = getSidebar();
	const route = $derived(page.route.id);
	/** The Project in view: it opens in place in the list, its pages one step in (Flock's D169). */
	const open = $derived(route?.startsWith('/projects/[id]') ? page.params.id : null);

	const SHOWN = 12;
	let showAll = $state(false);
	const shown = $derived(showAll ? shell.projects : shell.projects.slice(0, SHOWN));
	// A Project past the first twelve still opens in place when it is the one in view.
	const hidden = $derived(
		open && !shown.some((p) => p.id === open) ? shell.projects.find((p) => p.id === open) : null
	);

	// The ui Sidebar's row: 28px of body text, led by a 24px slot with its 16px icon centred, so
	// icons and labels each start on one edge. Nested rows step in by one slot, under their parent's
	// label. The current row is the sidebar's grey, as the places above it.
	const ITEM =
		'flex h-7 items-center gap-2 rounded-md px-1 text-body text-sidebar-foreground hover:bg-sidebar-accent aria-[current=page]:bg-sidebar-accent aria-[current=page]:font-medium [&_svg]:text-muted-foreground [&>svg]:mx-1';
	// A section's label, small and muted, on the rows' label edge.
	const SECTION = 'group/section mt-5 flex h-7 items-center gap-0.5 pr-0.5 pl-2';

	const current = (match: boolean) => (match ? ('page' as const) : undefined);

	// A section folds under its caret, as Linear's do, so a short window reaches the last rows.
	// Remembered in this browser; folding hides the rows, never removes them.
	const FOLDED = 'nest.console.folded';
	const read = (): string[] => {
		try {
			const saved = JSON.parse(localStorage.getItem(FOLDED) ?? '[]');
			return Array.isArray(saved) ? saved.filter((s) => typeof s === 'string') : [];
		} catch {
			return [];
		}
	};
	let folded = $state(read());
	function fold(section: string) {
		folded = folded.includes(section) ? folded.filter((s) => s !== section) : [...folded, section];
		try {
			localStorage.setItem(FOLDED, JSON.stringify(folded));
		} catch {
			// Private browsing: it folds for this page only.
		}
	}
</script>

{#snippet heading(section: string, label: string)}
	{@const open = !folded.includes(section)}
	<h2 class="flex-1">
		<button
			type="button"
			class="flex h-7 items-center gap-1 rounded-md pr-1 text-small font-medium text-muted-foreground hover:text-foreground"
			aria-expanded={open}
			onclick={() => fold(section)}
		>
			{label}
			<Icon
				name={open ? 'chevron-down' : 'chevron-right'}
				size="xs"
				class={open
					? 'opacity-0 group-focus-within/section:opacity-100 group-hover/section:opacity-100 pointer-coarse:opacity-100'
					: undefined}
			/>
		</button>
	</h2>
{/snippet}

<!-- The project open in the list: its pages, one step in. Every role reads Limits, Usage
     (its total and their own) and Runs (every run's metadata; output stays with its submitter and managers);
     Invitations, Activity and CI access are its managers' only, as the server allows. -->
{#snippet children(id: string, role: string)}
	<div class="ml-6 grid gap-px py-px" role="group" aria-label="Project pages">
		<a
			class={ITEM}
			href={resolve('/projects/[id]', { id })}
			aria-current={current(route === '/projects/[id]')}
		>
			<Icon name="users" /> Members
		</a>
		<a
			class={ITEM}
			href={resolve('/projects/[id]/executions', { id })}
			aria-current={current(!!route?.startsWith('/projects/[id]/executions'))}
		>
			<Icon name="terminal" /> Runs
		</a>
		<a
			class={ITEM}
			href={resolve('/projects/[id]/limits', { id })}
			aria-current={current(route === '/projects/[id]/limits')}
		>
			<Icon name="sliders-horizontal" /> Limits
		</a>
		<a
			class={ITEM}
			href={resolve('/projects/[id]/usage', { id })}
			aria-current={current(route === '/projects/[id]/usage')}
		>
			<Icon name="chart-line" /> Usage
		</a>
		{#if MANAGERS.includes(role)}
			<a
				class={ITEM}
				href={resolve('/projects/[id]/invitations', { id })}
				aria-current={current(route === '/projects/[id]/invitations')}
			>
				<Icon name="user-plus" /> Invitations
			</a>
			<a
				class={ITEM}
				href={resolve('/projects/[id]/activity', { id })}
				aria-current={current(route === '/projects/[id]/activity')}
			>
				<Icon name="activity" /> Activity
			</a>
			<a
				class={ITEM}
				href={resolve('/projects/[id]/ci-access', { id })}
				aria-current={current(!!route?.startsWith('/projects/[id]/ci-access'))}
			>
				<Icon name="git-fork" /> CI access
			</a>
		{/if}
	</div>
{/snippet}

<!-- The sidebar's own lists, under the places: the Projects, then the Platform pages. -->
<div class={SECTION}>
	{@render heading('projects', 'Projects')}
	{#if shell.admin}
		<!-- Platform administrators only, as the server allows. It shows while the section is
		     hovered or focused, as Linear's do, and always where nothing can hover. -->
		<Button
			variant="ghost"
			size="icon-xs"
			icon="plus"
			class={[
				'text-muted-foreground group-focus-within/section:opacity-100 group-hover/section:opacity-100 hover:bg-sidebar-accent',
				// Nothing hovers in the drawer: it is always shown there.
				!sidebar.drawer && 'opacity-0 pointer-coarse:opacity-100',
				route === '/projects/new' && 'bg-sidebar-accent opacity-100'
			]}
			href={resolve('/projects/new')}
			aria-label="New project"
			aria-current={current(route === '/projects/new')}
			{@attach hint('New project')}
		/>
	{/if}
</div>
{#if !folded.includes('projects')}
	<!-- One column no wider than the sidebar, so a long name truncates instead of widening every row. -->
	<ul class="grid grid-cols-1 gap-px">
		{#each shown as p (p.id)}
			{@const here = open === p.id}
			<li>
				<a class={[ITEM, here && 'font-medium']} href={resolve('/projects/[id]', { id: p.id })}>
					<Icon name={here ? 'folder-open' : 'folder'} />
					<span class="min-w-0 flex-1 truncate">{labelOf(p, shell.projects)}</span>
				</a>
				{#if here}{@render children(p.id, p.role)}{/if}
			</li>
		{:else}
			<li class="px-2 py-1 text-body text-muted-foreground">No projects yet</li>
		{/each}
	</ul>
	{#if shell.projects.length > shown.length}
		<Button
			variant="ghost"
			size="xs"
			class="mt-1 font-normal text-muted-foreground"
			onclick={() => (showAll = true)}
		>
			Show {shell.projects.length - shown.length} more
		</Button>
	{/if}
	{#if hidden}
		<div class="mt-1 grid grid-cols-1 gap-px">
			<a class={[ITEM, 'font-medium']} href={resolve('/projects/[id]', { id: hidden.id })}>
				<Icon name="folder-open" />
				<span class="min-w-0 flex-1 truncate">{labelOf(hidden, shell.projects)}</span>
			</a>
			{@render children(hidden.id, hidden.role)}
		</div>
	{/if}
{/if}

{#if shell.admin}
	<div class={SECTION}>
		{@render heading('platform', 'Platform')}
	</div>
	<div class="grid gap-px" hidden={folded.includes('platform')}>
		<a
			class={ITEM}
			href={resolve('/admin')}
			aria-current={current(route === '/admin' || route === '/admin/projects/[id]')}
		>
			<Icon name="layers" /> All projects
		</a>
		<a
			class={ITEM}
			href={resolve('/admin/users')}
			aria-current={current(!!route?.startsWith('/admin/users'))}
		>
			<Icon name="users" /> Users
		</a>
		<a class={ITEM} href={resolve('/admin/email')} aria-current={current(route === '/admin/email')}>
			<Icon name="mail" /> Email
		</a>
		<a
			class={ITEM}
			href={resolve('/admin/limits')}
			aria-current={current(route === '/admin/limits')}
		>
			<Icon name="sliders-horizontal" /> Limits
		</a>
		<a class={ITEM} href={resolve('/admin/usage')} aria-current={current(route === '/admin/usage')}>
			<Icon name="chart-line" /> Usage
		</a>
		<a
			class={ITEM}
			href={resolve('/admin/settings')}
			aria-current={current(route === '/admin/settings')}
		>
			<Icon name="settings" /> Runtime settings
		</a>
		<a
			class={ITEM}
			href={resolve('/admin/ci-access')}
			aria-current={current(route === '/admin/ci-access')}
		>
			<Icon name="git-fork" /> CI access
		</a>
		<a
			class={ITEM}
			href={resolve('/admin/api-tokens')}
			aria-current={current(route === '/admin/api-tokens')}
		>
			<Icon name="key-round" /> All API tokens
		</a>
	</div>
{/if}
