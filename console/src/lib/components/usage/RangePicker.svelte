<script lang="ts">
	import { Input, Segmented } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';
	import { ranges, rangeQuery, type Range } from '#lib/usage.ts';

	let { range = $bindable() }: { range: Range } = $props();
	const reversed = $derived(range.kind === 'custom' && rangeQuery(range) === null);
</script>

<!-- The range, in the page's header; custom dates join it only while Custom is chosen. The
     custom dates and the choice are 561 px together, more than a phone's line holds: the box wraps,
     the dates first and the choice below, right-aligned as the header's actions are. -->
<div data-nest-range-picker class="flex flex-wrap items-center justify-end gap-x-1.5 gap-y-1">
	{#if range.kind === 'custom'}
		<Input
			type="date"
			class="h-7 w-36"
			aria-label={m.usage_range_from()}
			bind:value={range.from}
			aria-invalid={reversed}
		/>
		<span class="text-muted-foreground" aria-hidden="true">–</span>
		<Input
			type="date"
			class="h-7 w-36"
			aria-label={m.usage_range_to()}
			bind:value={range.to}
			aria-invalid={reversed}
		/>
	{/if}
	<Segmented label={m.usage_range()} size="bar" options={ranges()} bind:value={range.kind} />
</div>
