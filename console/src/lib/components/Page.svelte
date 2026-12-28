<script lang="ts">
	import { cn, Page, type PageProps } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';

	let {
		title,
		breadcrumbs = [],
		class: className,
		wide = false,
		actions,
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

<!-- The page's actions, in a box of their own, so that a phone's header can wrap them below the
     title (the rule in the style block). -->
{#snippet wrapped()}
	{#if actions}
		<div data-nest-actions>{@render actions()}</div>
	{/if}
{/snippet}

<!-- `wide`: for a table page. The library's own `wide` caps the column at 1024 px, so a table stays
     984 px on any desktop; `full` fills the pane, and the padding is the same as the capped one's. -->
<Page
	{title}
	{breadcrumbs}
	class={cn(CRUMBS, PANE, className)}
	{...rest}
	width={wide ? 'full' : rest.width}
	actions={actions ? wrapped : undefined}
>
	{#if wide}
		<div class="px-5 pt-6 pb-16">{@render children()}</div>
	{:else}
		{@render children()}
	{/if}
</Page>

<style>
	/* The library's header keeps its actions on the row of the title and never lets them shrink
	   (ui 0.1.3), so below 1024 px they can run past the edge of the screen or cut the title
	   down. Only a header whose actions do not fit beside its title changes: below 1024 px the
	   row may wrap, and the actions take a row of their own below the title, right-aligned. The
	   row keeps its 44 px as a minimum, with its items centred, so a header with nothing to wrap
	   is as at any other width; from 1024 px up nothing below applies and the header is the
	   library's. */

	/* The box of the actions, laid out as the library lays out its own box beside the title. */
	:global([data-nest-actions]) {
		display: flex;
		align-items: center;
		gap: 4px;
	}

	@media (max-width: 1023px) {
		:global(
			[data-slot='page']
				> [data-slot='page-header']
				> div:first-child:has(> div > [data-nest-actions])
		) {
			flex-wrap: wrap;
			height: auto;
			min-height: 44px;
		}

		/* The library's box around the actions may shrink to the width of the row. */
		:global(
			[data-slot='page']
				> [data-slot='page-header']
				> div:first-child
				> div:has(> [data-nest-actions])
		) {
			flex-shrink: 1;
			min-width: 0;
		}

		/* The actions wrap inside their box too when it is narrower than they are together, so
		   each action stays inside the screen. */
		:global([data-nest-actions]) {
			min-width: 0;
			flex-wrap: wrap;
			justify-content: flex-end;
			row-gap: 4px;
		}
	}
</style>
