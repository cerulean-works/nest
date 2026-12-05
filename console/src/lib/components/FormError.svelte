<script lang="ts">
	let { error }: { error: string | null } = $props();
</script>

{#if error}
	<p class="text-[13px] text-destructive" role="alert">{error}</p>
{/if}
