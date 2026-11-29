<script lang="ts" module>
	/** A step before the title in the trail. */
	export interface Crumb {
		label: string;
		href: string;
	}
</script>

<script lang="ts">
	import ChevronRightIcon from '@lucide/svelte/icons/chevron-right';
	import type { Snippet } from 'svelte';
	import { hint } from '#lib/hint.svelte.ts';

	interface Props {
		title: string;
		/** The steps before the title, each a link: a Project, Platform. */
		trail?: Crumb[];
		/** At the right of the row: the page's quiet actions. */
		actions?: Snippet;
	}

	let { title, trail = [], actions }: Props = $props();

	const CRUMB =
		'min-w-0 truncate rounded-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50';
</script>

<svelte:head>
	<!-- The tab's name, and what the route announcer reads after each navigation. -->
	<title>{[title, ...trail.map((s) => s.label).reverse(), 'Nest'].join(' · ')}</title>
</svelte:head>

<!-- Flock's header: one 40px row level with the sidebar's top, the trail with the title as its
     last step, then the page's actions. Nothing wraps, so moving between pages never shifts it. -->
<header class="flex-none">
	<div class="flex h-10 items-center gap-x-2 border-b border-divider pr-4 pl-5 text-[13px]">
		<nav aria-label="Breadcrumbs" class="flex min-w-0 items-baseline gap-1.5">
			{#each trail as step, i (`${i}:${step.href}`)}
				<!-- On a phone only the step before the title stays: where this page is. -->
				{@const far = i < trail.length - 1 && 'max-sm:hidden'}
				<!-- Callers pass paths already built with resolve(). -->
				<!-- eslint-disable-next-line svelte/no-navigation-without-resolve -->
				<a href={step.href} class={[far, CRUMB]} {@attach hint(step.label)}>{step.label}</a>
				<ChevronRightIcon
					class={['size-3.5 flex-none self-center text-faint', far]}
					aria-hidden="true"
				/>
			{/each}
			<!-- A title on its own (a top-level page) is the wordmark's 16px; after crumbs it keeps
			     their 13px, set apart only by weight and colour. -->
			<h1
				class={[
					'min-w-0 truncate leading-5 font-medium text-foreground',
					trail.length ? 'text-[13px]' : 'text-[16px] tracking-[-0.015em]'
				]}
			>
				{title}
			</h1>
		</nav>
		<div class="ml-auto flex flex-none items-center gap-2">
			{#if actions}{@render actions()}{/if}
		</div>
	</div>
</header>
