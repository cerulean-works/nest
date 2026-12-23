<script lang="ts">
	import { Avatar, DropdownMenu, Icon, toast, type IconName } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Session } from '#lib/api.ts';
	import { choose, getLocale, languageName, offered, saveLocale } from '#lib/i18n.ts';
	import { describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { parseTheme, setTheme, type Theme } from '#lib/theme.ts';

	interface Props {
		session: Session;
		/** A platform administrator: the menu says so. */
		admin: boolean;
		onsignout: () => void;
	}

	let { session, admin, onsignout }: Props = $props();

	const name = $derived(session.display_name || session.email || m.account_signed_in());

	// app.html's script set it before the first paint; the menu only reads and changes it.
	let theme = $state<Theme>(parseTheme(document.documentElement.dataset.theme));

	const THEMES: readonly { value: Theme; label: string; icon: IconName }[] = [
		{ value: 'light', label: m.account_theme_light(), icon: 'sun' },
		{ value: 'dark', label: m.account_theme_dark(), icon: 'moon' },
		{ value: 'system', label: m.account_theme_system(), icon: 'monitor' }
	];

	// Only where this Nest offers more than English (NEST_CONSOLE_LANGUAGES).
	const LOCALES = offered();
	const locale = getLocale();

	async function pick(value: string) {
		const next = LOCALES.find((l) => l === value);
		if (!next || next === locale) return;
		try {
			await choose(next, saveLocale);
		} catch (error) {
			toast.error(m.account_language_failed({ why: describe(error) }));
		}
	}
</script>

<!-- Who is signed in: the appearance, their API tokens and signing out. -->
<DropdownMenu.Root>
	<DropdownMenu.Trigger
		variant="ghost"
		class="h-auto w-full justify-start gap-2.5 px-2 py-1.5 text-left font-normal hover:bg-sidebar-accent aria-expanded:bg-sidebar-accent"
		aria-label={m.account_label({ name })}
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
				<span class="truncate text-small text-muted-foreground">{m.account_platform_admin()}</span>
			{/if}
		</div>
		<DropdownMenu.Separator />
		<DropdownMenu.Group>
			<DropdownMenu.GroupHeading>{m.account_theme()}</DropdownMenu.GroupHeading>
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
		{#if LOCALES.length > 1}
			<DropdownMenu.Separator />
			<DropdownMenu.Group>
				<DropdownMenu.GroupHeading>{m.account_language()}</DropdownMenu.GroupHeading>
				<DropdownMenu.RadioGroup value={locale} onValueChange={(value: string) => pick(value)}>
					{#each LOCALES as l (l)}
						<DropdownMenu.RadioItem value={l}>
							<span lang={l}>{languageName(l)}</span>
						</DropdownMenu.RadioItem>
					{/each}
				</DropdownMenu.RadioGroup>
			</DropdownMenu.Group>
		{/if}
		<DropdownMenu.Separator />
		<DropdownMenu.Item icon="key-round" href={resolve('/account/api-tokens')}
			>{m.nav_api_tokens()}</DropdownMenu.Item
		>
		<DropdownMenu.Item icon="log-out" onSelect={onsignout}>{m.account_sign_out()}</DropdownMenu.Item
		>
	</DropdownMenu.Content>
</DropdownMenu.Root>
