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
		Toaster,
		type IconName
	} from '@cerulean-works/ui';
	import { tick } from 'svelte';
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { RETURN_KEY, SHELL, signOut } from '#lib/api.ts';
	import Mark from '#lib/components/Mark.svelte';
	import CommandMenu from '#lib/components/shell/CommandMenu.svelte';
	import ResizeHandle from '#lib/components/ResizeHandle.svelte';
	import SignIn from '#lib/components/SignIn.svelte';
	import Sidebar from '#lib/components/shell/Sidebar.svelte';
	import SidebarToggleIcon from '#lib/components/shell/SidebarToggleIcon.svelte';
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
				.querySelector<HTMLElement>(`[aria-label="${value ? 'Show sidebar' : 'Hide sidebar'}"]`)
				?.focus();
	}

	$effect(() => {
		if (!data.shell) return;
		return keymap.register({
			shortcuts: [
				{
					id: 'sidebar',
					label: 'Hide or show the sidebar',
					keys: '[',
					run: () => void setCollapsed(!collapsed)
				}
			]
		});
	});

	// The hidden sidebar's rail: its top-level places, as icons.
	const RAIL = $derived<{ label: string; href: string; icon: IconName; here: boolean }[]>([
		{ label: 'Home', href: resolve('/'), icon: 'house', here: page.route.id === '/' },
		{
			label: 'Invitations',
			href: resolve('/invitations'),
			icon: 'inbox',
			here: page.route.id === '/invitations'
		},
		{
			label: 'Connect',
			href: resolve('/connect'),
			icon: 'plug',
			here: page.route.id === '/connect'
		}
	]);

	// The page shows at once; the sidebar's Projects and counts are read again behind it, so it
	// never shows access the server has since taken away.
	let first = true;
	afterNavigate(() => {
		drawer = false;
		if (first) first = false;
		else void invalidate(SHELL);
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

	async function leave() {
		stuck = !(await signOut(fetch));
		if (!stuck) notice = 'You have signed out.';
		await invalidate(SHELL);
	}

	/** Past the sidebar to the page. A link to `#main` would be a route in the hash router. */
	function skip(e: MouseEvent) {
		e.preventDefault();
		document.querySelector<HTMLElement>('#main')?.focus();
	}
</script>

{#if stuck}
	<SignIn
		title="Couldn’t sign out"
		message="Nest could not end your session. Try again."
		onretry={leave}
	/>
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
				<Button
					variant="ghost"
					tabindex={-1}
					aria-hidden="true"
					class="group/edge absolute inset-y-0 -right-1 z-10 h-auto w-[7px] cursor-e-resize rounded-none border-0 p-0 hover:bg-transparent"
					{@attach hint('Click to open  [')}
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
					aria-label="Show sidebar"
					{@attach hint('Show sidebar')}
					onclick={() => (drawer = true)}
				/>
				<a href={resolve('/')} class="flex items-center gap-2 rounded-md">
					<Mark class="size-4" />
					<span class="text-large font-semibold">Nest</span>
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
			<Sheet.Title class="sr-only">Navigation</Sheet.Title>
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
