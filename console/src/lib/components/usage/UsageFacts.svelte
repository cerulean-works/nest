<script lang="ts">
	import Notice from '#lib/components/Notice.svelte';
	import { uncountedText, type Uncounted } from '#lib/usage.ts';

	let { uncounted, failed = false }: { uncounted: Uncounted; failed?: boolean } = $props();
	const left = $derived(uncountedText(uncounted));
</script>

<!-- What the figures leave out, so a total is never read as complete when it isn't. -->
<div class="grid max-w-2xl gap-2 text-body">
	{#if failed}
		<Notice tone="bad">These figures couldn’t be read for that range. Try again.</Notice>
	{/if}
	{#if left}
		<Notice tone="warn">{left}</Notice>
	{/if}
	<p class="text-muted-foreground">
		Nest-submitted jobs only, from Slurm’s accounting: allocated GPUs × the time the allocation ran,
		clipped to the range (days in UTC). Jobs that ended before Nest began recording Slurm accounting
		aren’t counted.
	</p>
</div>
