<script lang="ts">
	import { cn, Page, type PageProps } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';

	let {
		title,
		breadcrumbs = [],
		class: className,
		wide = false,
		children,
		...rest
	}: PageProps & { wide?: boolean } = $props();

	// The library's crumbs never shrink (ui 0.1.0), so a long Project name pushes the title out
	// of a phone's header. Until that is fixed there, a crumb truncates here and shares the row.
	const CRUMBS =
		'[&_[data-slot=breadcrumbs]_li:has(>a)]:shrink [&_[data-slot=breadcrumbs]_li>a]:block [&_[data-slot=breadcrumbs]_li>a]:truncate';

	// Nor is its scrolling pane positioned: text only a screen reader gets (`sr-only`, absolute)
	// would leave it and stretch the document below the window.
	const PANE = '[&>div:last-child]:relative';
</script>

<!-- The shared Page, plus what only the app knows: the tab's name, which is also what the route
     announcer reads after each navigation. -->
<svelte:head>
	<title>{[title, ...breadcrumbs.map((s) => s.label).reverse(), m.app_name()].join(' · ')}</title>
</svelte:head>

<!-- `wide`: for a table page. The library's own `wide` caps the column at 1024 px, so a table stays
     984 px on any desktop; `full` fills the pane, and the padding is the same as the capped one's. -->
<Page
	{title}
	{breadcrumbs}
	class={cn(CRUMBS, PANE, className)}
	{...rest}
	width={wide ? 'full' : rest.width}
>
	{#if wide}
		<div class="px-5 pt-6 pb-16">{@render children()}</div>
	{:else}
		{@render children()}
	{/if}
</Page>
