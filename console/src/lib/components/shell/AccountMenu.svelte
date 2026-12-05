<script lang="ts">
	import ChevronsUpDownIcon from '@lucide/svelte/icons/chevrons-up-down';
	import LogOutIcon from '@lucide/svelte/icons/log-out';
	import MonitorIcon from '@lucide/svelte/icons/monitor';
	import MoonIcon from '@lucide/svelte/icons/moon';
	import SunIcon from '@lucide/svelte/icons/sun';
	import type { Session } from '#lib/api.ts';
	import Avatar from '#lib/components/Avatar.svelte';
	import * as DropdownMenu from '#lib/components/ui/dropdown-menu/index.js';
	import { parseTheme, setTheme, type Theme } from '#lib/theme.ts';

	interface Props {
		session: Session;
		/** A platform administrator: the menu says so. */
		admin: boolean;
		onsignout: () => void;
	}

	let { session, admin, onsignout }: Props = $props();

	const name = $derived(session.display_name || session.email || 'Signed in');

	// app.html's script set it before the first paint; the menu only reads and changes it.
	let theme = $state<Theme>(parseTheme(document.documentElement.dataset.theme));

	// Menu rows lead with a 24px-wide slot and an 8px gap, so avatars and icons share a column and
	// every label starts at the same place (Flock's account menu).
	const ROW = 'gap-2';
	const SLOT = 'grid w-6 flex-none place-items-center';
	const THEMES = [
		{ value: 'light', label: 'Light', icon: SunIcon },
		{ value: 'dark', label: 'Dark', icon: MoonIcon },
		{ value: 'system', label: 'System', icon: MonitorIcon }
	] as const;
</script>

<!-- Who is signed in: the appearance and signing out. -->
<DropdownMenu.Root>
	<DropdownMenu.Trigger
		class="group flex w-full items-center gap-3 rounded-lg px-2 py-2 text-left outline-none hover:bg-sidebar-accent focus-visible:ring-3 focus-visible:ring-ring/50 aria-expanded:bg-sidebar-accent"
		aria-label="Account: {name}"
	>
		<Avatar {name} />
		<span class="grid min-w-0 flex-1 leading-tight">
			<span class="truncate font-medium">{name}</span>
			{#if session.email && session.email !== name}
				<span class="truncate text-xs text-muted-foreground">{session.email}</span>
			{/if}
		</span>
		<ChevronsUpDownIcon class="size-4 flex-none text-muted-foreground" />
	</DropdownMenu.Trigger>
	<DropdownMenu.Content
		side="top"
		align="start"
		class="w-(--bits-dropdown-menu-anchor-width) min-w-60"
	>
		<DropdownMenu.Group>
			<DropdownMenu.Label class={['flex items-center font-normal', ROW]}>
				<span class={SLOT}><Avatar {name} class="size-6 text-[10px]" /></span>
				<span class="grid min-w-0 leading-tight">
					<span class="truncate font-medium text-foreground">{name}</span>
					{#if session.email}
						<span class="truncate text-xs text-muted-foreground">{session.email}</span>
					{/if}
					{#if admin}
						<span class="truncate text-xs text-muted-foreground">Platform administrator</span>
					{/if}
				</span>
			</DropdownMenu.Label>
		</DropdownMenu.Group>
		<DropdownMenu.Separator />
		<DropdownMenu.Group>
			<DropdownMenu.Label class="text-xs font-normal text-muted-foreground"
				>Theme</DropdownMenu.Label
			>
			<DropdownMenu.RadioGroup
				bind:value={theme}
				onValueChange={(value) => setTheme(parseTheme(value))}
			>
				{#each THEMES as t (t.value)}
					<DropdownMenu.RadioItem value={t.value} class={ROW}>
						<span class={SLOT}><t.icon class="text-muted-foreground" /></span>
						{t.label}
					</DropdownMenu.RadioItem>
				{/each}
			</DropdownMenu.RadioGroup>
		</DropdownMenu.Group>
		<DropdownMenu.Separator />
		<DropdownMenu.Item class={ROW} onSelect={onsignout}>
			<span class={SLOT}><LogOutIcon class="text-muted-foreground" /></span> Sign out
		</DropdownMenu.Item>
	</DropdownMenu.Content>
</DropdownMenu.Root>
