<script lang="ts">
	import './layout.css';
	import HouseIcon from '@lucide/svelte/icons/house';
	import InboxIcon from '@lucide/svelte/icons/inbox';
	import MenuIcon from '@lucide/svelte/icons/menu';
	import PlugIcon from '@lucide/svelte/icons/plug';
	import { tick } from 'svelte';
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { read, RETURN_KEY, SHELL, SIGN_OUT, signOut, type Session } from '#lib/api.ts';
	import HintLayer from '#lib/components/HintLayer.svelte';
	import Mark from '#lib/components/Mark.svelte';
	import Notes from '#lib/components/Notes.svelte';
	import CommandMenu from '#lib/components/shell/CommandMenu.svelte';
	import ResizeHandle from '#lib/components/ResizeHandle.svelte';
	import SignIn from '#lib/components/SignIn.svelte';
	import Sidebar from '#lib/components/shell/Sidebar.svelte';
	import SidebarToggleIcon from '#lib/components/shell/SidebarToggleIcon.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import * as Sheet from '#lib/components/ui/sheet/index.js';
	import { hint } from '#lib/hint.svelte.ts';
	import { dropShell, privilegedApi, refreshShell } from '#lib/shell.ts';
	import { notify } from '#lib/notify.svelte.ts';
	import { readCookie, readWidth, saveCookie, SIDEBAR_COOKIE, SIDEBAR_W } from '#lib/widths.ts';
	import type { LayoutProps } from './$types';

	let { data, children }: LayoutProps = $props();

	// Wide windows show the sidebar beside the page, or a rail once it's hidden; narrow ones a
	// top bar that opens it as a drawer (Flock's shell).
	let collapsed = $state(readCookie(document.cookie, SIDEBAR_COOKIE) === 'collapsed');
	let sidebarW = $state(readWidth(SIDEBAR_W, readCookie(document.cookie, SIDEBAR_W.cookie)));
	let drawer = $state(false);
	/** The command menu (Cmd+K or Ctrl+K). */
	let palette = $state(false);
	/** Why the sign-in page shows, when it isn't a first visit. */
	let notice = $state<string | null>(null);

	async function setCollapsed(value: boolean) {
		collapsed = value;
		saveCookie(SIDEBAR_COOKIE, value ? 'collapsed' : 'open');
		// Focus left with the control that was removed: onto the one that undoes it.
		await tick();
		if (!document.activeElement || document.activeElement === document.body)
			document
				.querySelector<HTMLElement>(`[aria-label="${value ? 'Show sidebar' : 'Hide sidebar'}"]`)
				?.focus();
	}

	// The hidden sidebar's rail: its top-level places, as icons.
	const RAIL = $derived([
		{ label: 'Home', href: resolve('/'), icon: HouseIcon, here: page.route.id === '/' },
		{
			label: 'Invitations',
			href: resolve('/invitations'),
			icon: InboxIcon,
			here: page.route.id === '/invitations'
		},
		{
			label: 'Connect',
			href: resolve('/connect'),
			icon: PlugIcon,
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
		palette = false;
		// A background read in flight now may answer for the session being ended: never shown.
		dropShell();
		const ok = await (leaving ??= signOut(fetch).finally(() => (leaving = null)));
		if (ok) dropShell();
		stuck = !ok;
		if (ok) {
			notice = 'You have signed out.';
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
			if (!unreachable) notify('Nest couldn’t be reached. This page may be out of date.', 'bad');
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
			void recheck('You have signed out.');
		};
		return () => tabs.close();
	});

	function onvisibilitychange() {
		if (document.visibilityState === 'visible' && Date.now() - checked >= RECHECK_MS)
			void recheck();
	}

	/** `[` hides or shows the sidebar, as in Flock, unless someone is typing. */
	function onkeydown(e: KeyboardEvent) {
		// Cmd+K (Ctrl+K elsewhere) opens the command menu from anywhere, a field included.
		if (e.key.toLowerCase() === 'k' && (e.metaKey || e.ctrlKey) && !e.altKey && data.shell) {
			e.preventDefault();
			palette = !palette;
			return;
		}
		if (e.key !== '[' || e.metaKey || e.ctrlKey || e.altKey || e.defaultPrevented) return;
		const t = e.target as HTMLElement | null;
		if (t?.closest('input, textarea, select, [contenteditable]:not([contenteditable=false])'))
			return;
		e.preventDefault();
		void setCollapsed(!collapsed);
	}

	/** Past the sidebar to the page. A link to `#main` would be a route in the hash router. */
	function skip(e: MouseEvent) {
		e.preventDefault();
		document.querySelector<HTMLElement>('#main')?.focus();
	}
</script>

<svelte:window {onkeydown} />
<svelte:document {onvisibilitychange} />

{#if stuck}
	<SignIn
		title="Couldn’t sign out"
		message="Nest could not end your session. Try again."
		onretry={leave}
	/>
{:else if signedOut}
	<SignIn title="Sign in to Nest" message={notice} />
{:else if data.failed}
	<SignIn
		title="Nest is unavailable"
		message="Nest could not be reached. Check your connection and try again."
		onretry={() => invalidate(SHELL)}
	/>
{:else if !data.shell}
	<SignIn title="Sign in to Nest" message={notice} />
{:else}
	<a
		href="#main"
		onclick={skip}
		class="fixed top-2 left-2 z-50 -translate-y-16 rounded-md bg-background px-3 py-1.5 text-[13px] font-medium shadow-md outline-none focus-visible:translate-y-0 focus-visible:ring-3 focus-visible:ring-ring/50"
		>Skip to content</a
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
					onsearch={() => (palette = true)}
				/>
				<ResizeHandle
					value={sidebarW}
					bounds={SIDEBAR_W}
					label="Resize sidebar"
					oncollapse={() => setCollapsed(true)}
					onresize={(px) => (sidebarW = px)}
					oncommit={(px) => saveCookie(SIDEBAR_W.cookie, px)}
				/>
			</aside>
		{:else}
			<aside
				class="relative hidden w-12 flex-none flex-col items-center border-r border-divider bg-sidebar md:flex"
				aria-label="Sidebar"
			>
				<!-- The edge opens it again, as a click on the open sidebar's edge closes it: the same
				     7px target and hover line. The Show sidebar button is its keyboard way. -->
				<button
					type="button"
					tabindex="-1"
					aria-hidden="true"
					class="group/edge absolute inset-y-0 -right-[4px] z-10 w-[7px] cursor-e-resize outline-none"
					{@attach hint('Click to open  [')}
					onclick={() => setCollapsed(false)}
				>
					<span
						class="absolute inset-y-0 left-[3px] w-px bg-transparent transition-colors group-hover/edge:bg-border"
					></span>
				</button>
				<div class="flex h-10 flex-none items-center">
					<Button
						variant="ghost"
						size="icon-sm"
						class="text-muted-foreground hover:bg-sidebar-accent"
						aria-label="Show sidebar"
						{@attach hint('Show sidebar  [')}
						onclick={() => setCollapsed(false)}
					>
						<SidebarToggleIcon open={false} />
					</Button>
				</div>
				{#each RAIL as item (item.label)}
					<Button
						variant="ghost"
						size="icon-sm"
						class={['mt-1 text-muted-foreground', item.here && 'bg-nest-wash text-foreground']}
						href={item.href}
						aria-current={item.here ? 'page' : undefined}
						aria-label={item.label}
						{@attach hint(item.label)}
					>
						<item.icon />
					</Button>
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
					class="text-muted-foreground"
					aria-label="Show sidebar"
					{@attach hint('Show sidebar')}
					onclick={() => (drawer = true)}
				>
					<MenuIcon />
				</Button>
				<a
					href={resolve('/')}
					class="flex items-center gap-2 rounded-md outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
				>
					<Mark class="size-4" />
					<span class="text-[16px] font-semibold tracking-[-0.015em]">Nest</span>
				</a>
			</header>
			{@render children()}
		</div>
	</div>

	<Sheet.Root bind:open={drawer}>
		<Sheet.Content side="left" class="w-72 gap-0 p-0" showCloseButton={false}>
			<Sheet.Title class="sr-only">Navigation</Sheet.Title>
			<Sidebar
				shell={data.shell}
				drawer
				oncollapse={() => (drawer = false)}
				onsignout={leave}
				onsearch={() => {
					drawer = false;
					palette = true;
				}}
			/>
		</Sheet.Content>
	</Sheet.Root>
	<CommandMenu bind:open={palette} shell={data.shell} onsignout={leave} />
{/if}

<HintLayer />
<Notes />
