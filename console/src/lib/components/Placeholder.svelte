<script lang="ts">
	import ArrowUpRightIcon from '@lucide/svelte/icons/arrow-up-right';
	import PageHeader, { type Crumb } from '#lib/components/PageHeader.svelte';

	interface Props {
		title: string;
		trail?: Crumb[];
		/** The same view in the old Console: its hash route, such as `#/projects/<id>`. None
		 * where the caller may not open it. */
		legacy: string | null;
		/** The line under the title. */
		lead?: string;
	}

	let { title, trail = [], legacy, lead = 'Moves here in stage 2.' }: Props = $props();
</script>

<!-- A page the redesign has not ported yet (stage 2): the real header, and a way to the same
     view in the old Console, which stays at /console/legacy until then. -->
<PageHeader {title} {trail} />
<main id="main" class="min-h-0 flex-1 overflow-y-auto" tabindex="-1">
	<div class="px-5 pt-[12vh] pb-16">
		<div class="mx-auto w-full max-w-[36rem] text-center">
			<h2 class="text-[20px] leading-[1.2] font-medium tracking-[-0.01em] text-balance">
				{title}
			</h2>
			<p class="mx-auto mt-2 max-w-[30rem] text-[14px] leading-[1.45] text-muted-foreground">
				{lead}
			</p>
			{#if legacy}
				<div class="mt-6 text-[13px]">
					<!-- Outside this app: a full page load of the old Console. -->
					<!-- eslint-disable svelte/no-navigation-without-resolve -->
					<a
						href="/console/legacy{legacy}"
						data-sveltekit-reload
						class="inline-flex items-center gap-1 rounded-sm text-link underline-offset-3 outline-none hover:underline focus-visible:ring-3 focus-visible:ring-ring/50"
					>
						Open it in the old Console <ArrowUpRightIcon class="size-3.5" aria-hidden="true" />
					</a>
					<!-- eslint-enable svelte/no-navigation-without-resolve -->
				</div>
			{/if}
		</div>
	</div>
</main>
