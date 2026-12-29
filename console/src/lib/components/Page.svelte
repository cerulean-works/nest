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
	   is as at any other width; from 1024 px up nothing below applies, and only the range picker
	   of a usage page can make its header taller (the last rule). */

	/* The box of the actions, laid out as the library lays out its own box beside the title. */
	:global([data-nest-actions]) {
		display: flex;
		align-items: center;
		gap: 4px;
	}

	@media (width < 1024px) {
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

	@media (width >= 1024px) {
		/* From 1024 px the header is the library's one row, with one exception (#538): the range
		   picker of a usage page wraps when it does not fit beside the title. The title keeps
		   its width, and the row grows by the picker's second line: the two date fields stay
		   on the row of the title, and the choice of range comes below them. The trail, the
		   date fields and the page's bar buttons keep their place in the first 44 px of the
		   row, so a header whose picker fits is as at any other width. The library's row is
		   44 px high, its border included; here the row is as high as its items, which take
		   the 43 px above the border. */
		:global(
			[data-slot='page']
				> [data-slot='page-header']
				> div:first-child:has(> div > [data-nest-actions] > [data-nest-range-picker])
		) {
			height: auto;
			align-items: flex-start;
		}

		/* The library's box around the actions yields first, 1000 px for each px that the trail
		   yields: the trail is cut short only when the picker has no line left to wrap to, as
		   before for a long Project name. */
		:global(
			[data-slot='page']
				> [data-slot='page-header']
				> div:first-child
				> div:has(> [data-nest-actions] > [data-nest-range-picker])
		) {
			flex-shrink: 1000;
			align-items: flex-start;
		}

		/* The trail takes the 43 px above the border, centring its items there. */
		:global(
			[data-slot='page']
				> [data-slot='page-header']
				> div:first-child:has(> div > [data-nest-actions] > [data-nest-range-picker])
				> [data-slot='breadcrumbs']
		) {
			align-self: flex-start;
			display: flex;
			align-items: center;
			height: 43px;
			box-sizing: border-box;
		}

		:global([data-nest-actions]:has(> [data-nest-range-picker])) {
			align-items: flex-start;
		}

		/* The picker and the page's bar buttons (28 px high) are centred in the 43 px above
		   the border: 7.5 px above them and 7.5 px below, the border under that. */
		:global(
			[data-nest-actions]:has(> [data-nest-range-picker])
				> :is([data-nest-range-picker], [data-slot='button'])
		) {
			align-self: flex-start;
			margin: 7.5px 0;
		}
	}
</style>
