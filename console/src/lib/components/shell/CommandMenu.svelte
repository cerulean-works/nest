<script lang="ts">
	import ActivityIcon from '@lucide/svelte/icons/activity';
	import CheckIcon from '@lucide/svelte/icons/check';
	import ChevronRightIcon from '@lucide/svelte/icons/chevron-right';
	import ClockIcon from '@lucide/svelte/icons/clock';
	import FolderIcon from '@lucide/svelte/icons/folder';
	import GaugeIcon from '@lucide/svelte/icons/gauge';
	import HouseIcon from '@lucide/svelte/icons/house';
	import InboxIcon from '@lucide/svelte/icons/inbox';
	import LayersIcon from '@lucide/svelte/icons/layers';
	import MailIcon from '@lucide/svelte/icons/mail';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import LogOutIcon from '@lucide/svelte/icons/log-out';
	import MonitorIcon from '@lucide/svelte/icons/monitor';
	import MoonIcon from '@lucide/svelte/icons/moon';
	import PaletteIcon from '@lucide/svelte/icons/palette';
	import PlugIcon from '@lucide/svelte/icons/plug';
	import PlusIcon from '@lucide/svelte/icons/plus';
	import SlidersHorizontalIcon from '@lucide/svelte/icons/sliders-horizontal';
	import SunIcon from '@lucide/svelte/icons/sun';
	import UserIcon from '@lucide/svelte/icons/user';
	import UserPlusIcon from '@lucide/svelte/icons/user-plus';
	import UsersIcon from '@lucide/svelte/icons/users';
	import UsersRoundIcon from '@lucide/svelte/icons/users-round';
	import WorkflowIcon from '@lucide/svelte/icons/workflow';
	import { Command } from 'bits-ui';
	import type { Component } from 'svelte';
	import { cubicOut } from 'svelte/easing';
	import { fly } from 'svelte/transition';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { get, q, type Shell } from '#lib/api.ts';
	import Keys from '#lib/components/Keys.svelte';
	import * as Dialog from '#lib/components/ui/dialog/index.js';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import { recent, type Visit } from '#lib/recent.svelte.ts';
	import { searchScore } from '#lib/search.ts';
	import { parseTheme, setTheme, type Theme } from '#lib/theme.ts';
	import type { AdminProject, DirectoryUser } from '#lib/types.ts';

	interface Props {
		open: boolean;
		shell: Shell;
		onsignout: () => void;
	}

	let { open = $bindable(), shell, onsignout }: Props = $props();

	/** A row: a place (`href`), an action (`run`), and maybe a level to look inside (Tab). */
	interface Entry {
		label: string;
		/** Other words it's found by, unseen. */
		keywords?: string[];
		/** Muted, after the label. */
		detail?: string;
		icon?: Component;
		href?: string;
		run?: () => void;
		/** The rows inside it, opened in place with Tab or →. */
		level?: () => Level;
		/** A choice that's in effect (the theme in use). */
		checked?: boolean;
	}
	type Sections = [string, Entry[]][];
	interface Level {
		label: string;
		rows: () => Sections;
	}

	// Flock's command menu (stage 260, with its later polish): the same field, list, levels,
	// footer bar and motion, filled with Nest's places. Matching is Flock's (search.ts): words in
	// any order, separators ignored, a typo forgiven.

	$effect(() => recent.use(shell.session.user_id));

	// ---- The places ----------------------------------------------------------------------

	const ICON: Record<Visit['kind'], Component> = {
		project: FolderIcon,
		setup: SlidersHorizontalIcon,
		user: UserIcon
	};

	function projectLevel(id: string, name: string, role: string | null): Level {
		return {
			label: name,
			rows: () => {
				const rows: Entry[] = [
					{ label: 'Members', icon: UsersIcon, href: resolve('/projects/[id]', { id }) },
					{
						label: 'Usage limits',
						keywords: ['quota', 'gpu', 'cpu', 'walltime', 'limit'],
						icon: GaugeIcon,
						href: resolve('/projects/[id]/limits', { id })
					}
				];
				if (role && MANAGERS.includes(role))
					rows.push(
						{
							label: 'Invitations',
							keywords: ['invite', 'link'],
							icon: UserPlusIcon,
							href: resolve('/projects/[id]/invitations', { id })
						},
						{
							label: 'Activity',
							keywords: ['audit', 'history'],
							icon: ActivityIcon,
							href: resolve('/projects/[id]/activity', { id })
						},
						{
							label: 'CI access',
							keywords: ['github', 'actions', 'workflow', 'oidc', 'service principal'],
							icon: WorkflowIcon,
							href: resolve('/projects/[id]/ci-access', { id })
						}
					);
				if (shell.admin)
					rows.push({
						label: 'Setup',
						detail: 'Platform',
						keywords: ['grant', 'slurm', 'account', 'provider', 'approve', 'ready'],
						icon: SlidersHorizontalIcon,
						href: resolve('/admin/projects/[id]', { id })
					});
				return [[name, rows]];
			}
		};
	}

	let theme = $state<Theme>(parseTheme(document.documentElement.dataset.theme));
	const THEMES = [
		['light', 'Light', SunIcon],
		['dark', 'Dark', MoonIcon],
		['system', 'System', MonitorIcon]
	] as const;
	const themeLevel = (): Level => ({
		label: 'Theme',
		rows: () => [
			[
				'Theme',
				THEMES.map(([value, label, icon]) => ({
					label,
					icon,
					checked: theme === value,
					run: () => {
						theme = value;
						setTheme(value);
					}
				}))
			]
		]
	});

	const top = $derived.by((): Sections => {
		const all = shell.projects;
		const out: Sections = [];
		const visits = recent.all.slice(0, 4);
		if (visits.length)
			out.push([
				'Recent',
				visits.map((v) => ({ label: v.label, icon: ICON[v.kind] ?? ClockIcon, href: v.href }))
			]);
		out.push([
			'Go to',
			[
				{ label: 'Home', icon: HouseIcon, href: resolve('/') },
				{
					label: 'Invitations',
					keywords: ['join', 'accept'],
					icon: InboxIcon,
					href: resolve('/invitations')
				},
				{
					label: 'Connect',
					keywords: ['install', 'setup', 'cli', 'login', 'terminal'],
					icon: PlugIcon,
					href: resolve('/connect')
				},
				{ label: 'Your projects', icon: FolderIcon, href: resolve('/projects') },
				// Platform administrators only, as the server allows.
				...(shell.admin
					? [
							{
								label: 'New project',
								keywords: ['create', 'add', 'project', 'owner', 'admin'],
								icon: PlusIcon,
								href: resolve('/projects/new')
							}
						]
					: [])
			]
		]);
		if (all.length)
			out.push([
				'Projects',
				all.map((p) => {
					const name = labelOf(p, all);
					return {
						label: name,
						detail: p.role,
						icon: FolderIcon,
						href: resolve('/projects/[id]', { id: p.id }),
						level: () => projectLevel(p.id, name, p.role)
					};
				})
			]);
		if (shell.admin)
			out.push([
				'Platform',
				[
					{
						label: 'All projects',
						keywords: ['platform', 'admin', 'setup', 'ready'],
						icon: LayersIcon,
						href: resolve('/admin')
					},
					{
						label: 'Users',
						keywords: ['people', 'platform', 'admin', 'directory'],
						icon: UsersRoundIcon,
						href: resolve('/admin/users')
					},
					{
						label: 'Email',
						keywords: ['smtp', 'mail', 'test', 'platform', 'admin', 'delivery'],
						icon: MailIcon,
						href: resolve('/admin/email')
					},
					{
						label: 'Usage limits',
						detail: 'Platform',
						keywords: ['ceiling', 'quota', 'gpu', 'cpu', 'limit', 'platform', 'admin'],
						icon: GaugeIcon,
						href: resolve('/admin/limits')
					},
					{
						label: 'CI access',
						detail: 'Platform',
						keywords: ['github', 'actions', 'approve', 'service principal', 'admin'],
						icon: WorkflowIcon,
						href: resolve('/admin/ci-access')
					}
				]
			]);
		out.push([
			'Actions',
			[
				{
					label: 'Theme',
					keywords: ['appearance', 'dark', 'light'],
					icon: PaletteIcon,
					level: themeLevel
				},
				{ label: 'Sign out', keywords: ['log out'], icon: LogOutIcon, run: onsignout }
			]
		]);
		return out;
	});

	// ---- Levels and matching (Flock's) -----------------------------------------------------

	let query = $state('');
	/** The highlighted row's value. */
	let active = $state('');
	let stack = $state<Level[]>([]);
	const level = $derived(stack.at(-1) ?? null);

	// ---- Everyone's Projects and people (platform admins), searched on the server ----------

	let found = $state<{ term: string; projects: AdminProject[]; people: DirectoryUser[] } | null>(
		null
	);
	let loading = $state(false);
	let asked = 0;
	$effect(() => {
		const term = query.trim();
		const inside = stack.length > 0;
		// Every change of the query makes an earlier answer stale, a skipped search included.
		const mine = ++asked;
		loading = false;
		if (!shell.admin || inside || term.length < 2) return;
		const timer = setTimeout(async () => {
			loading = true;
			const [u, p] = await Promise.all([
				get<{ users: DirectoryUser[] }>(`/api/admin/users?limit=5&q=${q(term)}`).catch(() => null),
				get<{ projects: AdminProject[] }>(`/api/admin/projects?limit=5&q=${q(term)}`).catch(
					() => null
				)
			]);
			if (mine !== asked) return;
			loading = false;
			found = { term, projects: p?.projects ?? [], people: u?.users ?? [] };
		}, 150);
		return () => clearTimeout(timer);
	});
	/** The server's answer, only while it answers what's typed now (Enter never takes a stale row). */
	const everyone = $derived.by((): Entry[] => {
		const answer = found;
		if (!answer || answer.term !== query.trim() || stack.length) return [];
		const mine = new Set(shell.projects.map((p) => p.id));
		return [
			...answer.projects
				.filter((p) => !mine.has(p.id))
				.map((p): Entry => ({
					label: p.name,
					keywords: [answer.term],
					detail: 'Setup',
					icon: LayersIcon,
					href: resolve('/admin/projects/[id]', { id: p.id }),
					level: () => projectLevel(p.id, p.name, null)
				})),
			...answer.people.map((u): Entry => ({
				label: u.display_name || u.email || 'Unnamed user',
				keywords: [answer.term, u.email ?? ''],
				detail: u.display_name ? (u.email ?? undefined) : undefined,
				icon: UserIcon,
				href: resolve('/admin/users/[id]', { id: u.id })
			}))
		];
	});

	/**
	 * The rows matching what's typed, here rather than by the list (bits-ui), which sorts by
	 * moving rows in the page and leaves stale ones behind: best first, sections by their best.
	 */
	function matched(all: Sections): Sections {
		const typed = query.trim();
		if (!typed) return all;
		return all
			.map(([name, entries]) => {
				const rows = entries
					.map((e) => ({ e, score: searchScore(typed, e.label, e.keywords ?? []) }))
					.filter((x) => x.score > 0)
					.sort((a, b) => b.score - a.score);
				// Recent pages rank above an equal match elsewhere.
				const lift = name === 'Recent' ? 1.25 : 1;
				return { name, rows, best: rows.length ? Math.min(1, rows[0].score * lift) : 0 };
			})
			.filter((x) => x.rows.length)
			.sort((a, b) => b.best - a.best)
			.map((x): [string, Entry[]] => [x.name, x.rows.map((r) => r.e)]);
	}

	const PER_SECTION = 50;
	const sections = $derived.by((): Sections => {
		const base = level ? matched(level.rows()) : matched(top);
		const all: Sections = everyone.length ? [...base, ['All projects and people', everyone]] : base;
		return all.map(([name, entries]) => [name, entries.slice(0, PER_SECTION)]);
	});

	/** Each row's value, unique in the list: its section and name (a repeat numbered). */
	const keyed = $derived(
		Object.fromEntries(
			sections.map(([name, entries]) => {
				const seen: Record<string, number> = {};
				return [
					name,
					entries.map((e) => {
						const base = `${name}/${e.label}`;
						const n = (seen[base] = (seen[base] ?? 0) + 1) - 1;
						return n ? `${base}#${n}` : base;
					})
				];
			})
		) as Record<string, string[]>
	);
	const valueOf = (section: string, i: number) => keyed[section]?.[i] ?? `${section}/${i}`;
	const activeEntry = $derived.by(() => {
		for (const [name, entries] of sections) {
			const i = keyed[name]?.indexOf(active) ?? -1;
			if (i >= 0) return entries[i];
		}
		return null;
	});

	/** Which way the list last moved: 1 into a level, -1 back out (its slide). */
	let dir = $state(1);
	const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
	/** The row to put the cursor on once the list shows it (the one just left, going back). */
	let hold = $state<string | null>(null);
	$effect(() => {
		const label = hold;
		if (label == null) return;
		for (const [name, entries] of sections) {
			const i = entries.findIndex((e) => e.label === label);
			if (i >= 0) {
				active = valueOf(name, i);
				hold = null;
				return;
			}
		}
	});

	function enter(e: Entry) {
		if (!e.level) return;
		dir = 1;
		stack = [...stack, e.level()];
		query = '';
	}
	function up() {
		dir = -1;
		const left = level?.label ?? null;
		stack = stack.slice(0, -1);
		query = '';
		hold = left;
	}

	function choose(e: Entry) {
		if (e.checked !== undefined && e.run) return e.run();
		if (!e.run && !e.href) return enter(e);
		open = false;
		if (e.run) e.run();
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- built with resolve()
		else if (e.href) void goto(e.href);
	}

	function onkeydown(e: KeyboardEvent) {
		const field = e.currentTarget as HTMLInputElement;
		const atEnd = field.selectionStart === field.value.length;
		if ((e.key === 'Tab' && !e.shiftKey) || (e.key === 'ArrowRight' && atEnd)) {
			if (activeEntry?.level) {
				e.preventDefault();
				enter(activeEntry);
			} else if (e.key === 'Tab') e.preventDefault();
		} else if (
			stack.length &&
			// Backspace goes back on a fresh press only: held to clear the search, it stops once the
			// text is gone instead of running on up the levels.
			((e.key === 'Backspace' && !query && !e.repeat) ||
				(e.key === 'ArrowLeft' && field.selectionStart === 0 && field.selectionEnd === 0))
		) {
			e.preventDefault();
			up();
		}
	}

	/** Escape clears the search, then goes up a level; false when nothing did (it closes). */
	function escape(): boolean {
		if (query) query = '';
		else if (stack.length) up();
		else return false;
		return true;
	}

	// Each opening starts at the top, with nothing typed.
	$effect(() => {
		if (open) return;
		query = '';
		stack = [];
		found = null;
		theme = parseTheme(document.documentElement.dataset.theme);
	});

	const ITEM =
		'flex h-8 cursor-pointer items-center gap-2 rounded-md px-2 text-[13px] outline-none data-selected:bg-muted';
	/** The list's own height, which the box around it eases to. */
	let listHeight = $state(0);
	/** The bar along the foot: what Enter does, and whether Tab looks inside the row. */
	const primary = $derived.by((): string => {
		const e = activeEntry;
		if (!e) return 'Open';
		if (e.checked !== undefined) return 'Choose';
		if (e.run) return 'Run';
		if (!e.href && e.level) return 'Look inside';
		return 'Open';
	});
	const secondary = $derived(!!(activeEntry?.level && (activeEntry.href || activeEntry.run)));
</script>

<!-- Cmd+K: every place and action in one list, filtered as you type. Tab opens a Project in
     place; Enter goes to the row's page. Escape clears, then goes back, then closes. -->
<Dialog.Root bind:open>
	<Dialog.Content
		class="top-[18vh] translate-y-0 gap-0 overflow-hidden p-0 sm:max-w-xl"
		showCloseButton={false}
		onEscapeKeydown={(e) => {
			if (escape()) e.preventDefault();
		}}
	>
		<Dialog.Title class="sr-only">Command menu</Dialog.Title>
		<!-- The rows come matched and ordered (`matched`): the list itself neither filters nor sorts. -->
		<Command.Root loop class="min-w-0" bind:value={active} shouldFilter={false}>
			<div class="flex h-11 min-w-0 items-center gap-1.5 border-b border-divider px-3.5">
				{#each stack as l, i (i)}
					<span
						class="max-w-40 flex-none truncate rounded bg-muted px-1.5 py-0.5 text-[12px] text-muted-foreground"
						>{l.label} ›</span
					>
				{/each}
				<Command.Input
					class="h-full min-w-0 flex-1 bg-transparent text-[14px] outline-none placeholder:text-faint"
					placeholder={level
						? `Search ${level.label}…`
						: shell.admin
							? 'Search pages, projects or people…'
							: 'Search or jump to…'}
					aria-label={level ? `Search ${level.label}` : 'Search or jump to'}
					bind:value={query}
					{onkeydown}
				/>
				{#if loading}
					<LoaderCircleIcon class="size-3.5 flex-none animate-spin text-muted-foreground" />
				{/if}
			</div>
			<!-- The box eases to the list's height as rows come and go, so nothing snaps. -->
			<div
				class="overflow-hidden transition-[height] duration-150 ease-[cubic-bezier(0.2,0.8,0.25,1)] motion-reduce:transition-none"
				style:height={listHeight ? `${listHeight}px` : undefined}
			>
				<div bind:offsetHeight={listHeight}>
					<Command.List class="max-h-[min(60vh,28rem)] overflow-y-auto p-1.5">
						<Command.Viewport>
							{#key stack.length}
								<!-- A level slides in from the side it was entered (in from the right, back
								     from the left) as it fades; nothing waits on it. -->
								<div
									in:fly={{ x: still ? 0 : dir * 8, duration: still ? 0 : 120, easing: cubicOut }}
								>
									{#if !loading}
										<Command.Empty class="px-2 py-6 text-center text-[13px] text-muted-foreground">
											{level ? 'Nothing here matches' : 'Nothing matches'}
										</Command.Empty>
									{/if}
									{#each sections as [name, entries] (name)}
										<Command.Group value={name}>
											<Command.GroupHeading
												class="px-2 pt-2 pb-1 text-xs font-medium text-muted-foreground"
											>
												{name}
											</Command.GroupHeading>
											<Command.GroupItems>
												{#each entries as e, i (valueOf(name, i))}
													<Command.Item
														class={ITEM}
														value={valueOf(name, i)}
														onSelect={() => choose(e)}
													>
														<!-- The icon's column starts where the headings' text does. -->
														<span
															class="flex size-3.5 flex-none items-center justify-center"
															aria-hidden="true"
														>
															{#if e.checked}
																<CheckIcon class="size-3.5 text-foreground" />
															{:else if e.icon}
																<e.icon class="size-3.5 text-muted-foreground" />
															{/if}
														</span>
														<!-- A row that opens in place: a chevron right after its name. -->
														<span class="flex min-w-0 flex-1 items-center gap-1">
															<span class="min-w-0 truncate">{e.label}</span>
															{#if e.level}
																<ChevronRightIcon
																	class="size-3.5 flex-none text-faint"
																	aria-hidden="true"
																/>
															{/if}
														</span>
														{#if e.detail}
															<span class="max-w-40 min-w-0 truncate text-muted-foreground"
																>{e.detail}</span
															>
														{/if}
													</Command.Item>
												{/each}
											</Command.GroupItems>
										</Command.Group>
									{/each}
								</div>
							{/key}
						</Command.Viewport>
					</Command.List>
				</div>
			</div>
			<!-- The bar along the foot (Raycast's): always there, the same height, so nothing jumps. -->
			<div
				class="flex h-9 items-center gap-3 border-t border-divider px-3.5 text-[12px] text-muted-foreground"
			>
				<span class="flex min-w-0 flex-1 items-center gap-1.5">
					{#if stack.length}
						<Keys keys="⌫" /> Back
					{/if}
				</span>
				<span
					class={[
						'flex items-center gap-1.5 transition-opacity duration-150',
						secondary ? 'opacity-100' : 'opacity-0'
					]}
					aria-hidden={!secondary}
				>
					Look inside <Keys keys="Tab" />
				</span>
				<span
					class={[
						'h-3.5 w-px bg-divider transition-opacity duration-150',
						!secondary && 'opacity-0'
					]}
					aria-hidden="true"
				></span>
				<span class="flex items-center gap-1.5 text-foreground">
					{primary}
					<Keys keys="↵" />
				</span>
			</div>
		</Command.Root>
	</Dialog.Content>
</Dialog.Root>
