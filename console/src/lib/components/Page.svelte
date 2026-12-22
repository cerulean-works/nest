<script lang="ts">
	import { cn, Page, type PageProps } from '@cerulean-works/ui';

	let {
		title,
		breadcrumbs = [],
		class: className,
		wide = false,
		flush = false,
		children,
		...rest
	}: PageProps & { wide?: boolean; flush?: boolean } = $props();

	// The library's crumbs never shrink (ui 0.1.0), so a long Project name pushes the title out
	// of a phone's header. Until that is fixed there, a crumb truncates here and shares the row.
	const CRUMBS =
		'[&_[data-slot=breadcrumbs]_li:has(>a)]:shrink [&_[data-slot=breadcrumbs]_li>a]:block [&_[data-slot=breadcrumbs]_li>a]:truncate';

	// Nor is its scrolling pane positioned: text only a screen reader gets (`sr-only`, absolute)
	// would leave it and stretch the document below the window.
	const PANE = '[&>div:last-child]:relative';

	// A list under its view bar starts at the bar's rule, as Linear's does: no band between.
	const FLUSH = '[&>div:last-child>div]:pt-0';
</script>

<!-- The shared Page, plus what only the app knows: the tab's name, which is also what the route
     announcer reads after each navigation. -->
<svelte:head>
	<title>{[title, ...breadcrumbs.map((s) => s.label).reverse(), 'Nest'].join(' · ')}</title>
</svelte:head>

<!-- `flush`: a list page, its table straight under the view bar. `wide`: for a table page. The library's own `wide` caps the column at 1024 px, so a table stays
     984 px on any desktop; `full` fills the pane and leaves the vertical padding to the page. -->
<Page
	{title}
	{breadcrumbs}
	class={cn(CRUMBS, PANE, flush && FLUSH, className)}
	{...rest}
	width={wide ? 'full' : rest.width}
>
	{#if wide}
		<div class={[!flush && 'pt-6', 'pb-16']}>{@render children()}</div>
	{:else}
		{@render children()}
	{/if}
</Page>
