<script lang="ts">
	import {
		CommandPalette,
		getKeymap,
		getPalette,
		type CommandItem,
		type IconName,
		type Level,
		type Place
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { get, q, type Shell } from '#lib/api.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import { recent, type Visit } from '#lib/recent.svelte.ts';
	import { parseTheme, setTheme, type Theme } from '#lib/theme.ts';
	import type { AdminProject, DirectoryUser } from '#lib/types.ts';

	interface Props {
		shell: Shell;
		onsignout: () => void;
	}

	let { shell, onsignout }: Props = $props();

	// Cmd+K: the shared palette, filled with Nest's places, Projects and actions. Tab opens a
	// Project in place; Enter goes to the row's page.
	const keymap = getKeymap();
	const palette = getPalette();

	$effect(() => recent.use(shell.session.user_id));

	// ---- Places: the sidebar's rows, the palette's Go to rows, the G jumps and the ? sheet ----

	// The sidebar lists the first four; the others sit in its own lists or the account menu.
	const invitations = $derived(shell.invitations || undefined);
	const PLACES = $derived<Place[]>([
		{ id: 'home', label: 'Home', href: resolve('/'), key: 'G H', icon: 'house' },
		{
			id: 'invitations',
			label: 'Invitations',
			href: resolve('/invitations'),
			key: 'G I',
			icon: 'inbox',
			keywords: ['join', 'accept'],
			count: invitations
		},
		{
			id: 'connect',
			label: 'Connect',
			href: resolve('/connect'),
			key: 'G C',
			icon: 'plug',
			keywords: ['install', 'setup', 'cli', 'login', 'terminal']
		},
		{
			id: 'usage',
			label: 'Usage',
			href: resolve('/usage'),
			key: 'G G',
			icon: 'chart-line',
			keywords: ['gpu', 'hours', 'showback', 'accounting']
		},
		{
			id: 'api-tokens',
			label: 'API tokens',
			href: resolve('/account/api-tokens'),
			key: 'G T',
			icon: 'key-round',
			keywords: ['token', 'key', 'bearer', 'service', 'integration', 'account'],
			nav: false
		},
		{
			id: 'projects',
			label: 'Your projects',
			href: resolve('/projects'),
			key: 'G P',
			icon: 'folder',
			nav: false
		}
	]);
	// Platform administrators only, as the server allows.
	const ADMIN_PLACES: Place[] = [
		{
			id: 'new-project',
			label: 'New project',
			href: resolve('/projects/new'),
			icon: 'plus',
			keywords: ['create', 'add', 'project', 'owner', 'admin'],
			nav: false
		},
		{
			id: 'admin',
			label: 'All projects',
			href: resolve('/admin'),
			key: 'G A',
			icon: 'layers',
			group: 'Platform',
			nav: false,
			keywords: ['platform', 'admin', 'setup', 'ready']
		},
		{
			id: 'admin-users',
			label: 'Users',
			href: resolve('/admin/users'),
			key: 'G U',
			icon: 'users',
			group: 'Platform',
			nav: false,
			keywords: ['people', 'platform', 'admin', 'directory']
		},
		{
			id: 'admin-email',
			label: 'Email',
			href: resolve('/admin/email'),
			key: 'G E',
			icon: 'mail',
			group: 'Platform',
			nav: false,
			keywords: ['smtp', 'mail', 'test', 'platform', 'admin', 'delivery']
		},
		{
			id: 'admin-limits',
			label: 'Limits',
			href: resolve('/admin/limits'),
			key: 'G L',
			icon: 'sliders-horizontal',
			group: 'Platform',
			nav: false,
			keywords: ['ceiling', 'quota', 'gpu', 'cpu', 'limit', 'platform', 'admin']
		},
		{
			id: 'admin-usage',
			label: 'Usage',
			href: resolve('/admin/usage'),
			icon: 'chart-line',
			group: 'Platform',
			nav: false,
			keywords: ['gpu', 'hours', 'showback', 'accounting', 'export', 'csv', 'platform', 'admin']
		},
		{
			id: 'admin-settings',
			label: 'Runtime settings',
			href: resolve('/admin/settings'),
			key: 'G S',
			icon: 'settings',
			group: 'Platform',
			nav: false,
			keywords: ['config', 'configuration', 'drift', 'replica', 'install', 'platform', 'admin']
		},
		{
			id: 'admin-api-tokens',
			label: 'All API tokens',
			href: resolve('/admin/api-tokens'),
			icon: 'key-round',
			group: 'Platform',
			nav: false,
			keywords: ['token', 'key', 'revoke', 'service', 'platform', 'admin']
		},
		{
			id: 'admin-ci-access',
			label: 'CI access',
			href: resolve('/admin/ci-access'),
			key: 'G X',
			icon: 'git-fork',
			group: 'Platform',
			nav: false,
			keywords: ['github', 'actions', 'approve', 'service principal', 'admin']
		}
	];
	// The shell is read again on every navigation: only a change of role registers anew, so the
	// palette's rows never blink out under someone typing.
	const admin = $derived(shell.admin);
	$effect(() => keymap.register({ places: admin ? [...PLACES, ...ADMIN_PLACES] : PLACES }));

	// ---- Recent visits, first and lifted above an equal match elsewhere ---------------------

	const VISIT_ICON: Record<Visit['kind'], IconName> = {
		project: 'folder',
		setup: 'sliders-horizontal',
		user: 'user'
	};
	$effect(() =>
		palette.source({
			id: 'recent',
			order: -1,
			boost: 1.25,
			items: () =>
				recent.all.slice(0, 4).map((v) => ({
					id: v.href,
					label: v.label,
					group: 'Recent',
					icon: VISIT_ICON[v.kind] ?? 'clock',
					href: v.href
				}))
		})
	);

	// ---- Projects: each opens in place, onto the pages its role allows ----------------------

	function projectLevel(id: string, name: string, role: string | null): Level {
		return {
			id: `project:${id}`,
			label: name,
			items: () => {
				const rows: CommandItem[] = [
					{
						id: 'members',
						label: 'Members',
						group: name,
						icon: 'users',
						href: resolve('/projects/[id]', { id })
					},
					{
						id: 'executions',
						label: 'Runs',
						group: name,
						keywords: ['execution', 'job', 'slurm', 'log', 'output'],
						icon: 'terminal',
						href: resolve('/projects/[id]/executions', { id })
					},
					{
						id: 'limits',
						label: 'Limits',
						group: name,
						keywords: ['quota', 'gpu', 'cpu', 'walltime', 'limit'],
						icon: 'sliders-horizontal',
						href: resolve('/projects/[id]/limits', { id })
					},
					{
						id: 'usage',
						label: 'Usage',
						group: name,
						keywords: ['gpu', 'hours', 'showback', 'accounting'],
						icon: 'chart-line',
						href: resolve('/projects/[id]/usage', { id })
					}
				];
				if (role && MANAGERS.includes(role))
					rows.push(
						{
							id: 'invitations',
							label: 'Invitations',
							group: name,
							keywords: ['invite', 'link'],
							icon: 'user-plus',
							href: resolve('/projects/[id]/invitations', { id })
						},
						{
							id: 'activity',
							label: 'Activity',
							group: name,
							keywords: ['audit', 'history'],
							icon: 'activity',
							href: resolve('/projects/[id]/activity', { id })
						},
						{
							id: 'ci-access',
							label: 'CI access',
							group: name,
							keywords: ['github', 'actions', 'workflow', 'oidc', 'service principal'],
							icon: 'git-fork',
							href: resolve('/projects/[id]/ci-access', { id })
						}
					);
				if (shell.admin)
					rows.push({
						id: 'setup',
						label: 'Setup',
						group: name,
						detail: 'Platform',
						keywords: ['grant', 'slurm', 'account', 'provider', 'approve', 'ready'],
						icon: 'sliders-horizontal',
						href: resolve('/admin/projects/[id]', { id })
					});
				return rows;
			}
		};
	}

	$effect(() =>
		palette.source({
			id: 'projects',
			order: 1,
			items: () =>
				shell.projects.map((p) => {
					const name = labelOf(p, shell.projects);
					return {
						id: p.id,
						label: name,
						group: 'Projects',
						detail: p.role,
						icon: 'folder',
						href: resolve('/projects/[id]', { id: p.id }),
						level: () => projectLevel(p.id, name, p.role)
					};
				})
		})
	);

	// ---- Everyone's Projects and people (platform admins), searched on the server -----------

	async function searchEveryone(query: string, signal: AbortSignal): Promise<CommandItem[]> {
		const term = query.trim();
		if (term.length < 2) return [];
		const [people, projects] = await Promise.all([
			get<{ users: DirectoryUser[] }>(`/api/admin/users?limit=5&q=${q(term)}`, fetch, signal).catch(
				() => null
			),
			get<{ projects: AdminProject[] }>(
				`/api/admin/projects?limit=5&q=${q(term)}`,
				fetch,
				signal
			).catch(() => null)
		]);
		// What's typed has changed since: this answer is for nobody.
		if (signal.aborted) return [];
		const mine = new Set(shell.projects.map((p) => p.id));
		const group = 'All projects and people';
		return [
			...(projects?.projects ?? [])
				.filter((p) => !mine.has(p.id))
				.map((p): CommandItem => ({
					id: `project:${p.id}`,
					label: p.name,
					group,
					detail: 'Setup',
					icon: 'layers',
					href: resolve('/admin/projects/[id]', { id: p.id }),
					level: () => projectLevel(p.id, p.name, null)
				})),
			...(people?.users ?? []).map((u): CommandItem => ({
				id: `user:${u.id}`,
				label: u.display_name || u.email || 'Unnamed user',
				group,
				detail: u.display_name ? (u.email ?? undefined) : undefined,
				icon: 'user',
				href: resolve('/admin/users/[id]', { id: u.id })
			}))
		];
	}
	$effect(() => {
		if (!admin) return;
		return palette.source({ id: 'everyone', order: 2, search: searchEveryone });
	});

	// ---- Actions: the appearance, and signing out -------------------------------------------

	// app.html's script set it before the first paint; the account menu changes it too, so each
	// opening reads it again.
	let theme = $state<Theme>(parseTheme(document.documentElement.dataset.theme));
	$effect(() => {
		if (palette.open) theme = parseTheme(document.documentElement.dataset.theme);
	});
	const THEMES: readonly [Theme, string, IconName][] = [
		['light', 'Light', 'sun'],
		['dark', 'Dark', 'moon'],
		['system', 'System', 'monitor']
	];
	const themeLevel = (): Level => ({
		id: 'theme',
		label: 'Theme',
		items: () =>
			THEMES.map(([value, label, icon]) => ({
				id: value,
				label,
				group: 'Theme',
				icon,
				checked: theme === value,
				// Stays open: the page behind shows the choice, and another may follow.
				stay: true,
				run: () => {
					theme = value;
					setTheme(value);
				}
			}))
	});
	$effect(() =>
		palette.source({
			id: 'actions',
			order: 3,
			items: () => [
				{
					id: 'theme',
					label: 'Theme',
					group: 'Actions',
					keywords: ['appearance', 'dark', 'light'],
					icon: 'palette',
					level: themeLevel
				},
				{
					id: 'sign-out',
					label: 'Sign out',
					group: 'Actions',
					keywords: ['log out'],
					icon: 'log-out',
					run: onsignout
				}
			]
		})
	);
</script>

<CommandPalette />
