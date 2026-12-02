<script lang="ts">
	import ActivityIcon from '@lucide/svelte/icons/activity';
	import FolderIcon from '@lucide/svelte/icons/folder';
	import HouseIcon from '@lucide/svelte/icons/house';
	import InboxIcon from '@lucide/svelte/icons/inbox';
	import LayersIcon from '@lucide/svelte/icons/layers';
	import LogOutIcon from '@lucide/svelte/icons/log-out';
	import MonitorIcon from '@lucide/svelte/icons/monitor';
	import MoonIcon from '@lucide/svelte/icons/moon';
	import PlugIcon from '@lucide/svelte/icons/plug';
	import PlusIcon from '@lucide/svelte/icons/plus';
	import SearchIcon from '@lucide/svelte/icons/search';
	import SunIcon from '@lucide/svelte/icons/sun';
	import UserIcon from '@lucide/svelte/icons/user';
	import UserPlusIcon from '@lucide/svelte/icons/user-plus';
	import UsersRoundIcon from '@lucide/svelte/icons/users-round';
	import { Command } from 'bits-ui';
	import type { Component } from 'svelte';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { get, q, type Shell } from '#lib/api.ts';
	import Keys from '#lib/components/Keys.svelte';
	import * as Dialog from '#lib/components/ui/dialog/index.js';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import { setTheme } from '#lib/theme.ts';
	import type { AdminProject, DirectoryUser } from '#lib/types.ts';

	interface Props {
		open: boolean;
		shell: Shell;
		onsignout: () => void;
	}

	let { open = $bindable(), shell, onsignout }: Props = $props();

	interface Entry {
		id: string;
		label: string;
		/** Extra words it matches on, unseen. */
		keywords?: string[];
		/** Muted, after the label. */
		detail?: string;
		icon: Component;
		run: () => void;
	}

	let query = $state('');

	const go = (href: string) => () => {
		open = false;
		// Every href here was built with resolve().
		// eslint-disable-next-line svelte/no-navigation-without-resolve
		void goto(href);
	};

	const sections = $derived.by(() => {
		const all = shell.projects;
		const pages: Entry[] = [
			{ id: 'home', label: 'Home', icon: HouseIcon, run: go(resolve('/')) },
			{
				id: 'invitations',
				label: 'Invitations',
				keywords: ['join', 'accept'],
				icon: InboxIcon,
				run: go(resolve('/invitations'))
			},
			{
				id: 'connect',
				label: 'Connect',
				keywords: ['install', 'setup', 'cli', 'login'],
				icon: PlugIcon,
				run: go(resolve('/connect'))
			},
			{ id: 'projects', label: 'Your projects', icon: FolderIcon, run: go(resolve('/projects')) }
		];
		const projects: Entry[] = all.flatMap((p) => {
			const name = labelOf(p, all);
			const rows: Entry[] = [
				{
					id: `p:${p.id}`,
					label: name,
					detail: 'Members',
					icon: FolderIcon,
					run: go(resolve('/projects/[id]', { id: p.id }))
				}
			];
			if (MANAGERS.includes(p.role))
				rows.push(
					{
						id: `pi:${p.id}`,
						label: `Invite people to ${name}`,
						keywords: ['invite', 'add member', 'link'],
						icon: UserPlusIcon,
						run: go(resolve('/projects/[id]/invitations', { id: p.id }))
					},
					{
						id: `pa:${p.id}`,
						label: `${name} activity`,
						icon: ActivityIcon,
						run: go(resolve('/projects/[id]/activity', { id: p.id }))
					}
				);
			return rows;
		});
		const platform: Entry[] = shell.admin
			? [
					{
						id: 'admin',
						label: 'All projects',
						keywords: ['platform', 'admin', 'setup', 'grant', 'slurm'],
						icon: LayersIcon,
						run: go(resolve('/admin'))
					},
					{
						id: 'admin-new',
						label: 'Create a project',
						keywords: ['new', 'platform', 'admin', 'owner'],
						icon: PlusIcon,
						run: go(resolve('/admin/new'))
					},
					{
						id: 'admin-users',
						label: 'Users',
						keywords: ['people', 'platform', 'admin', 'directory'],
						icon: UsersRoundIcon,
						run: go(resolve('/admin/users'))
					}
				]
			: [];
		const actions: Entry[] = [
			{
				id: 'light',
				label: 'Light theme',
				keywords: ['appearance'],
				icon: SunIcon,
				run: () => setTheme('light')
			},
			{
				id: 'dark',
				label: 'Dark theme',
				keywords: ['appearance'],
				icon: MoonIcon,
				run: () => setTheme('dark')
			},
			{
				id: 'system',
				label: 'System theme',
				keywords: ['appearance'],
				icon: MonitorIcon,
				run: () => setTheme('system')
			},
			{
				id: 'signout',
				label: 'Sign out',
				keywords: ['log out'],
				icon: LogOutIcon,
				run: () => {
					open = false;
					onsignout();
				}
			}
		];
		return [
			{ name: 'Go to', entries: pages },
			{ name: 'Projects', entries: projects },
			{ name: 'Platform', entries: platform },
			{ name: 'Actions', entries: actions }
		].filter((s) => s.entries.length);
	});

	// Platform admins also search everyone's Projects and people, on the server, as they type.
	let people = $state<DirectoryUser[]>([]);
	let others = $state<AdminProject[]>([]);
	let asked = 0;
	$effect(() => {
		const term = query.trim();
		// Every change of the query makes earlier answers stale, a skipped search included.
		const mine = ++asked;
		// Earlier answers go at once: none may be opened for what's typed now.
		people = [];
		others = [];
		if (!shell.admin || term.length < 2) return;
		const timer = setTimeout(async () => {
			const [u, p] = await Promise.all([
				get<{ users: DirectoryUser[] }>(`/api/admin/users?limit=5&q=${q(term)}`).catch(() => null),
				get<{ projects: AdminProject[] }>(`/api/admin/projects?limit=5&q=${q(term)}`).catch(
					() => null
				)
			]);
			if (mine !== asked) return;
			people = u?.users ?? [];
			others = p?.projects ?? [];
		}, 200);
		return () => clearTimeout(timer);
	});

	const remote = $derived<Entry[]>([
		...others.map((p) => ({
			id: `ap:${p.id}`,
			label: p.name,
			keywords: [query],
			detail: 'Project setup',
			icon: LayersIcon,
			run: go(resolve('/admin/projects/[id]', { id: p.id }))
		})),
		...people.map((u) => ({
			id: `u:${u.id}`,
			label: u.display_name || u.email || 'Unnamed user',
			keywords: [query, u.email ?? ''],
			detail: u.display_name ? (u.email ?? undefined) : undefined,
			icon: UserIcon,
			run: go(resolve('/admin/users/[id]', { id: u.id }))
		}))
	]);

	/**
	 * Every word typed appears in the row's name or its keywords: plain matching, so "prot" finds
	 * Protein folding and not Platform (a fuzzy match would take p, r, o, t in order).
	 */
	function filter(_value: string, search: string, keywords?: string[]): number {
		const words = search.toLowerCase().split(/\s+/).filter(Boolean);
		const text = (keywords ?? []).join(' ').toLowerCase();
		return words.every((w) => text.includes(w)) ? 1 : 0;
	}

	const ITEM =
		'flex h-8 cursor-pointer items-center gap-2 rounded-md px-2 text-[13px] outline-none data-selected:bg-muted [&_svg]:size-3.5 [&_svg]:flex-none [&_svg]:text-muted-foreground';
</script>

<!-- Cmd+K: every place and action by name. -->
<Dialog.Root bind:open onOpenChange={(o) => o || (query = '')}>
	<Dialog.Content
		class="top-[18vh] translate-y-0 gap-0 overflow-hidden p-0 sm:max-w-xl"
		showCloseButton={false}
	>
		<Dialog.Title class="sr-only">Command menu</Dialog.Title>
		<Command.Root loop class="min-w-0" {filter}>
			<div class="flex h-11 items-center gap-2 border-b border-divider px-3.5">
				<SearchIcon class="size-4 flex-none text-muted-foreground" aria-hidden="true" />
				<Command.Input
					class="h-full min-w-0 flex-1 bg-transparent text-[14px] outline-none placeholder:text-muted-foreground"
					placeholder={shell.admin ? 'Search pages, projects or people…' : 'Search or jump to…'}
					aria-label="Search or jump to"
					bind:value={query}
				/>
			</div>
			<Command.List class="max-h-[min(60vh,28rem)] overflow-y-auto p-1.5">
				<Command.Empty class="px-2 py-6 text-center text-[13px] text-muted-foreground">
					Nothing matches “{query}”.
				</Command.Empty>
				{#each sections as s (s.name)}
					<Command.Group value={s.name}>
						<Command.GroupHeading class="px-2 pt-2 pb-1 text-xs font-medium text-muted-foreground">
							{s.name}
						</Command.GroupHeading>
						<Command.GroupItems>
							{#each s.entries as e (e.id)}
								<Command.Item
									class={ITEM}
									value={e.id}
									keywords={[e.label, ...(e.keywords ?? [])]}
									onSelect={e.run}
								>
									<e.icon />
									<span class="min-w-0 truncate">{e.label}</span>
									{#if e.detail}<span class="truncate text-muted-foreground">{e.detail}</span>{/if}
								</Command.Item>
							{/each}
						</Command.GroupItems>
					</Command.Group>
				{/each}
				{#if remote.length}
					<Command.Group value="Everyone">
						<Command.GroupHeading class="px-2 pt-2 pb-1 text-xs font-medium text-muted-foreground">
							All projects and people
						</Command.GroupHeading>
						<Command.GroupItems>
							{#each remote as e (e.id)}
								<Command.Item
									class={ITEM}
									value={e.id}
									keywords={[e.label, ...(e.keywords ?? [])]}
									onSelect={e.run}
								>
									<e.icon />
									<span class="min-w-0 truncate">{e.label}</span>
									{#if e.detail}<span class="truncate text-muted-foreground">{e.detail}</span>{/if}
								</Command.Item>
							{/each}
						</Command.GroupItems>
					</Command.Group>
				{/if}
			</Command.List>
			<div
				class="flex h-9 items-center justify-end gap-3 border-t border-divider px-3.5 text-[12px] text-muted-foreground"
			>
				<span class="flex items-center gap-1.5"><Keys keys="↑ ↓" /> Move</span>
				<span class="flex items-center gap-1.5 text-foreground">Open <Keys keys="↵" /></span>
			</div>
		</Command.Root>
	</Dialog.Content>
</Dialog.Root>
