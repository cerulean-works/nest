<script lang="ts">
	import './layout.css';
	import {
		Button,
		HintLayer,
		hint,
		KeyboardLayer,
		Keymap,
		NavigationProgress,
		PaletteController,
		placeAt,
		setKeymap,
		setPalette,
		setSidebar,
		ShortcutSheet,
		Sidebar,
		SidebarState,
		SidebarToggle,
		toast,
		Toaster
	} from '@cerulean-works/ui';
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { navigating, page } from '$app/state';
	import { read, RETURN_KEY, SHELL, SIGN_OUT, signOut, type Session } from '#lib/api.ts';
	import Mark from '#lib/components/Mark.svelte';
	import CommandMenu from '#lib/components/shell/CommandMenu.svelte';
	import SignIn from '#lib/components/SignIn.svelte';
	import AccountMenu from '#lib/components/shell/AccountMenu.svelte';
	import SidebarLists from '#lib/components/shell/SidebarLists.svelte';
	import { recent } from '#lib/recent.ts';
	import { dropShell, privilegedApi, refreshShell } from '#lib/shell.ts';
	import type { LayoutProps } from './$types';

	let { data, children }: LayoutProps = $props();

	// The shared sidebar: beside the page in a wide window, hidden fully by `[`; a drawer in a
	// narrow one. While it is hidden, each page header shows the button that brings it back.
	const sidebar = setSidebar(new SidebarState({ key: 'nest.console.sidebar' }));
	// Recent is kept per user: known before any page records a visit, so none is kept outside it.
	$effect.pre(() => {
		if (data.shell) recent.use(data.shell.session.user_id);
	});
	/** The `?` sheet of keyboard shortcuts. */
	let sheet = $state(false);
	/** Why the sign-in page shows, when it isn't a first visit. */
	let notice = $state<string | null>(null);

	// One keymap and one palette for the app. Their places, shortcuts and rows are added while
	// someone is signed in (CommandMenu, and the sidebar's key below).
	// eslint-disable-next-line svelte/no-navigation-without-resolve -- places are built with resolve()
	const keymap = setKeymap(new Keymap({ navigate: (href) => void goto(href) }));
	const palette = setPalette(new PaletteController({ keymap }));

	// The page's place for the sidebar. ui's placeAt reads a root place as a prefix of every path
	// (mailed to 032): on a page no other place covers, none is current, not Home.
	// The route is in the address's hash, as the places' hrefs are (`#/invitations`).
	const here = $derived(page.url.hash.split('?')[0] || resolve('/'));
	const sidebarPath = $derived(
		here === resolve('/') ||
			placeAt(
				keymap.places.filter((p) => p.nav !== false && p.href !== resolve('/')),
				here
			)
			? here
			: ''
	);

	// The page shows at once; the sidebar's Projects and counts are read again behind it, so it
	// never shows access the server has since taken away. Read outside the navigation, so the
	// next one never waits for it.
	let first = true;
	afterNavigate(() => {
		sidebar.chosen();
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
		sidebar.chosen();
		palette.open = false;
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
			if (!unreachable) toast.error('Nest couldn’t be reached. This page may be out of date.');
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

	/** Past the sidebar to the page. A link to `#main` would be a route in the hash router. */
	function skip(e: MouseEvent) {
		e.preventDefault();
		document.querySelector<HTMLElement>('#main')?.focus();
	}
</script>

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
		class="fixed top-2 left-2 z-50 -translate-y-16 rounded-md bg-background px-3 py-1.5 text-body font-medium shadow-popover focus-visible:translate-y-0"
		>Skip to content</a
	>
	<div class="flex h-full">
		<Sidebar path={sidebarPath}>
			{#snippet header()}
				<!-- 44px, level with the page's header row. The mark sits in the rows' icon slot and the
				     name on their labels' edge. -->
				<a href={resolve('/')} class="flex h-7 min-w-0 flex-1 items-center gap-2 rounded-md px-1">
					<Mark class="mx-1 size-4" />
					<span class="text-large font-semibold">Nest</span>
				</a>
				<Button
					variant="ghost"
					size="icon-bar"
					icon="search"
					aria-label="Search"
					{@attach hint('Search  ⌘ K')}
					onclick={() => {
						sidebar.chosen();
						palette.show();
					}}
				/>
				<SidebarToggle />
			{/snippet}
			<SidebarLists shell={data.shell} />
			{#snippet footer()}
				<AccountMenu session={data.shell!.session} admin={data.shell!.admin} onsignout={leave} />
			{/snippet}
		</Sidebar>
		<!-- The app's one landmark: each page's header and scrolling content sit inside it. -->
		<main
			id="main"
			class="flex min-h-0 min-w-0 flex-1 flex-col bg-background focus-visible:outline-none"
			tabindex="-1"
		>
			{@render children()}
		</main>
	</div>

	<KeyboardLayer onpalette={() => palette.toggle()} onsheet={() => (sheet = true)} />
	<CommandMenu shell={data.shell} onsignout={leave} />
	<ShortcutSheet bind:open={sheet} />
{/if}

<!-- A slow page load shows a thin mark at the top; a quick one shows nothing. -->
<NavigationProgress loading={!!navigating.to} />
<HintLayer />
<Toaster />
