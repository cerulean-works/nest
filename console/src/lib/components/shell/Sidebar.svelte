<script lang="ts">
	import { Button, hint, Icon, Keys } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Mark from '#lib/components/Mark.svelte';
	import AccountMenu from '#lib/components/shell/AccountMenu.svelte';
	import SidebarToggleIcon from '#lib/components/shell/SidebarToggleIcon.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf, MANAGERS } from '#lib/projects.ts';

	interface Props {
		shell: Shell;
		/** Hide the sidebar (wide windows only: the drawer closes by itself). */
		oncollapse?: () => void;
		/** In the phone drawer: the collapse button closes it, as an X. */
		drawer?: boolean;
		onsignout: () => void;
		/** Opens the command menu. */
		onsearch?: () => void;
	}

	let { shell, oncollapse, drawer = false, onsignout, onsearch }: Props = $props();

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

	// Flock's row: 28px of body text, led by a 24px slot with its 16px icon centred, so icons and
	// labels each start on one edge. Nested rows step in by one slot, under their parent's label.
	// The current row wears the accent's wash; hover stays the base plane's grey.
	const ITEM =
		'flex h-7 items-center gap-2 rounded-md px-1 text-body text-sidebar-foreground hover:bg-sidebar-accent aria-[current=page]:bg-selection aria-[current=page]:font-medium [&_svg]:text-muted-foreground [&>svg]:mx-1';
	// The muted count at a row's right end, 24px wide.
	const END =
		'grid h-6 min-w-6 flex-none place-items-center px-1 text-small font-normal text-muted-foreground tabular-nums';
	// A section's label, small and muted, on the rows' label edge.
	const SECTION = 'group/section mt-5 flex h-7 items-center gap-0.5 pr-0.5 pl-2';

	const current = (match: boolean) => (match ? ('page' as const) : undefined);
</script>

<!-- The Project open in the list: its pages, one step in. Every role reads Usage limits, GPU
     usage (its total and their own) and Executions (every run's metadata; output stays with its submitter and managers);
     Invitations, Activity and CI access are its managers' only, as the server allows. -->
{#snippet children(id: string, role: string)}
	<div class="ml-6 grid gap-px py-px" role="group" aria-label={m.nav_project_pages()}>
		<a
			class={ITEM}
			href={resolve('/projects/[id]', { id })}
			aria-current={current(route === '/projects/[id]')}
		>
			<Icon name="users" />
			{m.nav_members()}
		</a>
		<a
			class={ITEM}
			href={resolve('/projects/[id]/executions', { id })}
			aria-current={current(!!route?.startsWith('/projects/[id]/executions'))}
		>
			<Icon name="terminal" />
			{m.nav_executions()}
		</a>
		<a
			class={ITEM}
			href={resolve('/projects/[id]/limits', { id })}
			aria-current={current(route === '/projects/[id]/limits')}
		>
			<Icon name="sliders-horizontal" />
			{m.nav_usage_limits()}
		</a>
		<a
			class={ITEM}
			href={resolve('/projects/[id]/usage', { id })}
			aria-current={current(route === '/projects/[id]/usage')}
		>
			<Icon name="chart-line" />
			{m.nav_gpu_usage()}
		</a>
		{#if MANAGERS.includes(role)}
			<a
				class={ITEM}
				href={resolve('/projects/[id]/invitations', { id })}
				aria-current={current(route === '/projects/[id]/invitations')}
			>
				<Icon name="user-plus" />
				{m.nav_invitations()}
			</a>
			<a
				class={ITEM}
				href={resolve('/projects/[id]/activity', { id })}
				aria-current={current(route === '/projects/[id]/activity')}
			>
				<Icon name="activity" />
				{m.nav_activity()}
			</a>
			<a
				class={ITEM}
				href={resolve('/projects/[id]/ci-access', { id })}
				aria-current={current(!!route?.startsWith('/projects/[id]/ci-access'))}
			>
				<Icon name="git-fork" />
				{m.nav_ci_access()}
			</a>
		{/if}
	</div>
{/snippet}

<div class="flex h-full flex-col bg-sidebar text-sidebar-foreground">
	<!-- 44px, level with the content's header row. The mark sits in the rows' icon slot and the
	     name on their labels' edge. -->
	<div class="flex h-11 flex-none items-center gap-1 px-2">
		<a href={resolve('/')} class="flex h-7 min-w-0 flex-1 items-center gap-2 rounded-md px-1">
			<Mark class="mx-1 size-4" />
			<span class="text-large font-semibold">{m.app_name()}</span>
		</a>
		{#if oncollapse}
			<Button
				variant="ghost"
				size="icon-sm"
				icon={drawer ? 'x' : undefined}
				class="flex-none text-muted-foreground hover:bg-sidebar-accent"
				aria-label={drawer ? m.shell_close_menu() : m.shell_hide_sidebar()}
				{@attach hint(drawer ? m.shell_close_menu() : m.shell_hide_sidebar_hint())}
				onclick={oncollapse}
			>
				{#if !drawer}<SidebarToggleIcon open />{/if}
			</Button>
		{/if}
	</div>

	<nav
		class="min-h-0 flex-1 overflow-x-hidden overflow-y-auto px-2 pt-1 pb-3"
		aria-label={m.nav_main()}
	>
		<div class="grid gap-px">
			{#if onsearch}
				<Button
					variant="ghost"
					icon="search"
					class={[ITEM, 'w-full justify-start border-0 font-normal']}
					onclick={onsearch}
				>
					<span class="min-w-0 flex-1 truncate text-left">{m.nav_search()}</span>
					<Keys keys="⌘ K" class="mr-1 max-md:hidden" />
				</Button>
			{/if}
			<a class={ITEM} href={resolve('/')} aria-current={current(route === '/')}>
				<Icon name="house" />
				{m.nav_home()}
			</a>
			<a
				class={ITEM}
				href={resolve('/invitations')}
				aria-current={current(route === '/invitations')}
			>
				<Icon name="inbox" />
				<span class="min-w-0 flex-1 truncate">{m.nav_invitations()}</span>
				{#if shell.invitations}
					<span class={END}>{shell.invitations}</span>
					<span class="sr-only"
						>{m.nav_invitations_pending({ count: String(shell.invitations) })}</span
					>
				{/if}
			</a>
			<a class={ITEM} href={resolve('/connect')} aria-current={current(route === '/connect')}>
				<Icon name="plug" />
				{m.nav_connect()}
			</a>
			<a class={ITEM} href={resolve('/usage')} aria-current={current(route === '/usage')}>
				<Icon name="chart-line" />
				{m.nav_gpu_usage()}
			</a>
		</div>

		<div class={SECTION}>
			<h2 class="flex-1 text-small font-medium text-muted-foreground">{m.nav_projects()}</h2>
			{#if shell.admin}
				<!-- Platform administrators only, as the server allows. It shows while the section is
				     hovered or focused, as Linear's do, and always where nothing can hover. -->
				<Button
					variant="ghost"
					size="icon-xs"
					icon="plus"
					class={[
						'text-muted-foreground group-focus-within/section:opacity-100 group-hover/section:opacity-100 hover:bg-sidebar-accent',
						!drawer && 'opacity-0 pointer-coarse:opacity-100',
						route === '/projects/new' && 'bg-selection opacity-100'
					]}
					href={resolve('/projects/new')}
					aria-label={m.nav_new_project()}
					aria-current={current(route === '/projects/new')}
					{@attach hint(m.nav_new_project())}
				/>
			{/if}
		</div>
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
				<li class="px-2 py-1 text-body text-muted-foreground">{m.nav_no_projects()}</li>
			{/each}
		</ul>
		{#if shell.projects.length > shown.length}
			<Button
				variant="ghost"
				size="xs"
				class="mt-1 font-normal text-muted-foreground"
				onclick={() => (showAll = true)}
			>
				{m.nav_show_more_projects({ count: String(shell.projects.length - shown.length) })}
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

		{#if shell.admin}
			<div class={SECTION}>
				<h2 class="flex-1 text-small font-medium text-muted-foreground">{m.nav_platform()}</h2>
			</div>
			<div class="grid gap-px">
				<a
					class={ITEM}
					href={resolve('/admin')}
					aria-current={current(route === '/admin' || route === '/admin/projects/[id]')}
				>
					<Icon name="layers" />
					{m.nav_all_projects()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/platforms')}
					aria-current={current(!!route?.startsWith('/admin/platforms'))}
				>
					<Icon name="server" />
					{m.nav_platforms()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/users')}
					aria-current={current(!!route?.startsWith('/admin/users'))}
				>
					<Icon name="users" />
					{m.nav_users()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/email')}
					aria-current={current(route === '/admin/email')}
				>
					<Icon name="mail" />
					{m.nav_email()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/limits')}
					aria-current={current(route === '/admin/limits')}
				>
					<Icon name="sliders-horizontal" />
					{m.nav_usage_limits()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/usage')}
					aria-current={current(route === '/admin/usage')}
				>
					<Icon name="chart-line" />
					{m.nav_usage()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/settings')}
					aria-current={current(route === '/admin/settings')}
				>
					<Icon name="settings" />
					{m.nav_runtime_settings()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/ci-access')}
					aria-current={current(route === '/admin/ci-access')}
				>
					<Icon name="git-fork" />
					{m.nav_ci_access()}
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/api-tokens')}
					aria-current={current(route === '/admin/api-tokens')}
				>
					<Icon name="key-round" />
					{m.nav_all_api_tokens()}
				</a>
			</div>
		{/if}
	</nav>

	<div class="flex-none border-t border-divider p-2">
		<AccountMenu session={shell.session} admin={shell.admin} {onsignout} />
	</div>
</div>
