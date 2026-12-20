<script lang="ts">
	/** Whether the sidebar is open: the chevron points the way a click takes it. */
	let { open }: { open: boolean } = $props();
</script>

<!-- Lucide's panel-left with a chevron in its page: left to close, right to open. The shared
     icon set has no panel-left, so this one stays drawn here, at the set's 16px and stroke. -->
<svg
	xmlns="http://www.w3.org/2000/svg"
	width="16"
	height="16"
	viewBox="0 0 24 24"
	fill="none"
	stroke="currentColor"
	stroke-width="1.75"
	stroke-linecap="round"
	stroke-linejoin="round"
	class="shrink-0"
	aria-hidden="true"
>
	<rect width="18" height="18" x="3" y="3" rx="2" />
	<path d="M9 3v18" />
	<path d={open ? 'm16 9-3 3 3 3' : 'm13 9 3 3-3 3'} />
</svg>
