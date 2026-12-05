<script lang="ts">
	import ChevronDownIcon from '@lucide/svelte/icons/chevron-down';
	import type { HTMLSelectAttributes } from 'svelte/elements';

	type Props = HTMLSelectAttributes & {
		value: string;
		options: readonly { value: string; label: string }[];
	};

	let { value = $bindable(), options, class: className, ...rest }: Props = $props();
</script>

<!-- The browser's own select, in the inputs' look: keyboard and screen readers work as usual. -->
<div class={['relative', className]}>
	<select
		bind:value
		class="h-8 w-full appearance-none rounded-lg border border-input bg-transparent pr-8 pl-2.5 text-sm outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50 dark:bg-input/30"
		{...rest}
	>
		{#each options as o (o.value)}
			<option value={o.value}>{o.label}</option>
		{/each}
	</select>
	<ChevronDownIcon
		class="pointer-events-none absolute top-1/2 right-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
		aria-hidden="true"
	/>
</div>
