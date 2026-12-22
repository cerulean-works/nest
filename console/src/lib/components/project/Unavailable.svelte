<script lang="ts">
	import { Button, EmptyState, type BreadcrumbItem } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import SignedOutGate from './SignedOutGate.svelte';

	interface Props {
		why: 'missing' | 'refused' | 'signedOut';
		/** The page's own title, kept when the caller just may not see it. */
		title?: string;
		breadcrumbs?: readonly BreadcrumbItem[];
	}

	let { why, title = 'Project not available', breadcrumbs = [] }: Props = $props();
</script>

<!-- What a project's pages show in place of a read that gave nothing. -->
{#if why === 'signedOut'}
	<SignedOutGate />
{:else}
	<Page title={why === 'missing' ? 'Project not available' : title} {breadcrumbs}>
		<!-- The header already names the page: the body says why, so no heading shows twice. -->
		<EmptyState
			icon="lock"
			title={why === 'missing'
				? 'It doesn’t exist, or you no longer have access to it.'
				: 'Only the project’s Owner and Admins can see this.'}
		>
			{#snippet actions()}
				<Button variant="link" href={resolve('/projects')}>Back to your projects</Button>
			{/snippet}
		</EmptyState>
	</Page>
{/if}
