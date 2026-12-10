<script lang="ts">
	import ActivityIcon from '@lucide/svelte/icons/activity';
	import CpuIcon from '@lucide/svelte/icons/cpu';
	import FolderIcon from '@lucide/svelte/icons/folder';
	import FolderOpenIcon from '@lucide/svelte/icons/folder-open';
	import GaugeIcon from '@lucide/svelte/icons/gauge';
	import HouseIcon from '@lucide/svelte/icons/house';
	import InboxIcon from '@lucide/svelte/icons/inbox';
	import LayersIcon from '@lucide/svelte/icons/layers';
	import MailIcon from '@lucide/svelte/icons/mail';
	import PlugIcon from '@lucide/svelte/icons/plug';
	import PlusIcon from '@lucide/svelte/icons/plus';
	import SearchIcon from '@lucide/svelte/icons/search';
	import UserPlusIcon from '@lucide/svelte/icons/user-plus';
	import UsersIcon from '@lucide/svelte/icons/users';
	import UsersRoundIcon from '@lucide/svelte/icons/users-round';
	import WorkflowIcon from '@lucide/svelte/icons/workflow';
	import XIcon from '@lucide/svelte/icons/x';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Keys from '#lib/components/Keys.svelte';
	import Mark from '#lib/components/Mark.svelte';
	import AccountMenu from '#lib/components/shell/AccountMenu.svelte';
	import SidebarToggleIcon from '#lib/components/shell/SidebarToggleIcon.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { hint } from '#lib/hint.svelte.ts';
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
	const mac = /Mac|iPhone|iPad/.test(navigator.platform);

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

	// Flock's row: 28px of 13px text, led by a 24px slot with its 16px icon centred, so icons and
	// labels each start on one edge. Nested rows step in by one slot, under their parent's label.
	// The current row wears Nest's wash; hover stays the base plane's grey.
	const ITEM =
		'flex h-7 items-center gap-2 rounded-md px-1 text-[13px] text-sidebar-foreground outline-none hover:bg-sidebar-accent focus-visible:ring-3 focus-visible:ring-ring/50 aria-[current=page]:bg-nest-wash aria-[current=page]:font-medium [&_svg]:size-4 [&_svg]:flex-none [&_svg]:stroke-[1.75] [&_svg]:text-muted-foreground [&>svg]:mx-1';
	// The muted count at a row's right end, 24px wide.
	const END =
		'grid h-6 min-w-6 flex-none place-items-center px-1 text-xs font-normal text-muted-foreground tabular-nums';
	// A section's label, 12px muted, on the rows' label edge.
	const SECTION = 'group/section mt-5 flex h-7 items-center gap-0.5 pr-0.5 pl-2';

	const current = (match: boolean) => (match ? ('page' as const) : undefined);
</script>

<!-- The Project open in the list: its pages, one step in. Every role reads Usage limits, and all but viewers their Executions (their own, or all for managers);
     Invitations, Activity and CI access are its managers' only, as the server allows. -->
{#snippet children(id: string, role: string)}
	<div class="ml-6 grid gap-px py-px" role="group" aria-label="Project pages">
		<a
			class={ITEM}
			href={resolve('/projects/[id]', { id })}
			aria-current={current(route === '/projects/[id]')}
		>
			<UsersIcon /> Members
		</a>
		{#if role !== 'viewer'}
			<a
				class={ITEM}
				href={resolve('/projects/[id]/executions', { id })}
				aria-current={current(!!route?.startsWith('/projects/[id]/executions'))}
			>
				<CpuIcon /> Executions
			</a>
		{/if}
		<a
			class={ITEM}
			href={resolve('/projects/[id]/limits', { id })}
			aria-current={current(route === '/projects/[id]/limits')}
		>
			<GaugeIcon /> Usage limits
		</a>
		{#if MANAGERS.includes(role)}
			<a
				class={ITEM}
				href={resolve('/projects/[id]/invitations', { id })}
				aria-current={current(route === '/projects/[id]/invitations')}
			>
				<UserPlusIcon /> Invitations
			</a>
			<a
				class={ITEM}
				href={resolve('/projects/[id]/activity', { id })}
				aria-current={current(route === '/projects/[id]/activity')}
			>
				<ActivityIcon /> Activity
			</a>
			<a
				class={ITEM}
				href={resolve('/projects/[id]/ci-access', { id })}
				aria-current={current(!!route?.startsWith('/projects/[id]/ci-access'))}
			>
				<WorkflowIcon /> CI access
			</a>
		{/if}
	</div>
{/snippet}

<div class="flex h-full flex-col bg-sidebar text-sidebar-foreground">
	<!-- 40px, level with the content's header row. The mark sits in the rows' icon slot and the
	     name on their labels' edge. -->
	<div class="flex h-10 flex-none items-center gap-1 px-2">
		<a
			href={resolve('/')}
			class="flex h-7 min-w-0 flex-1 items-center gap-2 rounded-md px-1 outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
		>
			<Mark class="mx-1 size-4" />
			<span class="text-[16px] font-semibold tracking-[-0.015em]">Nest</span>
		</a>
		{#if oncollapse}
			<Button
				variant="ghost"
				size="icon-sm"
				class="flex-none text-muted-foreground hover:bg-sidebar-accent"
				aria-label={drawer ? 'Close menu' : 'Hide sidebar'}
				{@attach hint(drawer ? 'Close menu' : 'Hide sidebar  [')}
				onclick={oncollapse}
			>
				{#if drawer}<XIcon />{:else}<SidebarToggleIcon open />{/if}
			</Button>
		{/if}
	</div>

	<nav class="min-h-0 flex-1 overflow-x-hidden overflow-y-auto px-2 pt-1 pb-3" aria-label="Main">
		<div class="grid gap-px">
			{#if onsearch}
				<button type="button" class={[ITEM, 'w-full text-left']} onclick={onsearch}>
					<SearchIcon />
					<span class="min-w-0 flex-1 truncate">Search</span>
					<Keys keys={mac ? '⌘ K' : 'Ctrl K'} class="mr-1 max-md:hidden" />
				</button>
			{/if}
			<a class={ITEM} href={resolve('/')} aria-current={current(route === '/')}>
				<HouseIcon /> Home
			</a>
			<a
				class={ITEM}
				href={resolve('/invitations')}
				aria-current={current(route === '/invitations')}
			>
				<InboxIcon />
				<span class="min-w-0 flex-1 truncate">Invitations</span>
				{#if shell.invitations}
					<span class={END}>{shell.invitations}</span>
					<span class="sr-only">, {shell.invitations} pending</span>
				{/if}
			</a>
			<a class={ITEM} href={resolve('/connect')} aria-current={current(route === '/connect')}>
				<PlugIcon /> Connect
			</a>
		</div>

		<div class={SECTION}>
			<h2 class="flex-1 text-xs font-medium text-muted-foreground">Projects</h2>
			{#if shell.admin}
				<!-- Platform administrators only, as the server allows. It shows while the section is
				     hovered or focused, as Linear's do, and always where nothing can hover. -->
				<Button
					variant="ghost"
					size="icon-xs"
					class={[
						'text-muted-foreground group-focus-within/section:opacity-100 group-hover/section:opacity-100 hover:bg-sidebar-accent',
						!drawer && 'opacity-0 pointer-coarse:opacity-100',
						route === '/projects/new' && 'bg-nest-wash opacity-100'
					]}
					href={resolve('/projects/new')}
					aria-label="New project"
					aria-current={current(route === '/projects/new')}
					{@attach hint('New project')}
				>
					<PlusIcon />
				</Button>
			{/if}
		</div>
		<!-- One column no wider than the sidebar, so a long name truncates instead of widening every row. -->
		<ul class="grid grid-cols-1 gap-px">
			{#each shown as p (p.id)}
				{@const here = open === p.id}
				<li>
					<a class={[ITEM, here && 'font-medium']} href={resolve('/projects/[id]', { id: p.id })}>
						{#if here}<FolderOpenIcon />{:else}<FolderIcon />{/if}
						<span class="min-w-0 flex-1 truncate">{labelOf(p, shell.projects)}</span>
					</a>
					{#if here}{@render children(p.id, p.role)}{/if}
				</li>
			{:else}
				<li class="px-2 py-1 text-[13px] text-muted-foreground">No projects yet</li>
			{/each}
		</ul>
		{#if shell.projects.length > shown.length}
			<button
				class="mt-1 rounded-sm px-2 text-xs text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
				onclick={() => (showAll = true)}
			>
				Show {shell.projects.length - shown.length} more
			</button>
		{/if}
		{#if hidden}
			<div class="mt-1 grid grid-cols-1 gap-px">
				<a class={[ITEM, 'font-medium']} href={resolve('/projects/[id]', { id: hidden.id })}>
					<FolderOpenIcon />
					<span class="min-w-0 flex-1 truncate">{labelOf(hidden, shell.projects)}</span>
				</a>
				{@render children(hidden.id, hidden.role)}
			</div>
		{/if}

		{#if shell.admin}
			<div class={SECTION}>
				<h2 class="flex-1 text-xs font-medium text-muted-foreground">Platform</h2>
			</div>
			<div class="grid gap-px">
				<a
					class={ITEM}
					href={resolve('/admin')}
					aria-current={current(route === '/admin' || route === '/admin/projects/[id]')}
				>
					<LayersIcon /> All projects
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/users')}
					aria-current={current(!!route?.startsWith('/admin/users'))}
				>
					<UsersRoundIcon /> Users
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/email')}
					aria-current={current(route === '/admin/email')}
				>
					<MailIcon /> Email
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/limits')}
					aria-current={current(route === '/admin/limits')}
				>
					<GaugeIcon /> Usage limits
				</a>
				<a
					class={ITEM}
					href={resolve('/admin/ci-access')}
					aria-current={current(route === '/admin/ci-access')}
				>
					<WorkflowIcon /> CI access
				</a>
			</div>
		{/if}
	</nav>

	<div class="flex-none border-t border-divider p-2">
		<AccountMenu session={shell.session} admin={shell.admin} {onsignout} />
	</div>
</div>
