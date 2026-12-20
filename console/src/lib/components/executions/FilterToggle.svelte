<script lang="ts">
	import { Button } from '@cerulean-works/ui';
	import type { Snippet } from 'svelte';

	/** A filter-bar button that is on or off. The check marks "on" for those who can't tell the fill. */
	let {
		pressed = $bindable(false),
		onchange,
		children
	}: { pressed?: boolean; onchange?: (on: boolean) => void; children: Snippet } = $props();
</script>

<Button
	variant={pressed ? 'quiet-on' : 'quiet'}
	size="bar"
	icon={pressed ? 'check' : undefined}
	aria-pressed={pressed}
	onclick={() => {
		pressed = !pressed;
		onchange?.(pressed);
	}}
>
	{@render children()}
</Button>
