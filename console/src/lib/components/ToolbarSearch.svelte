<script lang="ts">
	import { Icon, Input } from '@cerulean-works/ui';

	interface Props {
		/** What it searches, for a screen reader: "Search projects". */
		label: string;
		value: string;
	}

	let { label, value = $bindable() }: Props = $props();
</script>

<!-- A page toolbar's search: quiet like the filters beside it, its icon on the title's edge. -->
<div class="relative w-56" role="search">
	<Icon
		name="search"
		size="sm"
		class="pointer-events-none absolute top-1/2 left-2 -translate-y-1/2 text-muted-foreground"
	/>
	<Input
		type="search"
		aria-label={label}
		autocomplete="off"
		spellcheck="false"
		placeholder="Search"
		class="h-7 border-transparent bg-transparent pl-7 shadow-none hover:bg-accent focus-visible:border-input focus-visible:bg-background"
		bind:value
	/>
</div>
