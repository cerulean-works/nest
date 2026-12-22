<script lang="ts">
	import { hint, Notice } from '@cerulean-works/ui';
	import { uncountedText, type Uncounted } from '#lib/usage.ts';

	let {
		stat,
		uncounted,
		failed = false
	}: {
		/** The range's figures in one line: `12.4 GPU-hours, 3.1 yours`. */
		stat: string;
		uncounted: Uncounted;
		failed?: boolean;
	} = $props();
	const left = $derived(uncountedText(uncounted));

	const COUNTED =
		'Nest-submitted jobs only, from Slurm’s accounting: allocated GPUs × the time the allocation ran, clipped to the range (days in UTC). Jobs that ended before Nest began recording Slurm accounting aren’t counted.';
</script>

<!-- The figures in one line, what they count on its hint, and what they leave out, so a total
     is never read as complete when it isn't. -->
<div class="grid max-w-2xl gap-2 text-body">
	{#if failed}
		<Notice tone="bad">These figures couldn’t be read for that range. Try again.</Notice>
	{/if}
	{#if left}
		<Notice tone="warn">{left}</Notice>
	{/if}
	<p>
		<span class="font-medium tabular-nums">{stat}</span>
		<span class="text-muted-foreground" {@attach hint(COUNTED)}>· Nest-submitted jobs only</span>
	</p>
</div>
