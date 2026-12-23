<script lang="ts">
	import './layout.css';
	import {
		Button,
		HintLayer,
		hint,
		KeyboardLayer,
		Keymap,
		PaletteController,
		setKeymap,
		setPalette,
		Sheet,
		ShortcutSheet,
		toast,
		Toaster,
		type IconName
	} from '@cerulean-works/ui';
	import { tick } from 'svelte';
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { read, RETURN_KEY, SHELL, SIGN_OUT, signOut, type Session } from '#lib/api.ts';
	import Mark from '#lib/components/Mark.svelte';
	import CommandMenu from '#lib/components/shell/CommandMenu.svelte';
	import ResizeHandle from '#lib/components/ResizeHandle.svelte';
	import SignIn from '#lib/components/SignIn.svelte';
	import Sidebar from '#lib/components/shell/Sidebar.svelte';
	import SidebarToggleIcon from '#lib/components/shell/SidebarToggleIcon.svelte';
	import { adopt } from '#lib/i18n.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { dropShell, privilegedApi, refreshShell } from '#lib/shell.ts';
	import { readCookie, readWidth, saveCookie, SIDEBAR_COOKIE, SIDEBAR_W } from '#lib/widths.ts';
	import type { LayoutProps } from './$types';

	let { data, children }: LayoutProps = $props();

	// Wide windows show the sidebar beside the page, or a rail once it's hidden; narrow ones a
	// top bar that opens it as a drawer (Flock's shell).
	let collapsed = $state(readCookie(document.cookie, SIDEBAR_COOKIE) === 'collapsed');
	let sidebarW = $state(readWidth(SIDEBAR_W, readCookie(document.cookie, SIDEBAR_W.cookie)));
	let drawer = $state(false);
	/** The `?` sheet of keyboard shortcuts. */
	let sheet = $state(false);
	/** Why the sign-in page shows, when it isn't a first visit. */
	let notice = $state<string | null>(null);

	// One keymap and one palette for the app. Their places, shortcuts and rows are added while
	// someone is signed in (CommandMenu, and the sidebar's key below).
	// eslint-disable-next-line svelte/no-navigation-without-resolve -- places are built with resolve()
	const keymap = setKeymap(new Keymap({ navigate: (href) => void goto(href) }));
	const palette = setPalette(new PaletteController({ keymap }));

	async function setCollapsed(value: boolean) {
		collapsed = value;
		saveCookie(SIDEBAR_COOKIE, value ? 'collapsed' : 'open');
		// Focus left with the control that was removed: onto the one that undoes it.
		await tick();
		if (!document.activeElement || document.activeElement === document.body)
			document
				.querySelector<HTMLElement>(
					`[aria-label="${value ? m.shell_show_sidebar() : m.shell_hide_sidebar()}"]`
				)
				?.focus();
	}

	$effect(() => {
		if (!data.shell) return;
		return keymap.register({
			shortcuts: [
				{
					id: 'sidebar',
					label: m.shell_toggle_sidebar(),
					keys: '[',
					run: () => void setCollapsed(!collapsed)
				}
			]
		});
	});

	// The hidden sidebar's rail: its top-level places, as icons.
	const RAIL = $derived<{ label: string; href: string; icon: IconName; here: boolean }[]>([
		{ label: m.nav_home(), href: resolve('/'), icon: 'house', here: page.route.id === '/' },
		{
			label: m.nav_invitations(),
			href: resolve('/invitations'),
			icon: 'inbox',
			here: page.route.id === '/invitations'
		},
		{
			label: m.nav_connect(),
			href: resolve('/connect'),
			icon: 'plug',
			here: page.route.id === '/connect'
		}
	]);

	// The page shows at once; the sidebar's Projects and counts are read again behind it, so it
	// never shows access the server has since taken away. Read outside the navigation, so the
	// next one never waits for it.
	let first = true;
	afterNavigate(() => {
		drawer = false;
		if (first) first = false;
		else void refreshShell(fetch, privilegedApi(), invalidate);
	});

	// Signed in with a language chosen on another browser: the page reloads in it, once.
	$effect(() => {
		if (data.shell) adopt(data.shell.session.locale);
	});

	// Back from sign-in (always plain /console): on to the page it was started from.
	$effect(() => {
		if (!data.shell) return;
		let back: string | null = null;
		try {
			back = sessionStorage.getItem(RETURN_KEY);
			sessionStorage.removeItem(RETURN_KEY);
		} catch {
			// Storage refused: stay on Home.
		}
		// Only a page of this app: a hash route, never another address.
		if (back?.startsWith('#/') && location.hash !== back)
			// eslint-disable-next-line svelte/no-navigation-without-resolve
			void goto(resolve('/') + back.slice(2), { replaceState: true });
	});

	/** Signing out failed: the session may still be live, so say so and offer to try again. */
	let stuck = $state(false);
	/** Signed out from this page: the sign-in view shows at once, whatever the shell's reload. */
	let signedOut = $state(false);
	/** The sign-out request in flight: a second choice shares its answer rather than racing it. */
	let leaving: Promise<boolean> | null = null;

	// This browser's other Console tabs hear of a sign-out and read the shell again: the server's
	// answer, not the message, decides what they show.
	const tabs = typeof BroadcastChannel === 'function' ? new BroadcastChannel(SIGN_OUT) : null;

	async function leave() {
		// The menu that asked closes first, so nothing it does on closing can cut the request.
		drawer = false;
		palette.open = false;
		// A background read in flight now may answer for the session being ended: never shown.
		dropShell();
		const ok = await (leaving ??= signOut(fetch).finally(() => (leaving = null)));
		if (ok) dropShell();
		stuck = !ok;
		if (ok) {
			notice = m.shell_signed_out();
			signedOut = true;
			tabs?.postMessage('signed-out');
		}
		await invalidate(SHELL);
	}

	/** When the server last answered an unprompted check; a check that failed doesn't count. */
	let checked = 0;
	/** The last unprompted check couldn't reach Nest. */
	let unreachable = false;
	const RECHECK_MS = 15_000;
	/** The unprompted check in flight, and the reason a signed-out answer is shown with. */
	let checking: Promise<void> | null = null;
	let checkWhy: string | null = null;
	/** A sign-out was announced while a check was in flight: read once more after it. */
	let again = false;

	/**
	 * The session may have ended elsewhere (another tab or window, the CLI, a revocation). A check
	 * nobody asked for only reads `/auth/session`, and changes the page only on the server's own
	 * answer: signed out, or signed in as someone else. Unreachable, it keeps the page and whatever
	 * was typed on it; a navigation or Try again reads the whole shell as before.
	 */
	function recheck(why: string | null = null): Promise<void> {
		if (why) checkWhy = why;
		if (checking) {
			// One request at a time. A refocus shares the check in flight; a sign-out announced
			// meanwhile can't, since that check's answer may predate it: one more read follows.
			if (why) again = true;
			return checking;
		}
		checking = (async () => {
			do {
				again = false;
				await probe();
			} while (again);
		})().finally(() => {
			checking = null;
			checkWhy = null;
		});
		return checking;
	}

	async function probe() {
		const shell = data.shell;
		if (!shell || signedOut) return;
		let session: Session | null;
		try {
			session = await read<Session>(fetch, '/auth/session');
		} catch {
			// Said once until Nest answers again: the page may be out of date, nothing more.
			if (!unreachable) toast.error(m.shell_unreachable());
			unreachable = true;
			return;
		}
		unreachable = false;
		checked = Date.now();
		// A sign-out may have finished while this check waited: its answer no longer counts.
		if (signedOut || data.shell !== shell) return;
		if (session?.user_id === shell.session.user_id) return;
		// Signed out or someone else: nothing read for the old session may be shown now.
		dropShell();
		if (!session) {
			notice = checkWhy;
			signedOut = true;
		}
		await invalidate(SHELL);
	}

	$effect(() => {
		if (!tabs) return;
		tabs.onmessage = () => {
			// A sidebar read in flight may have been answered before that sign-out: never shown.
			dropShell();
			void recheck(m.shell_signed_out());
		};
		return () => tabs.close();
	});

	function onvisibilitychange() {
		if (document.visibilityState === 'visible' && Date.now() - checked >= RECHECK_MS)
			void recheck();
	}

	/** Past the sidebar to the page. A link to `#main` would be a route in the hash router. */
	function skip(e: MouseEvent) {
		e.preventDefault();
		document.querySelector<HTMLElement>('#main')?.focus();
	}
</script>

<svelte:document {onvisibilitychange} />

{#if stuck}
	<SignIn
		title={m.shell_sign_out_failed_title()}
		message={m.shell_sign_out_failed()}
		onretry={leave}
	/>
{:else if signedOut}
	<SignIn title={m.signin_title()} message={notice} />
{:else if data.failed}
	<SignIn
		title={m.shell_unavailable_title()}
		message={m.shell_unavailable()}
		onretry={() => invalidate(SHELL)}
	/>
{:else if !data.shell}
	<SignIn title={m.signin_title()} message={notice} />
{:else}
	<a
		href="#main"
		onclick={skip}
		class="fixed top-2 left-2 z-50 -translate-y-16 rounded-md bg-background px-3 py-1.5 text-body font-medium shadow-popover focus-visible:translate-y-0"
		>{m.shell_skip()}</a
	>
	<div class="flex h-full">
		{#if !collapsed}
			<aside
				class="relative hidden flex-none border-r border-divider bg-sidebar md:block"
				style:width="{sidebarW}px"
			>
				<Sidebar
					shell={data.shell}
					oncollapse={() => setCollapsed(true)}
					onsignout={leave}
					onsearch={() => palette.show()}
				/>
				<ResizeHandle
					value={sidebarW}
					bounds={SIDEBAR_W}
					label={m.shell_resize_sidebar()}
					oncollapse={() => setCollapsed(true)}
					onresize={(px) => (sidebarW = px)}
					oncommit={(px) => saveCookie(SIDEBAR_W.cookie, px)}
				/>
			</aside>
		{:else}
			<aside
				class="relative hidden w-12 flex-none flex-col items-center border-r border-divider bg-sidebar md:flex"
				aria-label={m.shell_sidebar()}
			>
				<!-- The edge opens it again, as a click on the open sidebar's edge closes it: the same
				     7px target and hover line. The Show sidebar button is its keyboard way. -->
				<Button
					variant="ghost"
					tabindex={-1}
					aria-hidden="true"
					class="group/edge absolute inset-y-0 -right-1 z-10 h-auto w-[7px] cursor-e-resize rounded-none border-0 p-0 hover:bg-transparent"
					{@attach hint(m.shell_open_edge_hint())}
					onclick={() => setCollapsed(false)}
				>
					<span class="absolute inset-y-0 left-[3px] w-px bg-transparent group-hover/edge:bg-border"
					></span>
				</Button>
				<div class="flex h-11 flex-none items-center">
					<Button
						variant="ghost"
						size="icon-sm"
						class="text-muted-foreground hover:bg-sidebar-accent"
						aria-label={m.shell_show_sidebar()}
						{@attach hint(m.shell_show_sidebar_hint())}
						onclick={() => setCollapsed(false)}
					>
						<SidebarToggleIcon open={false} />
					</Button>
				</div>
				{#each RAIL as item (item.label)}
					<Button
						variant="ghost"
						size="icon-sm"
						icon={item.icon}
						class={['mt-1 text-muted-foreground', item.here && 'bg-selection text-foreground']}
						href={item.href}
						aria-current={item.here ? 'page' : undefined}
						aria-label={item.label}
						{@attach hint(item.label)}
					/>
				{/each}
			</aside>
		{/if}
		<div class="flex min-w-0 flex-1 flex-col bg-background">
			<header
				class="flex h-11 flex-none items-center gap-2 border-b border-divider bg-sidebar px-3 md:hidden"
			>
				<Button
					variant="ghost"
					size="icon-sm"
					icon="menu"
					class="text-muted-foreground"
					aria-label={m.shell_show_sidebar()}
					{@attach hint(m.shell_show_sidebar())}
					onclick={() => (drawer = true)}
				/>
				<a href={resolve('/')} class="flex items-center gap-2 rounded-md">
					<Mark class="size-4" />
					<span class="text-large font-semibold">{m.app_name()}</span>
				</a>
			</header>
			<!-- The app's one landmark: each page's header and scrolling content sit inside it. -->
			<main id="main" class="flex min-h-0 flex-1 flex-col focus-visible:outline-none" tabindex="-1">
				{@render children()}
			</main>
		</div>
	</div>

	<Sheet.Root bind:open={drawer}>
		<Sheet.Content side="left" class="w-72 gap-0 p-0" showCloseButton={false}>
			<Sheet.Title class="sr-only">{m.shell_navigation()}</Sheet.Title>
			<Sidebar
				shell={data.shell}
				drawer
				oncollapse={() => (drawer = false)}
				onsignout={leave}
				onsearch={() => {
					drawer = false;
					palette.show();
				}}
			/>
		</Sheet.Content>
	</Sheet.Root>
	<KeyboardLayer onpalette={() => palette.toggle()} onsheet={() => (sheet = true)} />
	<CommandMenu shell={data.shell} onsignout={leave} />
	<ShortcutSheet bind:open={sheet} />
{/if}

<HintLayer />
<Toaster />
