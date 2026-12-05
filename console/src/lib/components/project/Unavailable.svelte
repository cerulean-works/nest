<script lang="ts">
	import { resolve } from '$app/paths';
	import type { Crumb } from '#lib/components/PageHeader.svelte';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import PageHeader from '#lib/components/PageHeader.svelte';
	import SignedOutGate from './SignedOutGate.svelte';

	interface Props {
		why: 'missing' | 'refused' | 'signedOut';
		/** The page's own title, kept when the caller just may not see it. */
		title?: string;
		trail?: Crumb[];
	}

	let { why, title = 'Project not available', trail = [] }: Props = $props();
</script>

{#if why === 'signedOut'}
	<SignedOutGate />
{:else}
	<PageHeader title={why === 'missing' ? 'Project not available' : title} {trail} />
	<main id="main" class="min-h-0 flex-1 overflow-y-auto" tabindex="-1">
		<EmptyState variant="onboarding" title={why === 'missing' ? 'Project not available' : title}>
			{#snippet lead()}
				{why === 'missing'
					? 'It doesn’t exist, or you no longer have access to it.'
					: 'Only the Project’s Owner and Admins can see this.'}
			{/snippet}
			{#snippet actions()}
				<a href={resolve('/projects')} class="text-link underline-offset-3 hover:underline"
					>Back to your Projects</a
				>
			{/snippet}
		</EmptyState>
	</main>
{/if}
