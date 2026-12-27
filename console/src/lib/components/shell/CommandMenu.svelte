<script lang="ts">
	import {
		CommandPalette,
		toast,
		getKeymap,
		getPalette,
		REST_MS,
		type CommandItem,
		type IconName,
		type Level,
		type Place
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { ApiError, get, q, type Shell } from '#lib/api.ts';
	import { idLike, stateLabel } from '#lib/executions.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import { choose, getLocale, languageName, offered, saveLocale } from '#lib/i18n.ts';
	import { describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { roleLabel } from '#lib/components/project/roles.ts';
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

	// ---- Places: the palette's Go to rows, the G jumps and the ? sheet ----------------------

	const PLACES: Place[] = [
		{ id: 'home', label: m.nav_home(), href: resolve('/'), key: 'G H', icon: 'house' },
		{
			id: 'invitations',
			label: m.nav_invitations(),
			href: resolve('/invitations'),
			key: 'G I',
			icon: 'inbox',
			keywords: ['join', 'accept']
		},
		{
			id: 'connect',
			label: m.nav_connect(),
			href: resolve('/connect'),
			key: 'G C',
			icon: 'plug',
			keywords: ['install', 'setup', 'cli', 'login', 'terminal']
		},
		{
			id: 'usage',
			label: m.nav_gpu_usage(),
			href: resolve('/usage'),
			icon: 'chart-line',
			keywords: ['gpu', 'hours', 'showback', 'accounting']
		},
		{
			id: 'api-tokens',
			label: m.nav_api_tokens(),
			href: resolve('/account/api-tokens'),
			icon: 'key-round',
			keywords: ['token', 'key', 'bearer', 'service', 'integration', 'account']
		},
		{
			id: 'projects',
			label: m.nav_your_projects(),
			href: resolve('/projects'),
			key: 'G P',
			icon: 'folder'
		}
	];
	// Platform administrators only, as the server allows.
	const ADMIN_PLACES: Place[] = [
		{
			id: 'new-project',
			label: m.nav_new_project(),
			href: resolve('/projects/new'),
			icon: 'plus',
			keywords: ['create', 'add', 'project', 'owner', 'admin']
		},
		{
			id: 'admin',
			label: m.nav_all_projects(),
			href: resolve('/admin'),
			key: 'G A',
			icon: 'layers',
			group: m.nav_platform(),
			keywords: ['platform', 'admin', 'setup', 'ready']
		},
		{
			id: 'admin-platforms',
			label: m.nav_platforms(),
			href: resolve('/admin/platforms'),
			icon: 'server',
			group: m.nav_platform(),
			keywords: ['cluster', 'scheduler', 'slurm', 'storage', 'admin']
		},
		{
			id: 'admin-users',
			label: m.nav_users(),
			href: resolve('/admin/users'),
			key: 'G U',
			icon: 'users',
			group: m.nav_platform(),
			keywords: ['people', 'platform', 'admin', 'directory']
		},
		{
			id: 'admin-email',
			label: m.nav_email(),
			href: resolve('/admin/email'),
			key: 'G E',
			icon: 'mail',
			group: m.nav_platform(),
			keywords: ['smtp', 'mail', 'test', 'platform', 'admin', 'delivery']
		},
		{
			id: 'admin-limits',
			label: m.nav_usage_limits(),
			href: resolve('/admin/limits'),
			key: 'G L',
			icon: 'sliders-horizontal',
			group: m.nav_platform(),
			keywords: ['ceiling', 'quota', 'gpu', 'cpu', 'limit', 'platform', 'admin']
		},
		{
			id: 'admin-usage',
			label: m.nav_usage(),
			href: resolve('/admin/usage'),
			icon: 'chart-line',
			group: m.nav_platform(),
			keywords: ['gpu', 'hours', 'showback', 'accounting', 'export', 'csv', 'platform', 'admin']
		},
		{
			id: 'admin-settings',
			label: m.nav_runtime_settings(),
			href: resolve('/admin/settings'),
			key: 'G S',
			icon: 'settings',
			group: m.nav_platform(),
			keywords: ['config', 'configuration', 'drift', 'replica', 'install', 'platform', 'admin']
		},
		{
			id: 'admin-api-tokens',
			label: m.nav_all_api_tokens(),
			href: resolve('/admin/api-tokens'),
			icon: 'key-round',
			group: m.nav_platform(),
			keywords: ['token', 'key', 'revoke', 'service', 'platform', 'admin']
		},
		{
			id: 'admin-ci-access',
			label: m.nav_ci_access(),
			href: resolve('/admin/ci-access'),
			key: 'G X',
			icon: 'git-fork',
			group: m.nav_platform(),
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
					group: m.nav_recent(),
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
						label: m.nav_members(),
						group: name,
						icon: 'users',
						href: resolve('/projects/[id]', { id })
					},
					{
						id: 'executions',
						label: m.nav_executions(),
						group: name,
						keywords: ['run', 'job', 'slurm', 'log', 'output'],
						icon: 'terminal',
						href: resolve('/projects/[id]/executions', { id })
					},
					{
						id: 'limits',
						label: m.nav_usage_limits(),
						group: name,
						keywords: ['quota', 'gpu', 'cpu', 'walltime', 'limit'],
						icon: 'sliders-horizontal',
						href: resolve('/projects/[id]/limits', { id })
					},
					{
						id: 'usage',
						label: m.nav_gpu_usage(),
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
							label: m.nav_invitations(),
							group: name,
							keywords: ['invite', 'link'],
							icon: 'user-plus',
							href: resolve('/projects/[id]/invitations', { id })
						},
						{
							id: 'activity',
							label: m.nav_activity(),
							group: name,
							keywords: ['audit', 'history'],
							icon: 'activity',
							href: resolve('/projects/[id]/activity', { id })
						},
						{
							id: 'ci-access',
							label: m.nav_ci_access(),
							group: name,
							keywords: ['github', 'actions', 'workflow', 'oidc', 'service principal'],
							icon: 'git-fork',
							href: resolve('/projects/[id]/ci-access', { id })
						}
					);
				if (shell.admin)
					rows.push({
						id: 'setup',
						label: m.nav_setup(),
						group: name,
						detail: m.nav_platform(),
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
						group: m.nav_projects(),
						detail: roleLabel(p.role),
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
			get<{ users: DirectoryUser[] }>(`/api/admin/users?limit=5&q=${q(term)}`).catch(() => null),
			get<{ projects: AdminProject[] }>(`/api/admin/projects?limit=5&q=${q(term)}`).catch(
				() => null
			)
		]);
		// What's typed has changed since: this answer is for nobody.
		if (signal.aborted) return [];
		const mine = new Set(shell.projects.map((p) => p.id));
		const group = m.nav_everyone();
		return [
			...(projects?.projects ?? [])
				.filter((p) => !mine.has(p.id))
				.map((p): CommandItem => ({
					id: `project:${p.id}`,
					label: p.name,
					group,
					detail: m.nav_setup(),
					icon: 'layers',
					href: resolve('/admin/projects/[id]', { id: p.id }),
					level: () => projectLevel(p.id, p.name, null)
				})),
			...(people?.users ?? []).map((u): CommandItem => ({
				id: `user:${u.id}`,
				label: u.display_name || u.email || m.nav_unnamed_user(),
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

	// ---- Runs: a Slurm job ID or an Execution ID opens its run, in any of the user's Projects ----

	/** How long typing rests before the server is asked, besides the kit's own rest: 300 ms. */
	const LOOKUP_REST_MS = 300 - REST_MS;

	/** A run the lookup found (`/api/executions/lookup`): where it is and what it is, no more. */
	interface FoundRun {
		project_id: string;
		project_name: string;
		execution_id: string;
		state: string;
		function: { module: string; qualname: string } | null;
		attempt: number | null;
		matched_attempt: number;
	}

	/** Why a search offers no run to open. */
	type Said = 'none' | 'timeout' | 'unavailable' | 'failed';

	/** Thrown to the kit in place of an answer it must not keep: only a successful one is cached. */
	class Unkept extends Error {}

	const SAID: Record<Said, { icon: IconName; label: () => string }> = {
		none: { icon: 'search', label: m.find_none },
		timeout: { icon: 'timer', label: m.find_timeout },
		unavailable: { icon: 'cloud-off', label: m.find_unavailable },
		failed: { icon: 'triangle-exclamation-point', label: m.find_failed }
	};

	/**
	 * What the last search said for the query it was asked, when it found no run to open. Shown
	 * by `items` below: the kit keeps only successful answers, and these must not be kept, so
	 * that a run accepted since is found the next time the ID is typed.
	 */
	let said = $state.raw<{ query: string; why: Said } | null>(null);

	/** Why the server answered no runs: a search that read past its limit, a Nest without an
	 * Execution Registry, or any other failure. */
	function whyNot(error: unknown): Said {
		if (!(error instanceof ApiError)) return 'failed';
		if (error.code === 'listing_timeout') return 'timeout';
		return error.code === 'executions_unavailable' ? 'unavailable' : 'failed';
	}

	/**
	 * One run as a row. The label has the room in a palette row and the detail is cut at its end,
	 * so the label says which run it is (its function, else its short ID; a search by a job ID can
	 * find an attempt earlier than the latest one, said last as the least needed) and the detail
	 * says where it is and how it ended.
	 */
	function runRow(run: FoundRun): CommandItem {
		const id = run.execution_id.slice(0, 12);
		const name = run.function?.qualname;
		const earlier =
			run.attempt !== null && run.matched_attempt > 0 && run.matched_attempt < run.attempt;
		return {
			id: run.execution_id,
			label: [
				name || id,
				...(name ? [id] : []),
				...(earlier
					? [
							m.exec_list_matched_attempt({
								matched: String(run.matched_attempt),
								latest: String(run.attempt)
							})
						]
					: [])
			].join(' · '),
			group: m.nav_executions(),
			detail: [run.project_name, stateLabel(run.state)].join(' · '),
			icon: 'terminal',
			href: resolve('/projects/[id]/executions/[eid]', {
				id: run.project_id,
				eid: run.execution_id
			})
		};
	}

	/** Resolves when `ms` has passed, or as soon as `signal` aborts. */
	function rest(ms: number, signal: AbortSignal): Promise<void> {
		return new Promise((resolve) => {
			const done = () => {
				clearTimeout(timer);
				signal.removeEventListener('abort', done);
				resolve();
			};
			const timer = setTimeout(done, ms);
			signal.addEventListener('abort', done);
			if (signal.aborted) done();
		});
	}

	async function searchRuns(query: string, signal: AbortSignal): Promise<CommandItem[]> {
		// What was said of an earlier search is no longer this one's answer.
		said = null;
		// Nothing but a job ID or an Execution ID is asked of the server.
		if (!idLike(query)) return [];
		// Once typing rests; nothing is sent if what's typed changes meanwhile.
		await rest(LOOKUP_REST_MS, signal);
		if (signal.aborted) return [];
		try {
			const { matches } = await get<{ matches: FoundRun[] }>(
				`/api/executions/lookup?q=${q(query)}`
			);
			if (signal.aborted) return [];
			if (matches.length) return matches.map(runRow);
			said = { query, why: 'none' };
		} catch (error) {
			if (signal.aborted) return [];
			said = { query, why: whyNot(error) };
		}
		// Thrown, so the kit keeps none of it: asked again, the server is asked again.
		throw new Unkept();
	}

	/** Asks the server again for the runs of the query in the field. */
	function searchAgain() {
		const typed = palette.query;
		// Set through an empty query: the palette searches again what it is given anew.
		palette.query = '';
		palette.query = typed;
	}

	$effect(() =>
		palette.source({
			id: 'runs',
			items: (query) => {
				if (!said || said.query !== query) return [];
				const { icon, label } = SAID[said.why];
				return [
					{
						id: said.why,
						label: label(),
						group: m.nav_executions(),
						icon,
						// Found for what's typed, so it is listed for it alone.
						keywords: [query],
						// A run that isn't there, or a Nest that records none, is nothing to choose.
						// A search that failed is asked again by Enter, as its words say.
						...(said.why === 'none' || said.why === 'unavailable'
							? { disabled: true }
							: { stay: true, run: searchAgain })
					}
				];
			},
			search: searchRuns
		})
	);

	// ---- Actions: the appearance, and signing out -------------------------------------------

	// app.html's script set it before the first paint; the account menu changes it too, so each
	// opening reads it again.
	let theme = $state<Theme>(parseTheme(document.documentElement.dataset.theme));
	$effect(() => {
		if (palette.open) theme = parseTheme(document.documentElement.dataset.theme);
	});
	const THEMES: readonly [Theme, string, IconName][] = [
		['light', m.account_theme_light(), 'sun'],
		['dark', m.account_theme_dark(), 'moon'],
		['system', m.account_theme_system(), 'monitor']
	];
	const themeLevel = (): Level => ({
		id: 'theme',
		label: m.account_theme(),
		items: () =>
			THEMES.map(([value, label, icon]) => ({
				id: value,
				label,
				group: m.account_theme(),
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
	// A language to choose, only where this Nest offers more than English (NEST_CONSOLE_LANGUAGES).
	const LOCALES = offered();
	const languageLevel = (): Level => ({
		id: 'language',
		label: m.account_language(),
		items: () =>
			LOCALES.map((l) => ({
				id: l,
				label: languageName(l),
				group: m.account_language(),
				icon: 'globe',
				checked: getLocale() === l,
				run: () => {
					if (l !== getLocale())
						choose(l, saveLocale).catch((error) =>
							toast.error(m.account_language_failed({ why: describe(error) }))
						);
				}
			}))
	});

	$effect(() =>
		palette.source({
			id: 'actions',
			order: 3,
			items: (): CommandItem[] => [
				{
					id: 'theme',
					label: m.account_theme(),
					group: m.nav_actions(),
					keywords: ['appearance', 'dark', 'light'],
					icon: 'palette',
					level: themeLevel
				},
				...(LOCALES.length > 1
					? ([
							{
								id: 'language',
								label: m.account_language(),
								group: m.nav_actions(),
								keywords: ['language', 'locale', '語言', 'english', '中文'],
								icon: 'globe',
								level: languageLevel
							}
						] satisfies CommandItem[])
					: []),
				{
					id: 'sign-out',
					label: m.account_sign_out(),
					group: m.nav_actions(),
					keywords: ['log out'],
					icon: 'log-out',
					run: onsignout
				}
			]
		})
	);
</script>

<CommandPalette />
