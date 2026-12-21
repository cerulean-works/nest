<script lang="ts">
	import { Avatar, DropdownMenu, Icon, type IconName } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Session } from '#lib/api.ts';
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

	const THEMES: readonly { value: Theme; label: string; icon: IconName }[] = [
		{ value: 'light', label: 'Light', icon: 'sun' },
		{ value: 'dark', label: 'Dark', icon: 'moon' },
		{ value: 'system', label: 'System', icon: 'monitor' }
	];
</script>

<!-- Who is signed in: the appearance, their API tokens and signing out. -->
<DropdownMenu.Root>
	<DropdownMenu.Trigger
		variant="ghost"
		class="h-auto w-full justify-start gap-2.5 px-2 py-1.5 text-left font-normal hover:bg-sidebar-accent aria-expanded:bg-sidebar-accent"
		aria-label="Account: {name}"
	>
		<Avatar {name} size="md" decorative />
		<span class="grid min-w-0 flex-1">
			<span class="truncate font-medium">{name}</span>
			{#if session.email && session.email !== name}
				<span class="truncate text-small text-muted-foreground">{session.email}</span>
			{/if}
		</span>
		<Icon name="chevrons-up-down" size="sm" class="text-muted-foreground" />
	</DropdownMenu.Trigger>
	<DropdownMenu.Content
		side="top"
		align="start"
		class="w-(--bits-dropdown-menu-anchor-width) min-w-60"
	>
		<div class="grid px-2 py-1.5 text-body">
			<span class="truncate font-medium text-foreground">{name}</span>
			{#if session.email}
				<span class="truncate text-small text-muted-foreground">{session.email}</span>
			{/if}
			{#if admin}
				<span class="truncate text-small text-muted-foreground">Platform administrator</span>
			{/if}
		</div>
		<DropdownMenu.Separator />
		<DropdownMenu.Group>
			<DropdownMenu.GroupHeading>Theme</DropdownMenu.GroupHeading>
			<DropdownMenu.RadioGroup
				bind:value={theme}
				onValueChange={(value: string) => setTheme(parseTheme(value))}
			>
				{#each THEMES as t (t.value)}
					<DropdownMenu.RadioItem value={t.value}>
						<span class="flex items-center gap-2">
							<Icon name={t.icon} size="sm" class="text-muted-foreground" />
							{t.label}
						</span>
					</DropdownMenu.RadioItem>
				{/each}
			</DropdownMenu.RadioGroup>
		</DropdownMenu.Group>
		<DropdownMenu.Separator />
		<DropdownMenu.Item icon="key-round" href={resolve('/account/api-tokens')}
			>API tokens</DropdownMenu.Item
		>
		<DropdownMenu.Item icon="log-out" onSelect={onsignout}>Sign out</DropdownMenu.Item>
	</DropdownMenu.Content>
</DropdownMenu.Root>
