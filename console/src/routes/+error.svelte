<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import PageHeader from '#lib/components/PageHeader.svelte';
</script>

<PageHeader title={page.status === 404 ? 'Page not found' : 'Something went wrong'} />
<main id="main" class="min-h-0 flex-1 overflow-y-auto" tabindex="-1">
	<div class="px-5 pt-[12vh] pb-16 text-center">
		<h2 class="text-[20px] leading-[1.2] font-medium tracking-[-0.01em]">
			{page.status === 404 ? 'Page not found' : 'Something went wrong'}
		</h2>
		<p class="mt-2 text-[14px] text-muted-foreground">
			<a
				href={resolve('/')}
				class="rounded-sm text-link underline-offset-3 outline-none hover:underline focus-visible:ring-3 focus-visible:ring-ring/50"
				>Back to Home</a
			>
		</p>
	</div>
</main>
