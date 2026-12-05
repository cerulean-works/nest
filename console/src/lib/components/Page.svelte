<script lang="ts">
	import type { Snippet } from 'svelte';
	import PageHeader, { type Crumb } from './PageHeader.svelte';

	interface Props {
		title: string;
		trail?: Crumb[];
		actions?: Snippet;
		/** The column's width: `narrow` for forms and settings, `wide` for tables. */
		width?: 'narrow' | 'wide';
		children: Snippet;
	}

	let { title, trail = [], actions, width = 'wide', children }: Props = $props();
</script>

<PageHeader {title} {trail} {actions} />
<main id="main" class="min-h-0 flex-1 overflow-y-auto" tabindex="-1">
	<div
		class={[
			'mx-auto w-full px-5 pt-6 pb-16',
			width === 'narrow' ? 'max-w-[44rem]' : 'max-w-[64rem]'
		]}
	>
		{@render children()}
	</div>
</main>
