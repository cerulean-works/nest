<script lang="ts">
	import { Keymap, PaletteController, setKeymap, setPalette } from '@cerulean-works/ui';
	import type { Shell } from '#lib/api.ts';
	import AccountMenu from '#lib/components/shell/AccountMenu.svelte';
	import CommandMenu from '#lib/components/shell/CommandMenu.svelte';

	let { shell, ready }: { shell: Shell; ready: (palette: PaletteController) => void } = $props();
	// As the root layout sets them up.
	const keymap = setKeymap(new Keymap({ navigate: () => {} }));
	const palette = setPalette(new PaletteController({ keymap }));
	// svelte-ignore state_referenced_locally
	ready(palette);
</script>

<!-- Both menus that choose the appearance, mounted together as on every page. -->
<AccountMenu session={shell.session} admin={shell.admin} onsignout={() => {}} />
<CommandMenu {shell} onsignout={() => {}} />
